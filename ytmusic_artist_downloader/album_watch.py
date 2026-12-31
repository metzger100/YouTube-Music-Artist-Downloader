"""Discover and poll Jellyfin album artists using a persistent batch queue."""

from __future__ import annotations

import json
import time
from collections import Counter
from datetime import datetime
from itertools import islice
from typing import TYPE_CHECKING

from .discovery import DiscoveryNoMatchError
from .inputs import parse_artists_file
from .library import album_name
from .models import ArtistIdentity, ArtistRequest
from .planner import JobState
from .utils import normalize_name

if TYPE_CHECKING:
    from .sync import Sync

IGNORED_CREDITS = {
    "various artists", "verschiedene interpreten", "various", "unknown", "unknown artist",
    "unbekannt", "unbekannter interpret",
}
DAY = 86400

SCHEMA = """
    CREATE TABLE IF NOT EXISTS album_watch (
        artist_key TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        albums TEXT NOT NULL,
        active INTEGER NOT NULL DEFAULT 1,
        channel TEXT,
        resolved_name TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        detail TEXT NOT NULL DEFAULT '',
        due REAL NOT NULL DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS album_watch_due ON album_watch (active, due);
"""


class AlbumArtistWatch:
    def __init__(self, sync: Sync, limit: int):
        self.sync = sync
        self.db = sync.db
        self.limit = limit

    def read_candidates(self):
        candidates: dict[str, tuple[str, set[str]]] = {}
        for name, albums in self.sync.jellyfin.album_artists().items():
            if normalize_name(name) not in IGNORED_CREDITS:
                candidates.setdefault(name.casefold(), (name, set()))[1].update(albums)
        return candidates

    def excluded(self) -> set[str]:
        directory = self.sync.data / "input"
        manual = directory / "artists.txt"
        ignored = directory / "ignored-artists.txt"
        artists = parse_artists_file(manual)[0] if manual.is_file() else []
        names = {normalize_name(request.query) for request in artists}
        if ignored.is_file():
            names.update(normalize_name(line) for line in ignored.read_text(encoding="utf-8").splitlines()
                         if line.strip() and not line.lstrip().startswith("#"))
        return names

    def refresh(self):
        last = self.db.execute("SELECT checked FROM polls WHERE source='album-artists'").fetchone()
        if last and datetime.fromtimestamp(last[0]).date() == datetime.now().date():
            return
        candidates = self.read_candidates()
        rows = [(key, name, json.dumps(sorted(albums))) for key, (name, albums) in candidates.items()]
        with self.db:
            self.db.execute("UPDATE album_watch SET active=0")
            self.db.executemany("""
                INSERT INTO album_watch(artist_key, name, albums) VALUES (?, ?, ?)
                ON CONFLICT(artist_key) DO UPDATE SET
                    active=1, name=excluded.name, albums=excluded.albums,
                    due=CASE WHEN album_watch.status='review' AND album_watch.albums<>excluded.albums
                        THEN 0 ELSE album_watch.due END
                """, rows)
            self.db.execute("INSERT OR REPLACE INTO polls VALUES ('album-artists', ?)", (time.time(),))

    def run(self) -> dict:
        excluded = self.excluded()
        if self.sync.plan:
            candidates = [(name, albums) for name, albums in self.read_candidates().values()
                          if normalize_name(name) not in excluded]
            for name, albums in sorted(candidates, key=lambda row: (-len(row[1]), row[0].casefold()))[:10]:
                self.sync.record("album-artists", "candidate", name,
                                 detail=f"{len(albums)} releases in Jellyfin")
            return {"eligible": len(candidates), "batch_size": self.limit}

        self.db.executescript(SCHEMA)
        try:
            self.refresh()
        except Exception as exc:
            # Keep polling the previous list when Jellyfin's catalogue read fails.
            self.sync.record("album-artists", "error", detail=str(exc))
        completed = JobState(self.sync.data / "state").completed_job_ids()
        queue = self.db.execute("""
            SELECT artist_key, name, albums, channel, resolved_name FROM album_watch
            WHERE active=1 AND due<=? ORDER BY due, artist_key
            """, (time.time(),))
        # Materialize the batch before advancing the same queue.
        batch = list(islice((row for row in queue if normalize_name(row[1]) not in excluded), self.limit))
        checked = 0
        for key, name, albums, channel, resolved_name in batch:
            if checked:
                time.sleep(1)
            checked += 1
            if self.poll(key, name, json.loads(albums), channel, resolved_name, completed):
                break

        counts = Counter()
        unresolved = []
        for name, status, detail in self.db.execute(
            "SELECT name, status, detail FROM album_watch WHERE active=1 ORDER BY artist_key"
        ):
            if normalize_name(name) in excluded:
                continue
            counts[status] += 1
            if status == "review":
                unresolved.append({"artist": name, "detail": detail})
        return {"eligible": sum(counts.values()), "checked": checked, "batch_size": self.limit,
                "unresolved": unresolved, **counts}

    def poll(self, key, name, albums, channel, resolved_name, completed) -> bool:
        catalog = self.sync.catalog
        status, delay, detail = "monitoring", DAY, ""
        rate_limited = False
        try:
            identity = (ArtistIdentity(name, resolved_name, channel, 1.0) if channel
                        else catalog.resolve_artist(ArtistRequest(name), strict=True))
            releases = catalog.get_releases(identity, complete=True)
            if not channel and not set(albums).intersection(album_name(release.title) for release in releases):
                raise DiscoveryNoMatchError("No matching release title in the Jellyfin library")
            errors = self.sync.errors
            start = len(self.sync.rows)
            self.sync.watch_releases(identity, releases, completed, False, source="album-artists")
            channel, resolved_name = identity.browse_id, identity.resolved_name
            if self.sync.errors != errors:
                status, delay = "retry", 6 * 3600
                rate_limited = any(is_rate_limit(row["detail"]) for row in self.sync.rows[start:]
                                   if row["status"] == "error")
        except DiscoveryNoMatchError as exc:
            status, delay = "review", 14 * DAY
            detail = str(exc)
            self.sync.record("album-artists", status, name, detail=detail)
        except Exception as exc:
            status, delay = "retry", 6 * 3600
            detail = str(exc)
            rate_limited = is_rate_limit(detail)
            self.sync.record("album-artists", "error", name, detail=detail)
        with self.db:
            self.db.execute("""
                UPDATE album_watch SET channel=?, resolved_name=?, status=?, detail=?, due=?
                WHERE artist_key=?
                """, (channel, resolved_name, status, detail, time.time() + delay, key))
        return rate_limited


def is_rate_limit(message: str) -> bool:
    return "429" in message or "too many requests" in message.casefold()
