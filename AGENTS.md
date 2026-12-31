# Project guide

This file is the shared engineering guide for Codex and Claude Code. Keep
`CLAUDE.md` as a single import of this file. User-facing setup belongs in
[README.md](README.md) and the German [NAS guide](NAS.md).

## Where to make changes

- `ytmad` dispatches from `ytmusic_artist_downloader/commands.py`. Use
  `ytmad AREA ACTION [PATH]` for new commands. Reuse argument definitions
  and handlers for the legacy entry points.
- `ytmusic_artist_downloader/sync.py` coordinates `plan`, `sync` and `serve`,
  the file lock, SQLite state and Jellyfin notifications.
  `album_watch.py` manages the persisted queue for Jellyfin album artists.
- `library.py` reads ListenBrainz and Jellyfin and indexes tracks.
  `discovery.py` handles artist and release discovery. Isolate upstream
  parser compatibility fixes in `ytmusicapi_compat.py`.
- `imports.py` resolves the YouTube Music album row, tags staged tracks and
  publishes them. `metadata.py` reuses this mapping for manual downloads.
  `livealbumtagger.py` owns MusicBrainz lookups. `enrichment.py` plans and
  applies additive tags to existing files. `tempo.py` handles local BPM estimation.
- `covers.py` owns embedded artwork correction for existing files and staged
  downloads. Keep cover repair opt-in and preserve audio and catalogue tags.
- `cli.py` is the manual entry point. Keep parsing, planning, downloads and
  filesystem operations in `inputs.py`, `planner.py`, `downloader.py` and
  `storage.py`. Check shared callers before changing these modules.

## Contracts to preserve

- YouTube Music owns title, track artists, album artists and album. Preserve
  spelling and all credits in order. Resolve both sync paths through
  `album_track` and write the four tags through `apply_catalog_tags`.
  ListenBrainz provides search hints. MusicBrainz supplies verified IDs,
  genres and live classification. Keep live markers out of album titles.
- A plan may initialize local storage and write its report. Imports, durable
  artist baselines and Jellyfin notifications require an actual sync.
  Preview-only catalogues must never become baselines. Backfill is opt-in.
- Preserve recording-ID precedence, duration checks and ambiguity handling.
  Keep Jellyfin reads scoped and paginated. Register completion after a
  successful publish and retry outstanding notifications after restart.
- Keep sync publication atomic and protect existing files. Stage changes
  before moving media. Preserve the manual CLI's explicit conflict policies.
- Maintain compatibility with saved JSON, JSONL, SQLite rows and job IDs.
  For schema or identity changes, exercise a restart with old data and a
  retry after an interrupted operation.
- Keep credentials, cookies, personal paths, library reports and audio out
  of source control, build contexts and logs. Put sample settings in
  `.env.example`. Store the Jellyfin key in the Git-ignored deployment `.env`.

## Verification

Use Python 3.10+ and a project virtual environment. From the repository root,
install `python -m pip install -e '.[dev]'` and run `python -m pytest`.
Install FFmpeg for the silent M4A tests. Keep routine checks offline with
fixture responses, temporary directories and generated silence.

- For catalogue changes, exercise mismatched source names, featured artists,
  live versions and ambiguous results in `tests/test_sync.py` and
  `tests/test_metadata.py`. Check the tags written to disk.
- For scheduling or state changes, cover a first run, subsequent run,
  failure and retry. Preserve compatibility with a previously saved state.
- For Docker, packaging or Compose changes, run `make ci` with Docker
  and Compose available. Check `docker compose config --quiet` both with
  example settings and with default values. Keep the image runnable as
  `1001:100` with a read-only root filesystem.
- Update the CLI help and relevant guide when defaults, flags, environment
  variables or deployment steps change. Keep the Python package installable
  without Docker. Review the staged diff and run `git diff --cached --check`.

The workflow in `.github/workflows/container.yml` publishes a package on
`v*` tags. Create a version tag only for an explicitly requested release.
