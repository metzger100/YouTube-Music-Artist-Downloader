import json
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

from ytmusic_artist_downloader import monitor, sync
from ytmusic_artist_downloader.library import Track, TrackIndex
from ytmusic_artist_downloader.models import ArtistIdentity, Release


def test_monitor_distinguishes_baseline_from_new_albums(tmp_path, monkeypatch):
    input_file = tmp_path / "artists.txt"
    input_file.write_text("One, UC0000000000000000000001\nTwo, UC0000000000000000000002\n")
    catalog = Mock()
    catalog.resolve_artist.side_effect = lambda r, **_: ArtistIdentity(r.query, r.query, r.provided_browse_id, 1)
    old = Release("One", "Existing", "album", "MPRE-old", "https://example.invalid/old", "ytmusicapi")
    new = replace(old, title="New", browse_id="MPRE-new", url="https://example.invalid/new")
    catalog.get_releases.side_effect = [[old], [old], [old, new], [old, new]]
    clock = Mock(return_value=100)
    monkeypatch.setattr(monitor.time, "time", clock)
    messages = Mock()
    with sync.locked_state(tmp_path / "state") as db:
        assert monitor.check_albums(catalog, db, input_file, 1, messages)["with_baseline"] == 1
        assert monitor.check_albums(catalog, db, input_file, 1, messages)["with_baseline"] == 2
        assert all(call.args[1] == "baseline" for call in messages.call_args_list)
        clock.return_value += 86400
        report = monitor.check_albums(catalog, db, input_file, 1, messages)
        assert [row["title"] for row in report["recent_new_albums"]] == ["New"]
        assert messages.call_args.args[1:4] == ("new_album", "One", "New")
        clock.return_value += 86400
        assert len(monitor.check_albums(catalog, db, input_file, 1, messages)["recent_new_albums"]) == 2
        assert all(c.kwargs == {"complete": True, "albums_only": True} for c in catalog.get_releases.call_args_list)


def test_daily_monitor_rechecks_at_same_local_time_and_retries_errors(tmp_path, monkeypatch):
    input_file = tmp_path / "artists.txt"
    input_file.write_text("One, UC0000000000000000000001\nTwo, UC0000000000000000000002\n")
    start = datetime(2026, 12, 14, 14, 30)
    clock = Mock(return_value=(start - timedelta(days=1, hours=1)).timestamp())
    monkeypatch.setattr(monitor.time, "time", clock)
    monkeypatch.setattr(monitor.time, "sleep", Mock())
    catalog = Mock()
    catalog.resolve_artist.side_effect = lambda r, **_: ArtistIdentity(r.query, r.query, r.provided_browse_id, 1)
    album = Release("One", "Existing", "album", "MPRE-old", "https://example.invalid/old", "ytmusicapi")
    catalog.get_releases.return_value = [album]
    state = tmp_path / "state"
    messages = Mock()

    with sync.locked_state(state) as db:
        assert monitor.check_albums(catalog, db, input_file, 2, messages)["with_baseline"] == 2

    def releases(identity, **kwargs):
        clock.return_value += 15 * 60
        return [] if identity.resolved_name == "Two" else [album]

    with sync.locked_state(state) as db:
        clock.return_value = start.timestamp()
        catalog.get_releases.side_effect = releases
        assert monitor.check_albums(catalog, db, input_file, 2, messages, daily=True)["checked"] == 2
        assert messages.call_args.args[1:3] == ("error", "Two")
        assert monitor.check_albums(catalog, db, input_file, 2, messages, daily=True)["checked"] == 0
        catalog.get_releases.side_effect = None
        clock.return_value = (start + timedelta(hours=7)).timestamp()
        assert monitor.check_albums(catalog, db, input_file, 2, messages, daily=True)["checked"] == 1
        clock.return_value = (start + timedelta(days=1)).timestamp()
        assert monitor.check_albums(catalog, db, input_file, 2, messages, daily=True)["checked"] == 2


def test_report_only_checks_sources_without_importing_or_notifying(tmp_path, monkeypatch):
    jellyfin = Mock(index=TrackIndex())
    present = Track("One", "Existing")
    jellyfin.index.add(present)
    jellyfin.explo_playlists.return_value = {"weekly-exploration": [{"name": "Weekly-Exploration", "tracks": 1}]}
    monkeypatch.setattr(sync, "Jellyfin", Mock(return_value=jellyfin))
    source = Mock()
    source.latest.return_value = {"weekly-exploration": "known-id"}
    source.tracks.return_value = [present, Track("Two", "Missing")]
    monkeypatch.setattr(sync, "ListenBrainz", Mock(return_value=source))
    importer = Mock()
    monkeypatch.setattr(sync, "Importer", Mock(return_value=importer))
    for key, value in {
        "DATA_ROOT": str(tmp_path), "MUSIC_DIR": str(tmp_path / "unused"),
        "JELLYFIN_URL": "http://127.0.0.1:8096", "JELLYFIN_API_KEY": "test-key",
        "JELLYFIN_USERNAME": "test", "LISTENBRAINZ_USER": "test", "PLAYLISTS": "weekly-exploration",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("JELLYFIN_API_KEY_FILE", raising=False)
    assert sync.once(SimpleNamespace(mode="serve", report_only=True, backfill=False)) == 0
    report = json.loads((tmp_path / "state/monitor/monitor-report.json").read_text())
    assert report["counts"] == {"present": 1, "not_found": 1}
    assert report["explo_playlists"] == jellyfin.explo_playlists.return_value
    importer.run.assert_not_called()
    jellyfin.notify.assert_not_called()
    source.latest.assert_called_once_with({"weekly-exploration"}, page_size=25)
