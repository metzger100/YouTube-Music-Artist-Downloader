import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ytmusic_artist_downloader import album_watch, sync
from ytmusic_artist_downloader.discovery import DiscoveryError, DiscoveryNoMatchError, YTMusicDiscoveryProvider
from ytmusic_artist_downloader.errors import RATE_LIMITED
from ytmusic_artist_downloader.library import Jellyfin, TrackIndex
from ytmusic_artist_downloader.livealbumtagger import AlbumInfo
from ytmusic_artist_downloader.models import ArtistIdentity, ArtistRequest, DownloadResult, Release


def release(artist, title, browse_id):
    return Release(artist, title, "album", browse_id, f"https://music.youtube.com/browse/{browse_id}", "ytmusicapi")


def server(albums):
    return SimpleNamespace(index=TrackIndex(), album_artists=Mock(return_value=albums), notify=Mock())


def test_album_credits_use_the_music_library_and_page_without_track_artists(monkeypatch):
    jellyfin = Jellyfin.__new__(Jellyfin)
    jellyfin.folder = "music-library"
    pages = [
        {"TotalRecordCount": 2, "Items": [{"Name": "First (Deluxe Edition)",
                                           "AlbumArtists": [{"Name": "Band"}, {"Name": "Guest"}],
                                           "Artists": ["Track-only artist"]}]},
        {"TotalRecordCount": 2, "Items": [{"Name": "Second", "AlbumArtist": "Band"}]},
    ]
    request = Mock(side_effect=[Mock(json=Mock(return_value=page)) for page in pages])
    monkeypatch.setattr(jellyfin, "_request", request)
    assert jellyfin.album_artists() == {"Band": {"first", "second"}, "Guest": {"first"}}
    assert [call.kwargs["params"]["StartIndex"] for call in request.call_args_list] == [0, 1]
    assert all(call.kwargs["params"]["IncludeItemTypes"] == "MusicAlbum" for call in request.call_args_list)
    assert all(call.kwargs["params"]["ParentId"] == "music-library" for call in request.call_args_list)


def test_strict_catalogue_match_rejects_namesakes_and_fuzzy_matches():
    catalog = YTMusicDiscoveryProvider()
    catalog._client = Mock()
    request = ArtistRequest("Example")
    catalog.client.search.return_value = [
        {"artist": "Example", "browseId": "UC1"},
        {"artist": "Example", "browseId": "UC2"},
    ]
    with pytest.raises(DiscoveryNoMatchError, match="Several"):
        catalog.resolve_artist(request, strict=True)
    catalog.client.search.return_value = [{"artist": "Examples", "browseId": "UC1"}]
    with pytest.raises(DiscoveryNoMatchError):
        catalog.resolve_artist(request, strict=True)


def test_plan_lists_jellyfin_candidates_and_leaves_existing_watch_state_alone(tmp_path):
    jellyfin = server({"Band": {"record"}, "Various Artists": {"compilation"}, "Ignore Me": {"title"}})
    inputs = tmp_path / "input"
    inputs.mkdir()
    (inputs / "ignored-artists.txt").write_text("Ignore Me\n", encoding="utf-8")
    with sync.locked_state(tmp_path / "state") as db:
        runner = sync.Sync(tmp_path, jellyfin, tmp_path, db, True)
        runner.catalog = Mock()
        assert runner.run("", [], True, False, album_artist_batch=2) == 0
        assert not db.execute("SELECT * FROM watched").fetchall()
        assert not db.execute("SELECT name FROM sqlite_master WHERE name='album_watch'").fetchall()
        runner.catalog.resolve_artist.assert_not_called()
        jellyfin.notify.assert_not_called()
    report = json.loads((tmp_path / "state" / "sync-plan.json").read_text())
    assert report["album_artist_watch"] == {"eligible": 1, "batch_size": 2}
    assert [(row["artist"], row["status"]) for row in report["results"]] == [("Band", "candidate")]


