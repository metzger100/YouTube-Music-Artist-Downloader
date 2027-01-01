# YouTube Music Artist Downloader

Keep a Jellyfin music library up to date from ListenBrainz recommendations and
a list of artists you follow. You can also run the original command-line
downloader for individual releases or whole discographies.

| Goal | Entry point |
| --- | --- |
| Preview missing songs and new releases | `ytmad library plan` |
| Run one Jellyfin import | `ytmad library sync` |
| Run Jellyfin imports on a schedule | `ytmad library serve` |
| Monitor recommendations and artist albums without importing audio | `ytmad library serve --report-only` |
| Preview additions to existing M4A tags | `ytmad albums scan DIRECTORY` |
| Add selected fields to existing M4A tags | `ytmad albums tag DIRECTORY` |
| Square embedded album covers | `ytmad albums fix-covers DIRECTORY` |
| Download releases by artist | `ytmad download artists ARTISTS_FILE` |
| Download a list of releases | `ytmad download releases RELEASES_FILE` |

Commands follow `ytmad AREA ACTION [PATH]`. Use `ytmad --help` for areas,
`ytmad AREA --help` for actions and `ytmad AREA ACTION --help` for options.
Existing scripts can still use `ytmad-sync`, `livealbumtagger` and
`ytmusic-artist-downloader`.

For read-only monitoring, use `library sync --report-only` for a single pass or
`library serve --report-only` for scheduled passes. The watch list is
`input/artists.txt`, `MONITOR_ARTIST_BATCH_SIZE` controls how many artists are
checked per pass, and `JELLYFIN_USERNAME` selects whose Explo playlists to
inspect. The first successful catalogue check establishes a baseline for each
artist. The report and SQLite state are stored under `state/monitor/`.
To check the whole list once a day, set `MONITOR_ARTIST_BATCH_SIZE` to at least
the size of the list, `MONITOR_ARTIST_DAILY=true`, and one `SYNC_TIMES` value.
Successful checks become due again on the next local calendar day.
For Docker Compose, `compose.monitor.yaml` mounts the music library read-only
and expects `YTMAD_MONITOR_DATA`, `YTMAD_MONITOR_MUSIC`, and
`YTMAD_MONITOR_KEY_FILE` to point to host paths. Set `JELLYFIN_URL` and, when
recommendations are enabled, `LISTENBRAINZ_USER`. For artist-only monitoring,
set `PLAYLISTS=`.

For a German installation guide, see [Musik für Jellyfin automatisch ergänzen](NAS.md).
Use the downloader for music you have permission to download.

## How sync chooses music

**YouTube Music determines the title, track artists, album artists and album.**
Both import paths use the same album track list. The service keeps the spelling
and order of the credits, including guest artists, and takes the track number
from the release. The first album artist determines the destination folder.

- **ListenBrainz** supplies recommendations to search for. The service reads the
  latest Daily Jams, Weekly Exploration and Weekly Jams. On Repeat uses the top
  30 recordings from the monthly statistics. Only the matching song is selected.
- **Artist monitoring** records the current release IDs on the first successful
  sync for each artist. Subsequent runs check newly listed albums, EPs and
  singles, including reissues. Use `--backfill` on the first sync for a new
  artist to include their existing catalogue.
- **MusicBrainz** identifies live releases and supplies genres and verified IDs.
  Sync accepts albums, compilations, EPs and singles. It skips live releases and
  holds uncertain matches for review.
- **Jellyfin** supplies the existing tracks for the artists being checked.
  Matching uses recording IDs when available, otherwise normalized artist and
  title with a five-second tolerance when both durations are known. Local import
  records cover the gap until Jellyfin indexes a file.

