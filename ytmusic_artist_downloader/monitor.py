"""Persist the album catalogue baseline for the explicitly selected artists."""

from __future__ import annotations

import time
from datetime import datetime, timedelta

from .errors import is_rate_limit
from .inputs import parse_artists_file
from .utils import utc_now_iso


def check_albums(catalog, db, input_file, batch_size, record, *, daily=False):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS monitor_polls (
            artist_key TEXT PRIMARY KEY, channel TEXT, next_due REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS monitor_new_albums (
            channel TEXT, release_id TEXT, artist TEXT, title TEXT, url TEXT, found_at TEXT,
            PRIMARY KEY (channel, release_id)
        );
    """)
    requests, direct = parse_artists_file(input_file) if input_file.is_file() else ([], [])
    if direct:
        record("album-watch", "review", detail="Direct release links are not monitored")
    selected = {r.provided_browse_id or r.provided_url or r.query.casefold(): r for r in requests}
    previous = {key: (channel, due) for key, channel, due in db.execute(
        "SELECT artist_key, channel, next_due FROM monitor_polls")}
    now = time.time()
    tomorrow = datetime.fromtimestamp(now).date() + timedelta(days=1)
    next_local_day = datetime.combine(tomorrow, datetime.min.time()).timestamp()
    due = sorted((key for key in selected if previous.get(key, (None, 0))[1] <= now),
                 key=lambda key: previous.get(key, (None, 0))[1])
    checked = 0
    consecutive_errors = 0
    for key in due[:batch_size]:
        if checked:
            time.sleep(1.1)
        request = selected[key]
        checked += 1
        channel = previous.get(key, (None, 0))[0]
        try:
            identity = catalog.resolve_artist(request, strict=True)
            if not identity.browse_id or identity.confidence < 0.95:
                raise ValueError("No unambiguous catalogue artist")
            channel = identity.browse_id
            albums = [r for r in catalog.get_releases(identity, complete=True, albums_only=True)
                      if r.release_type == "album"]
            if not albums:
                raise ValueError("Empty album catalogue")
            prior = {row[0] for row in db.execute(
                "SELECT release FROM watched WHERE artist=?", (channel,))}
            additions = [r for r in albums if r.browse_id not in prior]
            with db:
                if prior:
                    timestamp = utc_now_iso()
                    db.executemany("INSERT OR IGNORE INTO monitor_new_albums VALUES (?, ?, ?, ?, ?, ?)",
                                   [(channel, r.browse_id, identity.resolved_name, r.title, r.url, timestamp)
                                    for r in additions])
                db.executemany("INSERT OR IGNORE INTO watched VALUES (?, ?)",
                               [(channel, r.browse_id) for r in additions])
                db.execute("INSERT OR REPLACE INTO monitor_polls VALUES (?, ?, ?)",
                           (key, channel, next_local_day if daily else time.time() + 86400))
            if not prior:
                record("album-watch", "baseline", identity.resolved_name, detail=str(len(albums)))
            else:
                for release in additions:
                    record("album-watch", "new_album", identity.resolved_name, release.title, release.url)
            consecutive_errors = 0
        except Exception as exc:
            record("album-watch", "error", request.query, detail=str(exc))
            with db:
                db.execute("INSERT OR REPLACE INTO monitor_polls VALUES (?, ?, ?)",
                           (key, channel, time.time() + 6 * 3600))
            consecutive_errors += 1
            if is_rate_limit(exc) or consecutive_errors >= 3:
                break

    baselines = {artist for (artist,) in db.execute("SELECT DISTINCT artist FROM watched")}
    mapped = {key: channel for key, channel in db.execute("SELECT artist_key, channel FROM monitor_polls")}
    active = {mapped[key] for key in selected if key in mapped}
    recent = [{"artist": artist, "title": title, "url": url, "found_at": found}
              for channel, artist, title, url, found in db.execute(
                  "SELECT channel, artist, title, url, found_at FROM monitor_new_albums ORDER BY found_at DESC")
              if channel in active][:100]
    return {"selected": len(selected), "checked": checked, "batch_size": batch_size,
            "with_baseline": sum(mapped.get(key) in baselines for key in selected), "recent_new_albums": recent}