def test_batches_baseline_then_use_saved_channel_after_restart(tmp_path):
    jellyfin = server({"Band": {"first"}, "Unavailable": {"another"}})
    old = release("Band", "First", "MPRE1")
    new = release("Band", "Second", "MPRE2")

    with sync.locked_state(tmp_path / "state") as db:
        runner = sync.Sync(tmp_path, jellyfin, tmp_path, db, False)
        runner.catalog = Mock()
        runner.catalog.resolve_artist.return_value = ArtistIdentity("Band", "Band", "UC1", 1.0)
        runner.catalog.get_releases.return_value = [old]
        runner.release = Mock()
        assert runner.run("", [], True, False, album_artist_batch=1) == 0
        runner.catalog.resolve_artist.assert_called_once_with(ArtistRequest("Band"), strict=True)
        runner.release.assert_not_called()
        assert db.execute("SELECT * FROM watched").fetchall() == [("UC1", "MPRE1")]

    with sync.locked_state(tmp_path / "state") as db:
        runner = sync.Sync(tmp_path, jellyfin, tmp_path, db, False)
        runner.catalog = Mock()
        runner.catalog.resolve_artist.side_effect = DiscoveryNoMatchError("No matching artist")
        runner.release = Mock(return_value=True)
        assert runner.run("", [], False, True, album_artist_batch=1) == 0
        runner.catalog.resolve_artist.assert_called_once_with(ArtistRequest("Unavailable"), strict=True)
        runner.release.assert_not_called()
        assert db.execute("SELECT status FROM album_watch WHERE name='Unavailable'").fetchone() == ("review",)

    with sync.locked_state(tmp_path / "state") as db:
        db.execute("UPDATE album_watch SET due=0 WHERE name='Band'")
        db.commit()
        runner = sync.Sync(tmp_path, jellyfin, tmp_path, db, False)
        runner.catalog = Mock()
        runner.catalog.get_releases.return_value = [old, new]
        runner.release = Mock(return_value=True)
        assert runner.run("", [], False, True, album_artist_batch=1) == 0
        runner.catalog.resolve_artist.assert_not_called()
        runner.release.assert_called_once_with(new)
        assert db.execute("SELECT release FROM watched WHERE artist='UC1' ORDER BY release").fetchall() == [
            ("MPRE1",), ("MPRE2",),
        ]
    assert jellyfin.album_artists.call_count == 1
    report = json.loads((tmp_path / "state" / "sync-report.json").read_text())
    assert report["album_artist_watch"]["unresolved"] == [
        {"artist": "Unavailable", "detail": "No matching artist"},
    ]


def test_no_album_evidence_and_rate_limit_keep_queue_resumable(tmp_path, monkeypatch):
    jellyfin = server({"A": {"known"}, "B": {"second"}, "C": {"third"}})
    monkeypatch.setattr(album_watch.time, "sleep", Mock())
    with sync.locked_state(tmp_path / "state") as db:
        runner = sync.Sync(tmp_path, jellyfin, tmp_path, db, False)
        runner.catalog = Mock()
        wrapped = DiscoveryError("Incomplete albums")
        wrapped.__cause__ = RuntimeError("Server returned HTTP 429")
        runner.catalog.resolve_artist.side_effect = [
            ArtistIdentity("A", "A", "UC1", 1.0), wrapped, AssertionError("ran past limit"),
        ]
        runner.catalog.get_releases.return_value = [release("A", "Unrelated", "MPRE1")]
        runner.release = Mock()
        assert runner.run("", [], False, False, album_artist_batch=3) == 1
        assert runner.catalog.resolve_artist.call_count == 2
        runner.release.assert_not_called()
        assert db.execute("SELECT status FROM album_watch ORDER BY artist_key").fetchall() == [
            ("review",), ("retry",), ("pending",),
        ]
        assert not db.execute("SELECT * FROM watched").fetchall()


def test_download_rate_limit_stops_current_artist_and_rest_of_batch(tmp_path, monkeypatch):
    jellyfin = server({"A": {"known"}, "B": {"other"}})
    jellyfin.load = Mock()
    monkeypatch.setattr(album_watch.time, "sleep", Mock())
    with sync.locked_state(tmp_path / "state") as db:
        db.execute("INSERT INTO watched VALUES ('UC1', 'MPRE1')")
        db.commit()
        runner = sync.Sync(tmp_path, jellyfin, tmp_path, db, False)
        runner.catalog = Mock()
        runner.catalog.resolve_artist.return_value = ArtistIdentity("A", "A", "UC1", 1.0)
        runner.catalog.get_releases.return_value = [
            release("A", "Known", "MPRE1"), release("A", "New", "MPRE2"), release("A", "Later", "MPRE3"),
        ]
        runner.catalog.client.get_album.return_value = {
            "title": "New", "artists": [{"name": "A"}],
            "tracks": [{"title": "Example track", "videoId": "abcdefghijk", "artists": [{"name": "A"}]}],
        }
        runner.mb.album = Mock(return_value=AlbumInfo("Album"))
        result = DownloadResult("job", False, 1, tmp_path / "out", tmp_path / "err",
                                error_category=RATE_LIMITED)
        runner.importer.downloader.download = Mock(return_value=result)

        assert runner.run("", [], False, False, album_artist_batch=2) == 1
        runner.catalog.resolve_artist.assert_called_once_with(ArtistRequest("A"), strict=True)
        runner.catalog.client.get_album.assert_called_once_with("MPRE2")
        runner.importer.downloader.download.assert_called_once()
        assert db.execute("SELECT status, channel FROM album_watch ORDER BY artist_key").fetchall() == [
            ("retry", "UC1"), ("pending", None),
        ]
        assert db.execute("SELECT release FROM watched").fetchall() == [("MPRE1",)]
