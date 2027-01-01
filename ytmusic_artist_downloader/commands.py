"""Shared command-line interface for synchronization, tagging and downloads."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import __version__, cli
from .config import ALBUM_FIELDS, DEFAULT_ALBUM_FIELDS, DEFAULT_COVER_MAX_PX, DEFAULT_COVER_QUALITY

SYNC_COMMANDS = {
    "plan": "Preview missing tracks and new releases.",
    "sync": "Run a single Jellyfin sync.",
    "serve": "Run Jellyfin sync on a schedule.",
}


def add_sync_options(parser: argparse.ArgumentParser, *, can_write: bool = True) -> None:
    parser.add_argument("--backfill", action="store_true",
                        help="Include the initial catalogue of new artists. Unfinished backfills resume on later runs.")
    if can_write:
        parser.add_argument("--fix-covers", action="store_true",
                            help="Square embedded covers on newly imported tracks.")
        parser.add_argument("--report-only", action="store_true",
                            help="Report recommendation gaps and new albums without importing audio.")


def add_live_album_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("-p", "--path", type=Path, required=True,
                        help="Music directory to scan.")
    parser.add_argument("--apply", action="store_true",
                        help="Write the selected tag additions.")
    add_album_fields_option(parser)


def parse_album_fields(value: str) -> frozenset[str]:
    fields = frozenset(part.strip() for part in value.split(","))
    if not fields.issubset(ALBUM_FIELDS):
        raise argparse.ArgumentTypeError("Use a comma-separated list of genre,musicbrainz,bpm,live.")
    return fields


def add_album_fields_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--fields", type=parse_album_fields, default=DEFAULT_ALBUM_FIELDS,
                        help="Comma-separated fields: genre,musicbrainz,bpm,live. Default: genre,live.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ytmad",
        description="Sync music with Jellyfin, review live albums and run manual downloads.",
        epilog="Run ytmad AREA --help for actions or ytmad AREA ACTION --help for options.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    areas = parser.add_subparsers(title="areas", dest="area", metavar="AREA")

    library = add_area(areas, "library", "Plan and run Jellyfin imports.")
    for mode, summary in SYNC_COMMANDS.items():
        command = library.add_parser(mode, help=summary, description=summary)
        if mode == "plan":
            command.epilog = "Writes a plan report without importing audio or notifying Jellyfin."
        add_sync_options(command, can_write=mode != "plan")
        command.set_defaults(command_parser=command, mode=mode)

    albums = add_area(areas, "albums", "Scan and tag existing M4A albums.")
    for action, summary in (
        ("scan", "Preview additions to album and track tags."),
        ("tag", "Add selected fields to album and track tags."),
    ):
        command = albums.add_parser(action, help=summary, description=summary)
        command.add_argument("path", type=Path, metavar="DIRECTORY", help="Music directory to scan.")
        add_album_fields_option(command)
        command.set_defaults(command_parser=command, apply=action == "tag")

    covers = albums.add_parser("fix-covers", help="Crop embedded covers to a square.",
                               description="Crop embedded M4A, M4B and MP4 covers to a square.")
    covers.add_argument("path", metavar="DIRECTORY", type=Path, help="Music directory to scan.")
    covers.add_argument("--dry-run", action="store_true", help="Report changes without writing tags.")
    covers.add_argument("--jobs", type=int, default=min(4, os.cpu_count() or 1),
                        help="Parallel workers. Default: up to 4.")
    covers.add_argument("--max-px", type=int, default=DEFAULT_COVER_MAX_PX,
                        help="Maximum side length for cropped covers. Default: %(default)s.")
    covers.add_argument("--quality", type=int, default=DEFAULT_COVER_QUALITY,
                        help="JPEG quality for cropped covers. Default: %(default)s.")
    covers.set_defaults(command_parser=covers)

    download = add_area(areas, "download", "Download music using local input files.")
    for action, summary in (
        ("artists", "Download releases for the artists in a file."),
        ("releases", "Download the release URLs or IDs in a file."),
    ):
        command = download.add_parser(action, help=summary, description=summary,
                                      usage="%(prog)s FILE [OPTIONS]")
        cli.add_download_options(command, source=action)

    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] in SYNC_COMMANDS:
        # Existing Compose commands can pass plan, sync or serve directly.
        arguments.insert(0, "library")
    args = parser.parse_args(arguments)
    if not getattr(args, "action", None):
        getattr(args, "command_parser", parser).print_help()
        return 0
    if args.area == "download":
        return cli.run_command(args)

    return run_library_or_album_command(args)


def add_area(areas, name: str, summary: str):
    parser = areas.add_parser(name, help=summary, description=summary,
                              epilog=f"Run ytmad {name} ACTION --help for options.")
    parser.set_defaults(command_parser=parser)
    return parser.add_subparsers(title="actions", dest="action", metavar="ACTION")


def run_library_or_album_command(args: argparse.Namespace) -> int:
    try:
        if args.area == "albums":
            if args.action == "fix-covers":
                from . import covers

                return covers.run_command(args, args.command_parser)
            from . import livealbumtagger

            return livealbumtagger.run_command(args, args.command_parser)

        from . import sync

        return sync.run_command(args, args.command_parser)
    except ModuleNotFoundError as exc:
        if exc.name not in {"requests", "mutagen", "PIL"}:
            raise
        args.command_parser.exit(
            1,
            "Install the optional dependencies from the checkout "
            "with python -m pip install '.[sync]'.\n",
        )
