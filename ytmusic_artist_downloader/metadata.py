"""Apply YouTube Music album metadata to the manual CLI's staged M4A files."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .discovery import YTMusicDiscoveryProvider
from .reporting import LOGGER_NAME

log = logging.getLogger(LOGGER_NAME)

RECORDING_ID_TAG = "----:com.apple.iTunes:MusicBrainz Track Id"
RELEASE_GROUP_ID_TAG = "----:com.apple.iTunes:MusicBrainz Release Group Id"
ALBUM_TYPE_TAG = "----:com.apple.iTunes:MusicBrainz Album Type"


def save_tags_atomically(path: Path, audio, original: os.stat_result) -> None:
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".ytmad-tags-") as directory:
        staged = Path(directory, "track.tmp")
        shutil.copy2(path, staged)
        audio.save(staged)
        current = path.lstat()
        if (current.st_dev, current.st_ino, current.st_ctime_ns) != (
            original.st_dev, original.st_ino, original.st_ctime_ns
        ):
            raise OSError("File changed during tag editing")
        staged.replace(path)


class MetadataProcessor:
    def __init__(self, enabled: bool = True):
        self.enabled = enabled

    def process_release_folder(self, folder: Path, release_url: str) -> None:
        """Keep extractor tags when a manual release cannot be resolved uniquely."""
        if not self.enabled:
            return
        try:
            from mutagen.mp4 import MP4

            from .imports import album_track, apply_catalog_tags
            from .library import song_name
        except ImportError:
            return

        url = urlsplit(release_url)
        release_id = parse_qs(url.query).get("list", [url.path.rstrip("/").split("/")[-1]])[0]
        if not release_id.startswith(("MPRE", "OLAK5uy_")):
            return
        try:
            client = YTMusicDiscoveryProvider().client
            if release_id.startswith("OLAK5uy_"):
                release_id = client.get_album_browse_id(release_id)
            album = client.get_album(release_id)
        except Exception as exc:
            log.warning("Could not read YouTube Music album for %s: %s", release_url, exc)
            return

        for path in folder.rglob("*.m4a"):
            try:
                audio = MP4(path)
                title = song_name(audio.get("©nam", [""])[0])
                number = audio.get("trkn", [(0, 0)])[0][0]
                matches = [
                    (index, row) for index, row in enumerate(album["tracks"], 1)
                    if title and song_name(row.get("title") or "") == title
                    and (not number or (row.get("trackNumber") or index) == number)
                ]
                if len(matches) == 1:
                    index, row = matches[0]
                    apply_catalog_tags(audio, album_track(album, row, index))
                    audio.save()
            except Exception as exc:
                log.warning("Could not apply YouTube Music tags to %s: %s", path, exc)
