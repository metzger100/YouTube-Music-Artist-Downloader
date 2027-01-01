"""ListenBrainz recommendations and a selective Jellyfin music index."""

from __future__ import annotations

import re
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath
from urllib.parse import quote
from uuid import UUID

import requests

from .utils import normalize_name

PLAYLISTS = ("daily-jams", "weekly-exploration", "weekly-jams", "on-repeat")
USER_AGENT = "YTMAD/1.1 (https://github.com/metzger100/YouTube-Music-Artist-Downloader)"


def song_name(value: str) -> str:
    # Preserve performance variants (live, acoustic, remix, edits).
    title = re.sub(r"\s*[\[(](?:feat\.? |ft\.? |(?:\d{4} )?remaster(?:ed)?\b)[^\])]*[\])]\s*$",
                   "", value, flags=re.I)
    return normalize_name(title)


def album_name(value: str) -> str:
    return normalize_name(re.sub(r"\s*[\[(](?:e?deluxe|expanded)(?: edition| version)?[\])]\s*$",
                                 "", value, flags=re.I))


@dataclass(frozen=True)
class Track:
    artist: str
    title: str
    album: str = ""
    seconds: float = 0
    recording: str = ""
    video: str = ""
    position: int = 0
    album_artist: str = ""
    additional_artists: tuple[str, ...] = ()
    additional_album_artists: tuple[str, ...] = ()

    @property
    def artists(self) -> tuple[str, ...]:
        return (self.artist, *self.additional_artists)

    @property
    def album_artists(self) -> tuple[str, ...]:
        return (self.album_artist, *self.additional_album_artists)

    @property
    def key(self) -> tuple[str, str]:
        return normalize_name(self.artist), song_name(self.title)

    def matches(self, other: Track) -> bool:
        if self.recording and other.recording:
            return self.recording.lower() == other.recording.lower()
        if self.key[1] != other.key[1] or not set(map(normalize_name, self.artists)).intersection(
                map(normalize_name, other.artists)):
            return False
        return not self.seconds or not other.seconds or abs(self.seconds - other.seconds) <= 5


class TrackIndex:
    def __init__(self):
        self.by_name = defaultdict(list)
        self.recordings = set()
        self.videos = set()

    def add(self, track: Track):
        for artist in track.artists:
            self.by_name[normalize_name(artist), track.key[1]].append(track)
        if track.recording:
            self.recordings.add(track.recording.lower())
        if track.video:
            self.videos.add(track.video)

    def __contains__(self, track: Track) -> bool:
        if track.video in self.videos or track.recording.lower() in self.recordings:
            return True
        return any(track.matches(found) for artist in track.artists
                   for found in self.by_name.get((normalize_name(artist), track.key[1]), ()))


def request_json(url, **params):
    for delay in (3, 10, 0):
        response = requests.get(url, params=params, headers={"User-Agent": USER_AGENT}, timeout=(10, 60))
        if not delay or response.status_code not in (429, 502, 503, 504):
            response.raise_for_status()
            if response.status_code == 204:
                return {}
            return response.json()
        retry_after = response.headers.get("Retry-After", "")
        if retry_after.isdigit():
            delay = max(delay, int(retry_after))
        if delay > 90:
            response.raise_for_status()
        time.sleep(delay)


def _jspf_track(item: dict) -> Track:
    extra = item.get("extension", {}).get("https://musicbrainz.org/doc/jspf#track", {})
    artists = extra.get("additional_metadata", {}).get("artists") or []
    artist = artists[0].get("artist_credit_name") if artists else None
    ids = item.get("identifier") or []
    recording = str(UUID(ids[0].rstrip("/").split("/")[-1])) if ids else ""
    return Track(artist or item["creator"], item["title"], item.get("album") or "",
                 (item.get("duration") or 0) / 1000, recording)


class ListenBrainz:
    api = "https://api.listenbrainz.org/1"

    def __init__(self, user: str):
        self.user = quote(user, safe="")

    def latest(self, kinds: set[str], *, page_size: int = 100) -> dict[str, str]:
        """Explo chooses the newest source_patch, independent of display language."""
        latest = {}
        offset = 0
        while kinds:
            page = request_json(f"{self.api}/user/{self.user}/playlists/createdfor",
                                count=page_size, offset=offset)
            for entry in page["playlists"]:
                playlist = entry["playlist"]
                ext = playlist.get("extension", {}).get("https://musicbrainz.org/doc/jspf#playlist", {})
                meta = ext.get("additional_metadata") or {}
                kind = meta.get("algorithm_metadata", {}).get("source_patch")
                if kind in kinds:
                    when = datetime.fromisoformat(playlist["date"].replace("Z", "+00:00"))
                    if kind not in latest or when > latest[kind][0]:
                        latest[kind] = when, str(UUID(playlist["identifier"].rstrip("/").split("/")[-1]))
            offset += len(page["playlists"])
            if not page["playlists"] or offset >= page["playlist_count"]:
                break
        return {kind: item[1] for kind, item in latest.items()}

    def tracks(self, kind: str, playlist_id: str = "") -> list[Track]:
        if kind == "on-repeat":
            page = request_json(f"{self.api}/stats/user/{self.user}/recordings", count=30, range="month")
            return [
                Track(row["artist_name"], row["track_name"], row.get("release_name") or "",
                      recording=row.get("recording_mbid") or "")
                for row in (page.get("payload") or {}).get("recordings", [])
            ]
        playlist = request_json(f"{self.api}/playlist/{playlist_id}")["playlist"]
        return [_jspf_track(row) for row in playlist["track"]]


