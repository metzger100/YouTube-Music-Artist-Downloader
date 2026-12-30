"""MusicBrainz release classification and M4A tagging.

Adapted from metzger100/LiveAlbumTagger, cf8da112574ad05fbac1468d8ef436e4f9489e8f.
The standalone scan and the downloader use the same release and track matching.
"""

from __future__ import annotations

import argparse
import logging
import re
import time
from collections import defaultdict
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from uuid import UUID

from requests import HTTPError

from .library import Track, album_name, request_json
from .utils import normalize_name, string_similarity

LIVE = re.compile(r"(?:^live (?:at|from|in|on)\b|[\[(]\s*live\b|[-–—]\s*live\b)", re.I)


def clean_track_title(title):
    return re.sub(r"\s*\(Live\)\s*", "", title, flags=re.I).strip()


def match_tracks(local: list[str], remote: list[str]) -> bool:
    """Match both directions and use each MusicBrainz track at most once."""
    available = [clean_track_title(t) for t in remote]
    matches = 0
    for title in local:
        if not available:
            break
        scores = [string_similarity(clean_track_title(title), t) for t in available]
        if max(scores) > 0.8:
            available.pop(scores.index(max(scores)))
            matches += 1
    return matches > 0.75 * max(len(local), len(remote))


def is_live_album(group: dict) -> bool:
    types = [group.get("primary-type"), *(group.get("secondary-types") or [])]
    return any((value or "").casefold() == "live" for value in types)


def top_genres(*sources: dict) -> tuple[str, ...]:
    for source in sources:
        ranked = sorted(source.get("genres") or [], key=lambda g: -g.get("count", 0))
        names = [g["name"] for g in ranked if g.get("count", 0) > 0]
        if names:
            return tuple(names[:3])
    return ()


@dataclass(frozen=True)
class AlbumInfo:
    kind: str = "unknown"
    genres: tuple[str, ...] = ()
    group_id: str = ""
    recording_id: str = ""

    @property
    def allowed(self) -> bool:
        return self.kind in ("Album", "Single", "EP", "Compilation")


def _classify(group, *sources):
    if is_live_album(group):
        return AlbumInfo("Live")
    kind = group.get("primary-type") or "unknown"
    if kind == "unknown" and "Compilation" in (group.get("secondary-types") or []):
        kind = "Compilation"
    return AlbumInfo(kind, top_genres(*sources), group.get("id", ""))


def _credit(entity):
    return (entity.get("artist-credit") or [{}])[0]


def _quote(value):
    return '"' + re.sub(r'([\\"])', r'\\\1', value) + '"'


