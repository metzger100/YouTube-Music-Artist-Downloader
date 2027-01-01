"""One serial worker for ListenBrainz recommendations and watched artists."""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sqlite3
import time
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event

from .album_watch import AlbumArtistWatch
from .config import validate_cover_support
from .discovery import YTMusicDiscoveryProvider
from .errors import is_rate_limit
from .imports import Importer, album_tracks, match_song, resolve_song
from .inputs import parse_artists_file
from .library import PLAYLISTS, Jellyfin, ListenBrainz, Track
from .livealbumtagger import LIVE, MusicBrainz
from .monitor import check_albums
from .utils import read_json, utc_now_iso, write_json_atomic

log = logging.getLogger("ytmad.sync")


@contextmanager
def locked_state(path: Path):
    import fcntl

    path.mkdir(parents=True, exist_ok=True)
    with (path / "sync.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another sync is running") from None
        with closing(sqlite3.connect(path / "sync.sqlite3")) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS watched (
                  artist TEXT, release TEXT, PRIMARY KEY (artist, release)
                );
                CREATE TABLE IF NOT EXISTS backfills (
                  request TEXT PRIMARY KEY NOT NULL
                );
                CREATE TABLE IF NOT EXISTS imports (
                  path TEXT PRIMARY KEY, track TEXT NOT NULL, notified INTEGER DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS polls (
                  source TEXT PRIMARY KEY, checked REAL NOT NULL
                );
            """)
            yield db


class Sync:
    def __init__(self, data: Path, jellyfin: Jellyfin, library: Path, db, plan: bool, *,
                 fix_covers: bool = False):
        self.data = data
        self.jellyfin = jellyfin
        self.db = db
        self.plan = plan
        self.catalog = YTMusicDiscoveryProvider()
        self.mb = MusicBrainz()
        self.importer = Importer(data, library, fix_covers=fix_covers)
        self.rows = []
        self.errors = 0
        self.index = jellyfin.index
        for path, raw in db.execute("SELECT path, track FROM imports"):
            if (library / path).is_file():
                self.index.add(Track(**json.loads(raw)))

    def record(self, source, status, artist="", title="", detail=""):
        self.rows.append(dict(source=source, status=status, artist=artist, title=title, detail=detail))
        if status == "error":
            self.errors += 1
            log.error("%s | %s | %s | %s", source, artist, title, detail)

    def notify(self):
        if self.plan:
            return
        paths = [row[0] for row in self.db.execute("SELECT path FROM imports WHERE notified=0")]
        for start in range(0, len(paths), 100):
            batch = paths[start:start + 100]
            self.jellyfin.notify(batch)
            with self.db:
                self.db.executemany("UPDATE imports SET notified=1 WHERE path=?", [(p,) for p in batch])

    def accept(self, source, track, info):
        if track in self.index:
            self.record(source, "present", track.artist, track.title)
            return
        if self.plan:
            status = "planned"
        else:
            path = self.importer.run(track, info)
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO imports(path, track) VALUES (?, ?)",
                                (path, json.dumps(asdict(track))))
            status = "imported"
        self.index.add(track)
        self.record(source, status, track.artist, track.title, track.album)

    def recommendation(self, source: str, track: Track):
        if not all(track.key):
            self.record(source, "review", track.artist, track.title, "missing metadata")
        elif track.recording.lower() in self.index.recordings or (not track.recording and track in self.index):
            self.record(source, "present", track.artist, track.title)
        else:
            results = self.catalog.client.search(f"{track.artist} {track.title}", filter="songs")
            match = match_song(track, results)
            if match is None:
                self.record(source, "review", track.artist, track.title, "no unique song match")
                return
            album = self.catalog.client.get_album(match.album_id)
            song = resolve_song(match, album)
            if song is None:
                self.record(source, "review", match.artists[0], match.title, "no unique album track")
                return
            if LIVE.search(song.title) or LIVE.search(song.album):
                self.record(source, "live", song.artist, song.title)
                return
            self.jellyfin.load(song.artists)
            if song.video in self.index.videos or (not track.recording and song in self.index):
                self.record(source, "present", song.artist, song.title)
                return
            info = self.mb.recording(song, hint=track.recording)
            if (info.allowed and track.recording and not info.recording_id and song in self.index
                    and replace(song, recording=track.recording) not in self.index):
                self.record(source, "review", song.artist, song.title, "unverified recording ID")
            elif info.allowed:
                self.accept(source, replace(song, recording=info.recording_id), info)
            else:
                status = "live" if info.kind == "Live" else "review"
                self.record(source, status, song.artist, song.title, f"MusicBrainz: {info.kind}")

    def playlists(self, client: ListenBrainz, kinds: list[str], *, audit_only: bool = False) -> bool:
        lookup_failed = False
        try:
            sources = set(kinds) - {"on-repeat"}
            latest = client.latest(sources, page_size=25) if audit_only else client.latest(sources)
        except Exception as exc:
            self.record("listenbrainz", "error", detail=str(exc))
            if is_rate_limit(exc):
                return True
            lookup_failed = True
            latest = {}
        for kind in kinds:
            if kind != "on-repeat" and kind not in latest:
                self.record(kind, "source_error" if audit_only and lookup_failed else "unavailable")
                continue
            try:
                tracks = client.tracks(kind, latest.get(kind, ""))
                if audit_only and not tracks:
                    self.record(kind, "unavailable", detail="No source recordings")
                    continue
                self.jellyfin.load(t.artist for t in tracks if t.artist)
            except Exception as exc:
                self.record(kind, "error", detail=str(exc))
                if is_rate_limit(exc):
                    return True
                continue
            for track in tracks:
                try:
                    if audit_only:
                        status = "review" if not all(track.key) else ("present" if track in self.index else "not_found")
                        self.record(kind, status, track.artist, track.title, track.album)
                    else:
                        self.recommendation(kind, track)
                except Exception as exc:
                    self.record(kind, "error", track.artist, track.title, str(exc))
                    if is_rate_limit(exc):
                        return True
        return False

    def release(self, release) -> bool:
        browse_id = release.browse_id
        if browse_id.startswith("OLAK5uy_"):
            browse_id = self.catalog.client.get_album_browse_id(browse_id)
        album = self.catalog.client.get_album(browse_id)
        songs = album_tracks(album)
        owner = songs[0].album_artist
        info = self.mb.album(owner, album["title"], [song.title for song in songs])
        if info.kind == "Live" or LIVE.search(album["title"]):
            self.record("artists", "live", owner, album["title"])
            return True
        if not info.allowed:
            self.record("artists", "review", owner, album["title"], f"MusicBrainz: {info.kind}")
            return False
        self.jellyfin.load(name for song in songs for name in song.artists)
        for song in songs:
            if LIVE.search(song.title):
                self.record("artists", "live", song.artist, song.title)
            else:
                self.accept("artists", song, info)
        return True

    def remember(self, artist_id, release_ids):
        if not self.plan:
            with self.db:
                self.db.executemany("INSERT OR IGNORE INTO watched VALUES (?, ?)",
                                    [(artist_id, rid) for rid in release_ids])

    def watch(self, request, backfill: bool) -> bool:
        identity = self.catalog.resolve_artist(request)
        if not identity.browse_id or identity.confidence < 0.95:
            self.record("artists", "review", request.query, detail="ambiguous artist")
            return False
        releases = self.catalog.get_releases(identity, complete=True)
        return self.watch_releases(identity, releases, backfill)

    def watch_releases(self, identity, releases, backfill: bool, *,
                       source: str = "artists") -> bool:
        if not releases:
            raise ValueError("Empty artist catalogue")
        channel = identity.browse_id
        seen = {r[0] for r in self.db.execute("SELECT release FROM watched WHERE artist=?", (channel,))}
        if not seen and not backfill:
            self.remember(channel, [r.browse_id for r in releases])
            self.record(source, "baseline", identity.resolved_name, detail=str(len(releases)))
            return True
        complete = True
        for release in releases:
            if release.browse_id in seen:
                continue
            try:
                if self.release(release):
                    self.remember(channel, [release.browse_id])
                else:
                    complete = False
            except Exception as exc:
                if is_rate_limit(exc):
                    raise
                complete = False
                self.record(source, "error", identity.resolved_name, release.title, str(exc))
        return complete

    def artists(self, backfill: bool, *, poll: bool = True) -> bool:
        path = self.data / "input" / "artists.txt"
        if not path.is_file():
            return False
        artists, manual = parse_artists_file(path)
        if manual:
            self.record("artists", "review", detail="Use the original CLI for direct releases")
        requests = {json.dumps(request.to_dict(), sort_keys=True): request for request in artists}
        if backfill and not self.plan:
            with self.db:
                self.db.executemany("INSERT OR IGNORE INTO backfills VALUES (?)", [(key,) for key in requests])
        if not poll:
            return False
        pending = {key for (key,) in self.db.execute("SELECT request FROM backfills")}
        for key, request in requests.items():
            try:
                done = self.watch(request, backfill or key in pending)
                if done and key in pending and not self.plan:
                    with self.db:
                        self.db.execute("DELETE FROM backfills WHERE request=?", (key,))
            except Exception as exc:
                self.record("artists", "error", request.query, detail=str(exc))
                if is_rate_limit(exc):
                    return True
        return False

    def run(self, user: str, kinds: list[str], backfill: bool, scheduled: bool, *,
            album_artist_batch: int = 0):
        started = utc_now_iso()
        rate_limited = bool(kinds) and self.playlists(ListenBrainz(user), kinds)
        try:
            self.notify()
        except Exception as exc:
            self.record("jellyfin", "error", detail=str(exc))
        try:
            last = self.db.execute("SELECT checked FROM polls WHERE source='artists'").fetchone()
            due = not scheduled or not last or datetime.fromtimestamp(last[0]).date() != datetime.now().date()
            if due and (backfill or not rate_limited):
                previous_errors = self.errors
                artist_limit = self.artists(backfill, poll=not rate_limited)
                rate_limited = rate_limited or artist_limit
                if not rate_limited and not self.plan and self.errors == previous_errors:
                    with self.db:
                        self.db.execute("INSERT OR REPLACE INTO polls VALUES ('artists', ?)", (time.time(),))
        except Exception as exc:
            self.record("artists", "error", detail=str(exc))
        album_artist_watch = None
        if album_artist_batch and not rate_limited:
            try:
                album_artist_watch = AlbumArtistWatch(self, album_artist_batch).run()
            except Exception as exc:
                self.record("album-artists", "error", detail=str(exc))
        try:
            self.notify()
        except Exception as exc:
            self.record("jellyfin", "error", detail=str(exc))
        counts = Counter(row["status"] for row in self.rows)
        summary = dict(started=started, finished=utc_now_iso(), plan=self.plan,
                       counts=dict(counts), results=self.rows)
        if album_artist_watch is not None:
            summary["album_artist_watch"] = album_artist_watch
        filename = "sync-plan.json" if self.plan else "sync-report.json"
        write_json_atomic(self.data / "state" / filename, summary)
        log.info("%s: %s", filename, dict(counts))
        return int(bool(self.errors))

    def monitor(self, user: str, kinds: list[str], jellyfin_user: str, batch_size: int, *, daily=False) -> int:
        if not self.plan:
            raise ValueError("Monitoring requires a read-only sync")
        started = utc_now_iso()
        playlists = {}
        if kinds:
            self.playlists(ListenBrainz(user), kinds, audit_only=True)
            if jellyfin_user:
                try:
                    playlists = self.jellyfin.explo_playlists(jellyfin_user, kinds)
                except Exception as exc:
                    self.record("explo", "error", detail=str(exc))
        artists = check_albums(self.catalog, self.db, self.data / "input" / "artists.txt",
                               batch_size, self.record, daily=daily)
        counts = dict(Counter(row["status"] for row in self.rows))
        write_json_atomic(self.data / "state" / "monitor" / "monitor-report.json", {
            "started": started, "finished": utc_now_iso(), "report_only": True,
            "counts": counts, "artists": artists, "explo_playlists": playlists, "results": self.rows,
        })
        log.info("Monitor: %s; checked %d/%d artists; album baselines %d/%d", counts,
                 artists["checked"], artists["selected"], artists["with_baseline"], artists["selected"])
        return int(bool(self.errors))


def once(args):
    data = Path(os.getenv("DATA_ROOT", "/data"))
    library = Path(os.getenv("MUSIC_DIR", "/music"))
    kinds = [s.strip() for s in os.getenv("PLAYLISTS", ",".join(PLAYLISTS)).split(",") if s.strip()]
    user = os.getenv("LISTENBRAINZ_USER", "").strip()
    if set(kinds) - set(PLAYLISTS) or (kinds and not user):
        raise ValueError("Check PLAYLISTS and LISTENBRAINZ_USER")
    key_path = os.getenv("JELLYFIN_API_KEY_FILE")
    token = (Path(key_path).read_text() if key_path else os.getenv("JELLYFIN_API_KEY", "")).strip()
    if not token:
        raise ValueError("Missing Jellyfin API key")
    if "\n" in token or "\r" in token or '"' in token:
        raise ValueError("Invalid Jellyfin API key format")
    report_only = getattr(args, "report_only", False)
    if report_only and (args.backfill or getattr(args, "fix_covers", False)):
        raise ValueError("Report-only cannot be combined with backfill or cover updates")
    read_only = args.mode == "plan" or report_only
    if not read_only and (not library.is_dir() or not os.access(library, os.W_OK)):
        raise ValueError(f"Check write access to {library}")
    fix_covers = not read_only and (
        getattr(args, "fix_covers", False) or os.getenv("FIX_COVERS", "").strip().lower() in {"1", "true"}
    )
    if fix_covers:
        validate_cover_support()
    album_artist_batch = 0
    if not report_only and os.getenv("WATCH_JELLYFIN_ARTISTS", "").strip().lower() in {"1", "true"}:
        album_artist_batch = int(os.getenv("JELLYFIN_WATCH_BATCH_SIZE", "100"))
        if album_artist_batch < 1:
            raise ValueError("JELLYFIN_WATCH_BATCH_SIZE must be a positive integer")
    state = data / "state" / "monitor" if report_only else data / "state"
    with locked_state(state) as db:
        jellyfin = Jellyfin(os.environ["JELLYFIN_URL"], token, os.getenv("JELLYFIN_LIBRARY", "Musik"),
                            os.getenv("JELLYFIN_MUSIC_PATH", "/data/audio/Musik"))
        service = Sync(data, jellyfin, library, db, read_only, fix_covers=fix_covers)
        if report_only:
            batch_size = int(os.getenv("MONITOR_ARTIST_BATCH_SIZE", "50"))
            if batch_size < 1:
                raise ValueError("MONITOR_ARTIST_BATCH_SIZE must be a positive integer")
            daily = os.getenv("MONITOR_ARTIST_DAILY", "").strip().lower() in {"1", "true"}
            return service.monitor(user, kinds, os.getenv("JELLYFIN_USERNAME", ""), batch_size, daily=daily)
        return service.run(user, kinds, args.backfill, args.mode == "serve",
                           album_artist_batch=album_artist_batch)


def next_run(times, now):
    # Local wall clock, including daylight saving changes via the container TZ.
    for day in (now.date(), now.date() + timedelta(days=1)):
        for when in sorted(times):
            candidate = datetime.combine(day, when)
            if candidate > now:
                return candidate


def health_file() -> Path:
    default = Path(os.getenv("DATA_ROOT", "/data")) / "state" / "sync-health.json"
    return Path(os.getenv("SYNC_HEALTH_FILE") or default)


def healthcheck() -> int:
    try:
        health = read_json(health_file(), default=None)
    except (OSError, UnicodeError):
        return 1
    if not isinstance(health, dict) or health.get("status") != "ok":
        return 1
    deadline = health.get("healthy_until")
    return int(not (isinstance(deadline, (int, float)) and time.time() < deadline))


def main(argv=None):
    from .commands import SYNC_COMMANDS, add_sync_options

    parser = argparse.ArgumentParser(description="Synchronise ListenBrainz and watched artists with Jellyfin")
    parser.add_argument("mode", choices=tuple(SYNC_COMMANDS), nargs="?", default="plan")
    add_sync_options(parser)
    return run_command(parser.parse_args(argv), parser)


def run_once(args: argparse.Namespace) -> int:
    try:
        return once(args)
    except Exception as exc:
        log.error("Sync failed: %s", exc)
        return 1


def run_command(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    os.umask(0o002)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        times = [datetime.strptime(s.strip(), "%H:%M").time()
                 for s in os.getenv("SYNC_TIMES", "06:30,08:30,10:30").split(",")]
    except ValueError:
        parser.error("Use a comma-separated list of HH:MM for SYNC_TIMES")
    if args.mode != "serve":
        return run_once(args)

    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    path = health_file()
    health = {"status": "starting", "last_success": None}
    write_json_atomic(path, health)
    while not stop.is_set():
        result = run_once(args)
        wake = next_run(times, datetime.now())
        health["last_attempt"] = utc_now_iso()
        health["status"] = "failed" if result else "ok"
        if not result:
            health["last_success"] = health["last_attempt"]
            # A running pass has two hours beyond its scheduled start to finish.
            health["healthy_until"] = wake.timestamp() + 2 * 3600
        write_json_atomic(path, health)
        log.info("Next sync at %s", wake)
        stop.wait(max(0, wake.timestamp() - time.time()))
    health["status"] = "stopped"
    write_json_atomic(path, health)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