class Jellyfin:
    """Keep the secret local to the configured host, including on redirects."""

    def __init__(self, url: str, token: str, library: str, music_path: str):
        self.url = url.rstrip("/")
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers["Authorization"] = (
            'MediaBrowser Client="YTMAD", Device="Python", DeviceId="ytmad", '
            f'Version="1.1", Token="{token}"'
        )
        self.music_path = PurePosixPath(music_path)
        folders = self._request("GET", "Library/VirtualFolders").json()
        matches = [f for f in folders if f["Name"] == library and f.get("CollectionType") == "music"]
        if len(matches) != 1 or str(self.music_path) not in matches[0]["Locations"]:
            raise ValueError(f"Check Jellyfin library name and music path: {library}, {music_path}")
        self.folder = matches[0]["ItemId"]
        self.loaded = set()
        self.index = TrackIndex()

    def _request(self, method, route, **kwargs):
        response = self.session.request(method, f"{self.url}/{route}", timeout=(10, 90),
                                        allow_redirects=False, **kwargs)
        if response.is_redirect:
            raise ValueError("Configure the final Jellyfin URL without redirects")
        response.raise_for_status()
        return response

    def items(self, item_type, **filters):
        offset = 0
        while True:
            page = self._request("GET", "Items", params={
                "ParentId": self.folder, "Recursive": True, "IncludeItemTypes": item_type,
                "EnableImages": False, "EnableUserData": False, "Limit": 1000,
                "StartIndex": offset, "SortBy": "SortName", "SortOrder": "Ascending",
                **filters,
            }).json()
            yield from page["Items"]
            offset += len(page["Items"])
            if offset >= page["TotalRecordCount"]:
                return
            if not page["Items"]:
                raise ValueError(f"Incomplete Jellyfin result for {item_type}")

    def album_artists(self) -> dict[str, set[str]]:
        """Return album credits and the titles used to verify catalogue matches."""
        albums = defaultdict(set)
        for item in self.items("MusicAlbum"):
            title = album_name(item.get("Name") or "")
            if not title:
                continue
            credits = [artist["Name"] for artist in item.get("AlbumArtists") or [] if artist.get("Name")]
            for name in credits or [item.get("AlbumArtist")]:
                if name and normalize_name(name):
                    albums[name.strip()].add(title)
        return dict(albums)

    def load(self, artists):
        # One filtered, paged query per batch instead of a full library scan.
        names = sorted(set(artists) - self.loaded)
        for start in range(0, len(names), 12):
            batch = names[start:start + 12]
            if any(not name.strip() or "|" in name for name in batch):
                raise ValueError("Invalid Jellyfin artist filter")
            for item in self.items("Audio", Artists="|".join(batch), Fields="ProviderIds"):
                providers = item.get("ProviderIds") or {}
                seconds = (item.get("RunTimeTicks") or 0) / 10_000_000
                for name in item.get("Artists") or [item.get("AlbumArtist")]:
                    if name:
                        self.index.add(Track(name, item["Name"], item.get("Album") or "",
                                             seconds, providers.get("MusicBrainzRecording") or ""))
            self.loaded.update(batch)

    def notify(self, paths: list[str]):
        self._request("POST", "Library/Media/Updated", json={
            "Updates": [{"Path": str(self.music_path / path), "UpdateType": "Created"} for path in paths]
        })

    def explo_playlists(self, username: str, kinds: list[str]) -> dict:
        user = next((u for u in self._request("GET", "Users").json()
                     if u["Name"].casefold() == username.casefold()), None)
        if user is None:
            raise ValueError(f"Jellyfin user not found: {username}")
        rows = self._request("GET", "Items", params={
            "UserId": user["Id"], "Recursive": True, "IncludeItemTypes": "Playlist",
            "Fields": "ChildCount", "EnableImages": False, "EnableUserData": False,
        }).json()["Items"]
        return {kind: [{"id": row["Id"], "name": row["Name"], "tracks": row.get("ChildCount")}
                       for row in rows if row["Name"].casefold() == kind]
                for kind in kinds}
