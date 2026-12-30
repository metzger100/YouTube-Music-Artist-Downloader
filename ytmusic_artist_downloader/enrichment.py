"""Preview and apply additive tags to an existing M4A library."""

from __future__ import annotations

import logging
import shutil
import stat
from collections import defaultdict
from importlib.util import find_spec
from pathlib import Path
from subprocess import SubprocessError

from mutagen.mp4 import MP4

from .livealbumtagger import AlbumInfo, MusicBrainz
from .metadata import ALBUM_TYPE_TAG, RECORDING_ID_TAG, RELEASE_GROUP_ID_TAG, save_tags_atomically
from .utils import normalize_name

ALTERNATE_RECORDING_ID_TAG = "----:com.apple.iTunes:MusicBrainz Recording Id"
FIELD_LABELS = {
    "©gen": "Genre",
    "tmpo": "BPM",
    ALBUM_TYPE_TAG: "Album type",
    RELEASE_GROUP_ID_TAG: "MusicBrainz release group ID",
    RECORDING_ID_TAG: "MusicBrainz recording ID",
}


def validate_tempo_support(parser) -> None:
    if not find_spec("librosa"):
        parser.error("BPM analysis requires python -m pip install '.[bpm]'")
    if not shutil.which("ffmpeg"):
        parser.error("BPM analysis requires FFmpeg on PATH")


def _first(audio: MP4, key: str) -> str:
    return next(iter(audio.get(key, [])), "")


def _has_recording_id(audio: MP4) -> bool:
    return bool(_first(audio, RECORDING_ID_TAG) or _first(audio, ALTERNATE_RECORDING_ID_TAG))


def match_recording(title: str, duration: float, recordings: dict) -> tuple[str, str]:
    candidates = recordings.get(normalize_name(title), ())
    # Unknown lengths do not confirm a match, but can make a match ambiguous.
    compatible = {mid for mid, length in candidates if not length or abs(length / 1000 - duration) <= 3}
    confirmed = {mid for mid, length in candidates if length and abs(length / 1000 - duration) <= 3}
    if len(compatible) > 1:
        return "", "ambiguous MusicBrainz recording"
    if not confirmed:
        return "", "no MusicBrainz recording with matching title and duration"
    return next(iter(confirmed)), ""


def _musicbrainz_tags(audio: MP4, info: AlbumInfo, recordings: dict, changes: dict, review: list[str]):
    existing_group = _first(audio, RELEASE_GROUP_ID_TAG)
    if not info.group_id:
        if not existing_group or not _has_recording_id(audio):
            review.append("MusicBrainz release group unresolved")
        return
    group = info.group_id.encode()
    if existing_group and existing_group != group:
        review.append("existing MusicBrainz release group differs from lookup")
        return
    if not existing_group:
        changes[RELEASE_GROUP_ID_TAG] = [group]
    if not _has_recording_id(audio):
        recording, reason = match_recording(_first(audio, "©nam"), audio.info.length, recordings)
        if recording:
            changes[RECORDING_ID_TAG] = [recording.encode()]
        else:
            review.append(reason)


def enrich_file(path: Path, fields: frozenset[str], apply: bool,
                info: AlbumInfo = AlbumInfo(), recordings: dict | None = None) -> int:
    try:
        original = path.lstat()
        if not stat.S_ISREG(original.st_mode):
            return 0
        audio = MP4(path)
        changes = {}
        review = []
        failures = 0
        if "genre" in fields and not any(audio.get("©gen", [])):
            if info.genres:
                changes["©gen"] = list(info.genres)
            else:
                review.append("no verified MusicBrainz genre")
        if "live" in fields and info.kind == "Live":
            types = audio.get(ALBUM_TYPE_TAG, [])
            if not any(value.lower() == b"live" for value in types):
                changes[ALBUM_TYPE_TAG] = [*types, b"live"]
        if "musicbrainz" in fields:
            _musicbrainz_tags(audio, info, recordings or {}, changes, review)
        if "bpm" in fields and not _first(audio, "tmpo"):
            from .tempo import estimate_bpm

            try:
                bpm = estimate_bpm(path)
                if bpm is None:
                    review.append("unclear tempo")
                else:
                    changes["tmpo"] = [bpm]
            except SubprocessError as exc:
                logging.warning("%s: BPM analysis failed: %s", path, exc)
                failures += 1
        if changes:
            if apply:
                audio.update(changes)
                save_tags_atomically(path, audio, original)
            operation = "added" if apply else "would add"
            details = []
            for key, values in changes.items():
                display = ", ".join(value.decode("utf-8", errors="replace")
                                    if isinstance(value, bytes) else str(value) for value in values)
                details.append(f"{FIELD_LABELS[key]}={display}")
            print(f"{operation}\t{path}\t{' | '.join(details)}")
        for reason in review:
            print(f"review\t{path}\t{reason}")
        return failures
    except Exception as exc:
        logging.warning("%s: %s", path, exc)
        return 1


def scan_directory(directory: Path, apply: bool, fields: frozenset[str], brainz: MusicBrainz) -> int:
    albums = defaultdict(list)
    failures = 0
    for path in directory.rglob("*"):
        if path.suffix.lower() != ".m4a" or path.is_symlink() or not path.is_file():
            continue
        if fields == {"bpm"}:
            failures += enrich_file(path, fields, apply)
            continue
        try:
            audio = MP4(path)
            artist = _first(audio, "aART") or _first(audio, "©ART")
            album = _first(audio, "©alb")
            albums[artist, album].append((path, _first(audio, "©nam"), _has_recording_id(audio)))
        except Exception as exc:
            logging.warning("%s: %s", path, exc)
            failures += 1

    for (artist, album), files in albums.items():
        info = AlbumInfo()
        recordings = {}
        try:
            info = brainz.album(artist, album, [title for _, title, _ in files if title])
            if "genre" in fields and info.kind == "Live" and info.group_id and not info.genres:
                info = brainz.group(info.group_id)
            print(f"{info.kind}\t{artist}\t{album}\t{', '.join(info.genres)}")
            if "musicbrainz" in fields and info.group_id and any(not has_id for _, _, has_id in files):
                recordings = brainz.release_group_recordings(info.group_id)
        except Exception as exc:
            logging.warning("%s / %s: %s", artist, album, exc)
            failures += 1
        for path, _, _ in files:
            failures += enrich_file(path, fields, apply, info, recordings)
    return int(bool(failures))
