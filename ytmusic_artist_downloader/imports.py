"""Import individual songs through the existing yt-dlp and M4A pipeline."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .config import AppConfig
from .cookies import build_cookie_provider
from .downloader import Downloader
from .errors import RATE_LIMITED, RateLimitError
from .library import Track, song_name
from .livealbumtagger import AlbumInfo, LIVE
from .metadata import RECORDING_ID_TAG, RELEASE_GROUP_ID_TAG
from .models import DownloadJob
from .storage import StorageManager
from .utils import make_job_id, normalize_name, sanitize_filename

VIDEO = re.compile(r"[A-Za-z0-9_-]{11}")
SOURCE_ID = "----:com.apple.iTunes:YTMAD Video ID"


def artist_names(item: dict) -> tuple[str, ...]:
    return tuple(a["name"] for a in item.get("artists") or [] if a.get("name"))


@dataclass(frozen=True)
class SongMatch:
    video: str
    album_id: str
    title: str
    artists: tuple[str, ...]
    seconds: float


def match_song(request: Track, results: list[dict]) -> SongMatch | None:
    """ListenBrainz supplies search hints. Only return YouTube Music data."""
    candidates = {}
    for item in results:
        video = item.get("videoId") or ""
        if not VIDEO.fullmatch(video) or item.get("resultType") != "song":
            continue
        artists = artist_names(item)
        if not any(normalize_name(name) == request.key[0] for name in artists):
            continue
        album = item.get("album") or {}
        title = item.get("title") or ""
        if not album.get("id") or LIVE.search(album.get("name") or "") or LIVE.search(title):
            continue
        seconds = item.get("duration_seconds") or 0
        if request.seconds and (not seconds or abs(request.seconds - seconds) > 5):
            continue
        if song_name(title) == request.key[1]:
            candidates[video] = SongMatch(video, album["id"], title, artists, seconds)
    if len(candidates) == 1:
        return next(iter(candidates.values()))
    return None


def album_track(album: dict, row: dict, position: int) -> Track:
    """Use the same canonical album row for playlist and artist imports."""
    owners = artist_names(album)
    artists = artist_names(row)
    if not artists or not owners or not album.get("title") or not row.get("title"):
        raise ValueError("Incomplete YouTube Music album metadata")
    if not row.get("isAvailable", True) or not VIDEO.fullmatch(row.get("videoId") or ""):
        raise ValueError("Unavailable album track")
    return Track(
        artist=artists[0], additional_artists=artists[1:], title=row["title"],
        album=album["title"], album_artist=owners[0], additional_album_artists=owners[1:],
        seconds=row.get("duration_seconds") or 0, video=row["videoId"],
        position=row.get("trackNumber") or position,
    )


def resolve_song(match: SongMatch, album: dict) -> Track | None:
    rows = list(enumerate(album.get("tracks") or [], 1))
    found = [(i, row) for i, row in rows if row.get("videoId") == match.video]
    if not found and match.seconds:
        # Some songs have different video IDs in search and on the album.
        found = [(i, row) for i, row in rows
                 if row.get("title") == match.title and artist_names(row) == match.artists
                 and abs((row.get("duration_seconds") or 0) - match.seconds) <= 2]
    if len(found) != 1:
        return None
    position, row = found[0]
    return album_track(album, row, position)


def album_tracks(album: dict) -> list[Track]:
    tracks = album["tracks"]
    if not tracks or (album.get("trackCount") and int(album["trackCount"]) != len(tracks)):
        raise ValueError("Incomplete album listing")
    return [album_track(album, row, i) for i, row in enumerate(tracks, 1)]


def library_path(track: Track) -> Path:
    def component(value: str) -> str:
        # Match the slash replacement already used in the NAS artist folders.
        return sanitize_filename(value.replace("/", "⧸"), max_len=120).encode()[:220].decode(
            errors="ignore").rstrip(" .") or "untitled"

    number = f"{track.position:02} - " if track.position else ""
    return (Path(component(track.album_artist)) / component(track.album)
            / f"{number}{component(track.title)}.m4a")


def apply_catalog_tags(audio, track: Track):
    if not all((track.artist, track.album_artist, track.title, track.album)):
        raise ValueError("Missing canonical YouTube Music tags")
    audio["©ART"] = list(track.artists)
    audio["aART"] = list(track.album_artists)
    audio["©nam"] = [track.title]
    audio["©alb"] = [track.album]
    if track.position:
        audio["trkn"] = [(track.position, 0)]


def tag(path: Path, track: Track, info: AlbumInfo):
    from mutagen.mp4 import MP4

    audio = MP4(path)
    if not audio.info.length or (track.seconds and abs(audio.info.length - track.seconds) > 5):
        raise ValueError("Unexpected audio duration")
    apply_catalog_tags(audio, track)
    if info.genres:
        audio["©gen"] = list(info.genres)
    if track.recording:
        audio[RECORDING_ID_TAG] = [track.recording.encode()]
    if info.group_id:
        audio[RELEASE_GROUP_ID_TAG] = [info.group_id.encode()]
    audio[SOURCE_ID] = [track.video.encode()]
    audio.save()


def publish(source: Path, destination: Path):
    # Work and library can be different mounts. Link atomically on the target
    # filesystem so an existing track can never be replaced, even on a race.
    destination.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".ytmad-", suffix=".tmp") as tmp:
        with source.open("rb") as audio:
            shutil.copyfileobj(audio, tmp)
        tmp.flush()
        os.fchmod(tmp.fileno(), 0o664)
        os.fsync(tmp.fileno())
        os.link(tmp.name, destination)


class Importer:
    def __init__(self, data: Path, library: Path, *, fix_covers: bool = False):
        self.library = library
        self.fix_covers = fix_covers
        self.storage = StorageManager(data / "work" / "sync", library)
        config = AppConfig(
            input_file=data / "input" / "artists.txt", output_dir=library,
            cache_dir=data / "cache", state_dir=data / "state", work_dir=self.storage.work_dir,
            cookie_mode="none", cookie_file=None, download_workers=1, concurrent_fragments=2,
            discovery_cache=False, fail_fast=False,
        )
        self.downloader = Downloader(config, build_cookie_provider(config))

    def run(self, track: Track, info: AlbumInfo) -> str:
        from mutagen.mp4 import MP4

        if not info.allowed or not VIDEO.fullmatch(track.video):
            raise ValueError("Unapproved track")
        relative = library_path(track)
        target = self.library / relative
        if not target.resolve().is_relative_to(self.library.resolve()) or target.is_symlink():
            raise ValueError("Unsafe library path")
        url = f"https://music.youtube.com/watch?v={track.video}"
        job = DownloadJob(make_job_id(track.artist, url), track.artist, track.title,
                          "track", url, self.library)
        if target.exists():
            # Crash after publish but before committing to SQLite.
            if MP4(target).get(SOURCE_ID) != [track.video.encode()]:
                raise FileExistsError(target)
        else:
            workspace = self.storage.prepare_job_workspace(job)
            result = self.downloader.download(job, workspace)
            if not result.success:
                detail = f"{result.error_category}, see {result.stderr_log}"
                if result.error_category == RATE_LIMITED:
                    raise RateLimitError(detail)
                raise RuntimeError(detail)
            path = workspace / "downloads" / "track.m4a"
            if self.storage.find_partial_files(path.parent) or not path.is_file():
                raise ValueError("Incomplete download")
            tag(path, track, info)
            if self.fix_covers:
                from .covers import fix_file

                fix_file(path)
            publish(path, target)
        self.storage.cleanup_job(job)
        return relative.as_posix()