class MusicBrainz:
    def __init__(self):
        self.last_request = 0.0

    @lru_cache(maxsize=64)
    def get(self, endpoint, **params):
        time.sleep(max(0, self.last_request + 1.1 - time.monotonic()))
        try:
            return request_json(f"https://musicbrainz.org/ws/2/{endpoint}", fmt="json", **params)
        finally:
            self.last_request = time.monotonic()

    def recording(self, track: Track, hint: str = "") -> AlbumInfo:
        recording_id = hint or track.recording
        if not recording_id:
            return self.album(track.album_artist or track.artist, track.album, [track.title])
        endpoint = f"recording/{UUID(recording_id)}"
        try:
            recording = self.get(endpoint, inc="genres releases release-groups artists")
        except HTTPError as exc:
            if exc.response.status_code != 503:
                raise
            # Large discographies can exhaust the expanded lookup. Validate
            # the album separately and get genres from its release group.
            recording = self.get(endpoint, inc="releases release-groups")
        if re.search(r"\blive\b", recording.get("disambiguation", ""), re.I):
            return AlbumInfo("Live")
        releases = [
            r for r in recording["releases"]
            if album_name(track.album) in (album_name(r["title"]),
                                           album_name(r.get("release-group", {}).get("title") or ""))
        ]
        if not releases:
            # The selected YouTube Music release can differ from the recommendation.
            if track.album_artist:
                return self.album(track.album_artist, track.album, [track.title])
            return AlbumInfo()
        groups = {r["release-group"]["id"]: r["release-group"] for r in releases if r.get("release-group")}
        if groups and all(is_live_album(group) for group in groups.values()):
            return AlbumInfo("Live")
        if len(groups) != 1:
            return AlbumInfo()
        group = next(iter(groups.values()))
        info = _classify(group, recording, group, releases[0], _credit(recording).get("artist", {}))
        if info.allowed and not info.genres:
            info = self.group(info.group_id)
        return replace(info, recording_id=recording.get("id", ""))

    def album(self, artist: str, album: str, titles: list[str]) -> AlbumInfo:
        if not album or not artist:
            return AlbumInfo()
        query = f"release:{_quote(clean_track_title(album))} AND artist:{_quote(artist)}"
        results = self.get("release", query=query, limit=25)["releases"]
        candidates = {}
        for result in results:
            if album_name(result["title"]) != album_name(clean_track_title(album)):
                continue
            if normalize_name(_credit(result).get("name")) != normalize_name(artist):
                continue
            group = result.get("release-group")
            if group:
                candidates.setdefault(group["id"], result)
        if candidates and all(is_live_album(row["release-group"]) for row in candidates.values()):
            return AlbumInfo("Live")
        if len(candidates) > 5:
            return AlbumInfo()
        if len(candidates) > 1:
            # Distinguish identically named studio and concert releases by their track lists.
            matched = {}
            for gid, result in candidates.items():
                detail = self.get("release/" + result["id"], inc="recordings")
                tracks = [t["title"] for medium in detail["media"] for t in medium.get("tracks", [])]
                if match_tracks(titles, tracks):
                    matched[gid] = result
            candidates = matched
        if len(candidates) != 1:
            return AlbumInfo()
        return self.group(next(iter(candidates)))

    def group(self, group_id: str) -> AlbumInfo:
        group = self.get("release-group/" + group_id, inc="genres artists")
        return _classify(group, group, _credit(group).get("artist", {}))


def scan(directory: Path, apply: bool) -> int:
    from mutagen.easymp4 import EasyMP4

    albums = defaultdict(list)
    failures = 0
    for path in directory.rglob("*"):
        if path.suffix.lower() != ".m4a" or path.is_symlink() or not path.is_file():
            continue
        try:
            audio = EasyMP4(path)
            artist = (audio.get("albumartist") or audio["artist"])[0]
            albums[artist, audio["album"][0]].append((path, audio["title"][0]))
        except Exception as exc:
            logging.warning("%s: %s", path, exc)
            failures += 1
    brainz = MusicBrainz()
    for (artist, album), files in albums.items():
        try:
            info = brainz.album(artist, album, [title for _, title in files])
            print(f"{info.kind}\t{artist}\t{album}\t{', '.join(info.genres)}")
            if not apply:
                continue
            for path, _ in files:
                audio = EasyMP4(path)
                changed = False
                types = audio.get("musicbrainz_albumtype", [])
                if info.kind == "Live" and "live" not in {value.casefold() for value in types}:
                    audio["musicbrainz_albumtype"] = [*types, "live"]
                    changed = True
                if info.genres and not audio.get("genre"):
                    audio["genre"] = list(info.genres)
                    changed = True
                if changed:
                    audio.save()
        except Exception as exc:
            logging.warning("%s / %s: %s", artist, album, exc)
            failures += 1
    return int(bool(failures))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Review existing M4A albums against MusicBrainz.")
    parser.add_argument("-p", "--path", type=Path, required=True)
    parser.add_argument("--apply", action="store_true", help="Mark live albums and add missing genres.")
    args = parser.parse_args(argv)
    if not args.path.is_dir():
        parser.error("Choose an existing music directory")
    return scan(args.path, args.apply)


if __name__ == "__main__":
    raise SystemExit(main())