The worker uses yt-dlp and FFmpeg to prepare M4A files, applies the album tags,
then publishes each file without overwriting an existing path. It reports new
paths to Jellyfin. Manual releases are checked against the Jellyfin library
like other existing music. A rate limit ends new work for that pass and
pending Jellyfin notifications can still be sent. If you use
[Explo](https://github.com/LumePart/Explo), keep
`--download-mode skip` and let Explo rebuild the playlists after indexing.

## Docker Compose quick start

The image includes Python, yt-dlp, FFmpeg and Deno. The worker runs as
`1001:100` and needs no inbound port. Docker Compose v2 and a filesystem
supporting hard links in the destination directory are required.

### 1. Configure the host

From a fresh checkout, copy the example and edit the local file.

```bash
cp .env.example .env
```

| Setting | What to set |
| --- | --- |
| `AUDIO_ROOT` | Absolute host directory containing `Musik/` and `YouTube-Music-Artist-Downloader/` |
| `JELLYFIN_URL` | Server URL reachable from the worker, including any base path |
| `JELLYFIN_LIBRARY` | Exact name of the Jellyfin music library |
| `JELLYFIN_MUSIC_PATH` | Library location as seen by Jellyfin, for example `/data/audio/Musik` |
| `JELLYFIN_API_KEY` | Jellyfin API key in the local `.env` |
| `LISTENBRAINZ_USER` | Public ListenBrainz username for recommendations |
| `PLAYLISTS` | Comma-separated list of sources. Set `PLAYLISTS=` for artist monitoring alone |
| `SYNC_TIMES` | Local times in Europe/Berlin, default `06:30,08:30,10:30` |
| `FIX_COVERS` | Set to `1` to square embedded covers on new Jellyfin imports |
| `WATCH_JELLYFIN_ARTISTS` | Set to `1` to monitor album artists from the configured Jellyfin library |
| `JELLYFIN_WATCH_BATCH_SIZE` | Maximum automatic artist checks per sync pass. Default `100` |

The two host directories must already exist and be writable by the worker.
In this example, replace `/srv/audio` with your configured `AUDIO_ROOT`.
The worker sees the downloader directory as `/data` and the music library as
`/music`. The library mount and the Jellyfin location must point to the same files.

```text
/srv/audio/
├── Musik/
└── YouTube-Music-Artist-Downloader/
    ├── input/artists.txt
    ├── state/
    └── work/
```

Enter the key as `JELLYFIN_API_KEY` in the local, Git-ignored `.env`.

### 2. Choose artists and preview

To watch the library's album artists, set `WATCH_JELLYFIN_ARTISTS=1` in
`.env`. This works with an empty or absent `input/artists.txt`. Add one
artist per line to that file for manual entries or to pin a YouTube Music
channel ID. Manual entries take precedence over automatic matches.

```text
# An artist name or a name followed by a YouTube Music channel ID
Björk
AC/DC, UCVm4YdI3hobkwsHTTOMVJKg
```

```bash
docker compose build
docker compose run --rm --pull never ytmusic-artist-downloader library plan
```

Inspect `state/sync-plan.json` in the downloader directory. A plan contacts the
catalogues, reads Jellyfin and initializes local state. It writes the report
without importing audio, saving an artist baseline or notifying Jellyfin.
With automatic monitoring enabled, the plan also counts eligible album artists
and shows up to ten examples. Automatic catalogue matching begins on a real sync.

| Result | Meaning |
| --- | --- |
| `baseline` | Number of releases to remember for a newly watched artist |
| `candidate` | Jellyfin album artist eligible for automatic matching |
| `present` | Already covered by the library, import history or current plan |
| `planned` / `imported` | Selected in preview or successfully published |
| `live` / `review` | Excluded live version or unresolved identification |
| `unavailable` | The requested playlist was absent from the returned list |
| `error` | A request or import failed. Check the detail and retry |

### 3. Start the worker

```bash
docker compose up -d --no-build --pull never
docker compose logs -f --tail=50
```

The worker runs immediately, then at `SYNC_TIMES`. It checks the manual artist
list once per day. Adjust the schedule to allow indexing
before your playlist manager runs. For a single pass, run
`docker compose run --rm ytmusic-artist-downloader library sync`.

For an initial catalogue import, pass `--backfill` to `library plan` and then
to `library sync` before starting the scheduled worker. The flag applies to
every new artist in the file. The worker retries unfinished backfills on later
runs while their artist entries remain in the file.

The latest run writes `state/sync-report.json`. Back up `input/` and `state/`
together. The SQLite database `state/sync.sqlite3` holds baselines, imports
and pending Jellyfin notifications. A lock prevents overlapping syncs.
Failed imports retain their workspace under `work/sync/`.

`docker compose ps` shows worker health. The first successful pass makes the
worker healthy. A failed pass or a pass that has not finished within two hours
of its scheduled start makes the health check fail. Check the worker logs for
startup errors. When running `library serve` directly, the worker writes its
health status and last successful pass to `state/sync-health.json` under
`DATA_ROOT`. Set `SYNC_HEALTH_FILE` to use a different path.

### Automatic album artist monitoring

The worker refreshes album credits from the configured Jellyfin music library
once per day. For a new artist it requires an exact normalized artist name
and a release title shared by Jellyfin and YouTube Music. Compilation credits
such as Various Artists are skipped. To exclude other names from the automatic
list, add one per line to `input/ignored-artists.txt`.

The first successful match establishes the starting catalogue. Automatic
monitoring imports releases discovered after that baseline. `--backfill`
applies to manually listed artists. The SQLite queue retains matched channel
IDs and checks at most `JELLYFIN_WATCH_BATCH_SIZE` artists per sync pass.
Coverage and polling frequency depend on library size and schedule. Artists
with missing or ambiguous matches appear under
`album_artist_watch.unresolved` in `state/sync-report.json`. They are retried
after 14 days or when Jellyfin provides different release titles.

## Enrich tags on existing albums

The album commands run independently of scheduled imports. `scan` previews
additions and reports uncertain matches. `tag` applies the additions.

```bash
ytmad albums scan '/path/to/artist' --fields genre,musicbrainz,bpm,live
ytmad albums tag '/path/to/artist' --fields genre,musicbrainz,bpm,live
```

| Field | What it adds |
| --- | --- |
| `genre` | Missing genre tags from MusicBrainz |
| `musicbrainz` | Missing release group and recording IDs. A recording needs a unique title and duration match across the release group's editions |
| `bpm` | An estimate from up to 90 seconds of local audio, stored in the MP4 tempo tag |
| `live` | A `live` value in `MusicBrainz Album Type` for confirmed live releases |

The default fields are `genre,live`. Existing genre, ID and tempo values are
preserved. The additions leave title, track artists, album artists and album
as stored in the file. BPM-only runs skip MusicBrainz.

The Docker image includes FFmpeg and librosa for tempo estimation. For a
local installation, add the `bpm` extra with
`python -m pip install -e '.[metadata,bpm]'` and have FFmpeg on your path.
In Compose, pass the same command after the service name and use its mounted
music path, for example `/music/AC⧸DC`.

## Square embedded covers

`ytmad albums fix-covers DIRECTORY` recursively processes embedded covers in
M4A, M4B and MP4 files. It crops rectangular covers from the centre and saves
them as JPEGs at up to 1000 × 1000 pixels with quality 90. Square covers and
the audio stream are preserved. Use `--max-px`, `--quality` and `--jobs` to
adjust the conversion or the number of workers.

```bash
ytmad albums fix-covers /path/to/music --dry-run
ytmad albums fix-covers /path/to/music
```

In Compose, pass `albums fix-covers /music --dry-run` to the downloader service.
Use `--fix-covers` with `library sync`, `library serve` or either manual download
action to apply the same crop before publishing new files. With Compose, set
`FIX_COVERS=1` in `.env` to enable it for scheduled imports.

## Manual downloads

Use the standalone CLI for direct releases and catalogue downloads. Its
release jobs use local files and their own resume state. Jellyfin, ListenBrainz
and the automatic live filter belong to the sync service.

Install from the repository with Python 3.10+ and FFmpeg on your path. The
`sync` extra includes the Python dependencies for all three commands. The
scheduled worker requires Linux file locking.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[sync]'
ytmad download artists artists.txt --dry-run
```

### Input formats

The manual CLI accepts blank lines, `#` comments and the following entries.
Replace placeholder IDs with the IDs of your releases.

```text
Artist name
Artist name, https://music.youtube.com/channel/UCxxxxxxxxxxxx
Artist name, UCxxxxxxxxxxxx
Artist name, https://music.youtube.com/browse/MPREb_xxxxxxxx
Artist name, MPREb_xxxxxxxx
```

```bash
ytmad download artists artists.txt
ytmad download releases releases.txt
ytmad download artists --help
```

- **Resume** by repeating the command. Downloads resume from their own
  workspaces. The completion log records published files for each output
  directory. Releases with missing files or older completion records without
  file paths are checked again. A run with failed jobs exits with code 1.
  Check `state/failed-jobs.jsonl` for details.
- **Discovery** reuses complete results for the same artist input. Use
  `--refresh-discovery` to fetch the catalogue again and update the cache.
  When discovery is incomplete, the command processes the releases it found
  and exits with code 1. Repeat the command to retry discovery. Check
  `cache/discovery-errors.jsonl` for details. `--fail-fast` stops scheduling
  jobs after a download failure.
- **Storage** defaults to `music/` with the `merge-safe` conflict policy.
  The planned artist controls the manual output folder. Conflict policies
  apply to individual release folders. `replace-existing` prepares the new
  release before moving the old copy aside. Staged audio stays in the work
  directory until publication completes. Manual commands sharing an output
  directory take turns publishing. If a command already uses the work, state,
  or cache directory, a second command exits with an error. Use
  `--no-metadata-patch` to keep extractor tags for uniquely matched tracks.
- **Authentication** defaults to `--auth none`. For an authorized session,
  use `--auth cookies --cookies /path/to/cookies.txt` with a Netscape cookie file.
  Keep session files private.
- **Pacing** defaults to one worker and two concurrent fragments. For rate
  limits, pause and reduce concurrency. Additional yt-dlp arguments can be
  passed through `--yt-dlp-args` or repeated `--yt-dlp-arg` options.

## Development and releases

```bash
python -m pip install -e '.[dev]'
python -m pytest
make ci
```

The tests use local fixtures and mocks. FFmpeg enables the silent M4A
round-trip tests. `make ci` requires Docker and Compose. It runs the container
tests, builds the runtime image, validates Compose and checks the entry points.
See [AGENTS.md](AGENTS.md) for module boundaries and regression checks.

[GitHub Actions](.github/workflows/container.yml) runs the checks for pull
requests, pushes to `main` and manual runs. Pushing a version tag matching
`v*` also publishes the tested image to
`ghcr.io/metzger100/youtube-music-artist-downloader:<tag>`.
Set `YTMAD_IMAGE` to an available version, run `docker compose pull` and
recreate the worker to use it.
