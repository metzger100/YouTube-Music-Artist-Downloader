"""Square embedded covers using the crop from the supplied fix_m4a_covers.py."""

from __future__ import annotations

import os
import stat
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from io import BytesIO
from itertools import islice
from pathlib import Path

from mutagen import MutagenError
from mutagen.mp4 import MP4, MP4Cover
from PIL import Image

from .config import DEFAULT_COVER_MAX_PX, DEFAULT_COVER_QUALITY
from .metadata import save_tags_atomically

EXTENSIONS = {".m4a", ".m4b", ".mp4"}


def cover_files(directory: Path):
    for folder, _, names in os.walk(directory, onerror=raise_walk_error):
        for name in names:
            path = Path(folder, name)
            if path.suffix.lower() in EXTENSIONS:
                yield path


def raise_walk_error(error: OSError) -> None:
    raise error


def square_cover(cover: MP4Cover, max_px: int, quality: int) -> MP4Cover:
    with Image.open(BytesIO(cover)) as image:
        width, height = image.size
        if width == height:
            return cover
        side = min(width, height)
        left, top = (width - side) // 2, (height - side) // 2
        cropped = image.crop((left, top, left + side, top + side)).convert("RGB")
        cropped.thumbnail((max_px, max_px), Image.Resampling.LANCZOS)
        with BytesIO() as output:
            cropped.save(output, "JPEG", quality=quality, optimize=True, progressive=True)
            return MP4Cover(output.getvalue(), imageformat=MP4Cover.FORMAT_JPEG)


def fix_file(path: Path, *, max_px=DEFAULT_COVER_MAX_PX, quality=DEFAULT_COVER_QUALITY,
             dry_run=False) -> str:
    original = path.lstat()
    if not stat.S_ISREG(original.st_mode):
        return "skipped"
    audio = MP4(path)
    covers = audio.tags.get("covr", []) if audio.tags is not None else []
    if not covers:
        return "no_cover"
    updated = [square_cover(cover, max_px, quality) for cover in covers]
    if all(before is after for before, after in zip(covers, updated)):
        return "already_square"
    if dry_run:
        return "would_fix"

    audio["covr"] = updated
    save_tags_atomically(path, audio, original)
    return "fixed"


def cover_result(path, **options):
    try:
        return fix_file(path, **options), path, ""
    except (OSError, MutagenError, Image.DecompressionBombError) as exc:
        return "error", path, str(exc)


def run_command(args, parser) -> int:
    if not args.path.is_dir():
        parser.error("Choose an existing music directory")
    if args.jobs < 1 or args.max_px < 1 or not 1 <= args.quality <= 100:
        parser.error("Use positive --jobs and --max-px and --quality between 1 and 100")

    counts = Counter()
    worker = partial(cover_result, max_px=args.max_px, quality=args.quality, dry_run=args.dry_run)
    paths = cover_files(args.path)
    try:
        with ProcessPoolExecutor(max_workers=args.jobs) as executor:
            while batch := list(islice(paths, args.jobs * 32)):
                for status, path, detail in executor.map(worker, batch):
                    counts[status] += 1
                    if status == "error":
                        print(f"{path}: {detail}", file=sys.stderr)
                    elif status in {"would_fix", "fixed"}:
                        print(f"{status}\t{path}")
                    if sum(counts.values()) % 1000 == 0:
                        print(f"Processed {sum(counts.values())} files", file=sys.stderr, flush=True)
    except OSError as exc:
        print(f"Cover scan failed: {exc}", file=sys.stderr)
        counts["error"] += 1
    summary = ", ".join(f"{key}={value}" for key, value in sorted(counts.items()))
    print(summary or "No supported files found.")
    return int(bool(counts["error"]))
