"""Regression coverage for playlist selection, new-only monitoring and safe publication."""

import json
import shutil
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock
from datetime import datetime, time, timedelta

import pytest
from mutagen.mp4 import MP4
from requests import HTTPError

from ytmusic_artist_downloader import library, sync
from ytmusic_artist_downloader.discovery import YTMusicDiscoveryProvider, DiscoveryError
from ytmusic_artist_downloader.errors import RateLimitError
from ytmusic_artist_downloader.imports import album_tracks, match_song, library_path, publish, resolve_song
from ytmusic_artist_downloader.library import Jellyfin, ListenBrainz, Track, TrackIndex
from ytmusic_artist_downloader.livealbumtagger import AlbumInfo, MusicBrainz, is_live_album, match_tracks
from ytmusic_artist_downloader.models import ArtistIdentity, ArtistRequest, DownloadResult
from ytmusic_artist_downloader.utils import append_jsonl, make_job_id

RECORDING = "00000000-0000-0000-0000-000000000001"
PLAYLIST = "00000000-0000-0000-0000-000000000002"
SONG = Track("Example", "My Song", "An Album", 120, RECORDING)
VIDEO = "abcdefghijk"
RESULT = dict(resultType="song", title=SONG.title, album={"name": SONG.album, "id": "MPRE1"}, videoId=VIDEO,
              duration_seconds=121, artists=[{"name": SONG.artist}])


ALBUM = {
    "title": SONG.album,
    "artists": [{"name": "Album artist"}],
    "tracks": [RESULT],
}


def test_listenbrainz_newest_per_type_paginated_and_monthly(monkeypatch):
    def row(when, pid):
        return {"playlist": {"date": when, "identifier": "https://listenbrainz.org/playlist/" + pid,
                "extension": {"https://musicbrainz.org/doc/jspf#playlist": {
                    "additional_metadata": {"algorithm_metadata": {"source_patch": "weekly-jams"}}}}}}

    request = Mock(side_effect=[
        dict(playlist_count=2, playlists=[row("2025-01-01", RECORDING)]),
        dict(playlist_count=2, playlists=[row("2025-02-01", PLAYLIST)]),
        {"playlist": {"track": [{"title": SONG.title, "creator": SONG.artist, "album": SONG.album,
                                 "duration": 120000, "identifier": [f"https://musicbrainz.org/recording/{RECORDING}"]}]}},
        {"payload": {"recordings": [{"artist_name": SONG.artist, "track_name": SONG.title}]}}
    ])
    monkeypatch.setattr(library, "request_json", request)
    client = ListenBrainz("example")
    assert client.latest({"weekly-jams", "daily-jams"}) == {"weekly-jams": PLAYLIST}
    assert request.call_args.kwargs["offset"] == 1
    assert client.tracks("weekly-jams", PLAYLIST) == [SONG]
    assert client.tracks("on-repeat")[0].key == SONG.key
    assert request.call_args.kwargs == {"count": 30, "range": "month"}


def test_selective_paginated_jellyfin(monkeypatch):
    session = Mock(headers={})
    monkeypatch.setattr(library.requests, "Session", lambda: session)
    pages = [
        [dict(CollectionType="music", Name="Musik", ItemId="music", Locations=["/data/audio/Musik"])],
        dict(TotalRecordCount=2, Items=[dict(Artists=["Example"], Name="Other")]),
        dict(TotalRecordCount=2, Items=[dict(Artists=["Example"], Name="My Song", RunTimeTicks=1200000000)]),
    ]
    session.request.side_effect = [
        Mock(is_redirect=False, json=Mock(return_value=page)) for page in pages
    ]
    server = Jellyfin("http://server", "key", "Musik", "/data/audio/Musik")
    server.load(["Example"])
    server.load(["Example"])
    assert SONG in server.index
    assert replace(SONG, seconds=250) not in server.index
    assert session.request.call_count == 3
    assert session.request.call_args.kwargs["params"]["Artists"] == "Example"
    assert session.request.call_args.kwargs["params"]["StartIndex"] == 1
    assert session.request.call_args.kwargs["allow_redirects"] is False
    assert "key" not in str(session.request.call_args)


def test_recording_id_precedence_and_no_title_only_match():
    index = TrackIndex()
    index.add(SONG)
    assert replace(SONG, title="Translated") in index
    assert replace(SONG, recording=PLAYLIST) not in index
    assert replace(SONG, recording="", artist="Different") not in index
    assert replace(SONG, recording="", title="My Song (Live)") not in index
    assert replace(SONG, recording="", title="My Song (2017 Remaster)") in index


@pytest.mark.parametrize("changes", [
    {"title": "My Song (Live)"}, {"album": {"name": "Live at Theatre"}},
    {"artists": [{"name": "Cover Band"}]}, {"duration_seconds": 200},
    {"videoId": "invalid"}, {"resultType": "video"}, {"title": "My Song (Remix)"},
])
def test_unrelated_results_rejected(changes):
    assert match_song(SONG, [dict(RESULT, **changes)]) is None


def test_distinct_case_sensitive_video_ids_and_ambiguity():
    one = match_song(SONG, [dict(RESULT, album={"name": "An Album (Deluxe Edition)", "id": "MPRE1"})])
    assert one.video == VIDEO
    assert match_song(SONG, [RESULT, dict(RESULT, videoId=VIDEO.upper())]) is None
    url = "https://music.youtube.com/watch?v="
    assert make_job_id("a", url + VIDEO) != make_job_id("a", url + VIDEO.upper())


def test_livealbumtagger_classifies_secondary_type_and_genres():
    api = MusicBrainz()
    group = {"primary-type": "Album", "secondary-types": ["Live", "Compilation"], "id": PLAYLIST}
    assert is_live_album(group)
    api.get = Mock(return_value={
        "genres": [{"name": "pop", "count": 1}, {"name": "rock", "count": 3}],
        "releases": [{"title": SONG.album, "release-group": group}],
    })
    assert not api.recording(SONG).allowed
    group["secondary-types"] = ["Compilation"]
    assert api.recording(SONG) == AlbumInfo("Album", ("rock", "pop"), PLAYLIST)
    assert api.recording(replace(SONG, album="Wrong Release")).kind == "unknown"
    assert match_tracks(["Sample (Live)", "Second"], ["Sample", "Second"])
    assert not match_tracks(["Sample", "Sample"], ["Sample", "Different"])


def test_large_recording_falls_back_to_separate_release_genres():
    api = MusicBrainz()
    group = {"id": PLAYLIST, "primary-type": "Album"}
    api.get = Mock(side_effect=[
        HTTPError(response=SimpleNamespace(status_code=503)),
        {"releases": [{"title": SONG.album, "release-group": group}]},
        dict(group, genres=[{"name": "rock", "count": 2}]),
    ])
    assert api.recording(SONG) == AlbumInfo("Album", ("rock",), PLAYLIST)
    assert api.get.call_args.args == ("release-group/" + PLAYLIST,)


def test_live_album_with_multiple_live_groups_is_excluded():
    api = MusicBrainz()
    api.get = Mock(return_value={"releases": [
        {"title": "In Concert", "artist-credit": [{"name": "Example"}],
         "release-group": {"id": gid, "secondary-types": ["Live"]}}
        for gid in (RECORDING, PLAYLIST)
    ]})
    assert api.album("Example", "In Concert", []).kind == "Live"
    assert api.get.call_count == 1


def test_schedule_skips_elapsed_slots():
    times = [time(8, 30), time(6, 30)]
    assert sync.next_run(times, datetime(2026, 1, 1, 7)) == datetime(2026, 1, 1, 8, 30)
    assert sync.next_run(times, datetime(2026, 1, 1, 9)) == datetime(2026, 1, 2, 6, 30)


def test_serve_health_tracks_startup_failure_success_and_expiration(tmp_path, monkeypatch):
    health_path = tmp_path / "health.json"
    monkeypatch.setenv("SYNC_HEALTH_FILE", str(health_path))
    monkeypatch.setattr(sync.os, "umask", Mock())
    monkeypatch.setattr(sync.signal, "signal", Mock())
    next_slot = datetime(2026, 1, 1, 10)
    monkeypatch.setattr(sync, "next_run", Mock(return_value=next_slot))
    clock = Mock(return_value=(next_slot - timedelta(hours=1)).timestamp())
    monkeypatch.setattr(sync.time, "time", clock)
    event = Mock()
    event.is_set.side_effect = [False, False, False, False, True]
    monkeypatch.setattr(sync, "Event", Mock(return_value=event))
    seen = []

    def observe_health(_delay):
        state = json.loads(health_path.read_text())
        seen.append((state, sync.healthcheck()))
        if state["status"] == "ok":
            clock.return_value = (next_slot + timedelta(hours=2)).timestamp()
            assert sync.healthcheck() == 1
            clock.return_value = (next_slot - timedelta(hours=1)).timestamp()

    event.wait.side_effect = observe_health
    results = iter([None, 0, 1, 0])
    startup_health = []

    def once(_args):
        result = next(results)
        if result is None:
            startup_health.append(sync.healthcheck())
            raise ValueError("configuration error during startup")
        return result

    monkeypatch.setattr(sync, "once", once)
    health_path.write_text(json.dumps({"status": "ok", "healthy_until": next_slot.timestamp()}))

    assert sync.main(["serve"]) == 0
    assert startup_health == [1]
    assert [(state["status"], code) for state, code in seen] == [
        ("failed", 1), ("ok", 0), ("failed", 1), ("ok", 0),
    ]
    assert seen[0][0]["last_success"] is None
    assert seen[2][0]["last_success"] == seen[1][0]["last_success"]
    assert sync.healthcheck() == 1  # after shutdown


def test_no_overwrite_even_on_conflict(tmp_path):
    source, dest = tmp_path / "source", tmp_path / "dest"
    source.write_bytes(b"new")
    dest.write_bytes(b"original")
    with pytest.raises(FileExistsError):
        publish(source, dest)
    assert dest.read_bytes() == b"original"


def test_incomplete_catalogue_never_accepted_as_baseline():
    provider = YTMusicDiscoveryProvider()
    provider._client = Mock()
    provider._client.get_artist.return_value = {"albums": {"browseId": "abc", "params": "p",
                                                             "results": [{"browseId": "MPRE1"}]}}
    provider._client.get_artist_albums.side_effect = TimeoutError()
    with pytest.raises(DiscoveryError):
        provider.get_releases(ArtistIdentity("a", "a", "channel", 1), complete=True)
    with pytest.raises(ValueError):
        album_tracks({"tracks": [{"videoId": VIDEO}], "trackCount": 2})


def fake_server():
    return SimpleNamespace(index=TrackIndex(), load=Mock(), notify=Mock())


def test_lock_prevents_overlapping_syncs(tmp_path):
    with sync.locked_state(tmp_path):
        with pytest.raises(RuntimeError, match="Another sync"):
            with sync.locked_state(tmp_path):
                pytest.fail("overlapping sync")


def test_watch_filters_album_tracks_and_notifies_only_after_commit(tmp_path):
    server = fake_server()
    server.index.add(SONG)
    with sync.locked_state(tmp_path / "state") as db:
        runner = sync.Sync(tmp_path, server, tmp_path, db, False)
        runner.catalog._client = Mock()
        runner.catalog.client.get_album.return_value = {
            "title": SONG.album,
            "artists": [{"name": SONG.artist}],
            "tracks": [
                RESULT,
                dict(RESULT, title="New", videoId="12345678901"),
                dict(RESULT, title="New (Live)", videoId="12345678902"),
            ],
        }
        runner.mb.album = Mock(return_value=AlbumInfo("EP"))
        runner.importer.run = Mock(return_value="New.m4a")
        assert runner.release(SimpleNamespace(artist_name="Alias from input", browse_id="MPRE2"))
        assert runner.mb.album.call_args.args[0] == SONG.artist
        assert runner.importer.run.call_args.args[0].album_artist == SONG.artist
        assert runner.importer.run.call_count == 1
        assert runner.importer.run.call_args.args[0].title == "New"
        server.notify.assert_not_called()
        runner.notify()
        server.notify.assert_called_once_with(["New.m4a"])


def test_plan_baseline_and_new_release_retry(tmp_path):
    server = fake_server()
    with sync.locked_state(tmp_path / "state") as db:
        runner = sync.Sync(tmp_path, server, tmp_path / "music", db, True)
        runner.catalog._client = Mock()
        artist = ArtistRequest("a", provided_browse_id="channel")
        albums = [{"title": "old", "browseId": "MPRE1"}]
        runner.catalog.client.get_artist.return_value = {"albums": {"results": albums}}
        runner.watch(artist, False)
        assert not db.execute("SELECT * FROM watched").fetchall()
        runner.plan = False
        runner.watch(artist, False)
        albums.append({"title": "new", "browseId": "MPRE2", "type": "EP"})
        runner.release = Mock(side_effect=[RuntimeError("test"), True])
        for _ in range(3):
            runner.watch(artist, False)
        assert runner.release.call_count == 2
        assert runner.release.call_args.args[0].release_type == "ep"
        assert db.execute("SELECT count(*) FROM watched").fetchone()[0] == 2


def test_watch_checks_library_despite_legacy_manual_completion(tmp_path):
    artist = ArtistIdentity("Example", "Example", "UC1", 1)
    release = SimpleNamespace(artist_name=artist.resolved_name, browse_id="MPRE1",
                              url="https://music.youtube.com/browse/MPRE1")
    state = tmp_path / "state"
    append_jsonl(state / "completed-releases.jsonl", {
        "job_id": make_job_id(release.artist_name, release.url), "release_url": release.url,
    })
    with sync.locked_state(state) as db:
        runner = sync.Sync(tmp_path, fake_server(), tmp_path / "jellyfin", db, False)
        runner.release = Mock(return_value=True)
        assert runner.watch_releases(artist, [release], True)
        runner.release.assert_called_once_with(release)
        assert db.execute("SELECT * FROM watched").fetchall() == [("UC1", "MPRE1")]


@pytest.mark.parametrize("failure", ["catalogue", "release"])
def test_incomplete_backfill_resumes_without_flag_after_restart(tmp_path, failure):
    inputs = tmp_path / "input"
    inputs.mkdir()
    (inputs / "artists.txt").write_text("Example Artist\n", encoding="utf-8")
    state = tmp_path / "state"
    state.mkdir()
    with closing(sqlite3.connect(state / "sync.sqlite3")) as db, db:
        db.execute("CREATE TABLE watched (artist TEXT, release TEXT, PRIMARY KEY (artist, release))")
        db.execute("INSERT INTO watched VALUES ('existing', 'MPRE_existing')")

    def runner(db, plan=False):
        service = sync.Sync(tmp_path, fake_server(), tmp_path, db, plan)
        service.catalog = Mock()
        service.catalog.resolve_artist.return_value = ArtistIdentity("Example Artist", "Example Artist", "UC1", 1)
        service.catalog.get_releases.return_value = [
            SimpleNamespace(artist_name="Example Artist", title="Example Album", browse_id="MPRE1",
                            url="https://music.youtube.com/browse/MPRE1"),
        ]
        service.release = Mock(return_value=True)
        return service

    with sync.locked_state(state) as db:
        plan = runner(db, plan=True)
        assert plan.run("", [], True, False) == 0
        assert not db.execute("SELECT request FROM backfills").fetchall()
        service = runner(db)
        to_fail = service.catalog.get_releases if failure == "catalogue" else service.release
        to_fail.side_effect = RuntimeError(f"{failure} failed")
        assert service.run("", [], True, False) == 1
        assert db.execute("SELECT * FROM watched").fetchall() == [("existing", "MPRE_existing")]
        assert db.execute("SELECT count(*) FROM backfills").fetchone() == (1,)

    with sync.locked_state(state) as db:
        service = runner(db)
        assert service.run("", [], False, True) == 0
        service.release.assert_called_once_with(service.catalog.get_releases.return_value[0])
        assert db.execute("SELECT release FROM watched WHERE artist='UC1'").fetchall() == [("MPRE1",)]
        assert not db.execute("SELECT request FROM backfills").fetchall()


def test_sync_plan_only_and_live_decision(tmp_path):
    server = fake_server()
    with sync.locked_state(tmp_path / "state") as db:
        runner = sync.Sync(tmp_path, server, tmp_path, db, True)
        runner.catalog._client = Mock()
        runner.catalog.client.search.return_value = [RESULT]
        runner.catalog.client.get_album.return_value = ALBUM
        runner.mb.recording = Mock(side_effect=[AlbumInfo("Live"), AlbumInfo("Album")])
        runner.importer.run = Mock()
        for _ in range(3):
            runner.recommendation("daily-jams", SONG)
        assert [r["status"] for r in runner.rows] == ["live", "planned", "present"]
        runner.importer.run.assert_not_called()
        server.notify.assert_not_called()
        assert not db.execute("SELECT * FROM imports").fetchall()


def test_recommendation_verifies_recording_before_using_name_match(tmp_path):
    server = fake_server()
    server.index.add(replace(SONG, recording=PLAYLIST))
    with sync.locked_state(tmp_path / "state") as db:
        runner = sync.Sync(tmp_path, server, tmp_path, db, False)
        runner.catalog._client = Mock()
        runner.catalog.client.search.return_value = [RESULT]
        runner.catalog.client.get_album.return_value = ALBUM
        runner.importer.run = Mock(return_value="file.m4a")

        runner.mb.recording = Mock(return_value=AlbumInfo("Album"))
        runner.recommendation("daily-jams", SONG)
        assert runner.rows[-1]["status"] == "review"
        runner.importer.run.assert_not_called()

        runner.mb.recording.return_value = AlbumInfo("Album", recording_id=RECORDING)
        runner.recommendation("daily-jams", SONG)
        assert runner.rows[-1]["status"] == "imported"
        assert runner.importer.run.call_args.args[0].recording == RECORDING


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required to generate a silent test file")
def test_sync_requires_matching_musicbrainz_recording_before_writing_id(tmp_path, monkeypatch):
    from ytmusic_artist_downloader.metadata import RECORDING_ID_TAG

    directory = tmp_path / "music"
    official_song = dict(RESULT, title="MY SONG (feat. Guest)", duration_seconds=1,
                         artists=[{"name": SONG.artist}, {"name": "Guest"}])
    album = dict(ALBUM, tracks=[official_song])
    recording = {
        "id": RECORDING, "title": SONG.title, "length": 1000,
        "artist-credit": [{"name": "Different credit spelling", "artist": {"name": SONG.artist}}],
        "genres": [{"name": "rock", "count": 1}],
        "releases": [{"title": SONG.album, "release-group": {"id": PLAYLIST, "primary-type": "Album"}}],
    }

    def download(job, workspace):
        path = workspace / "downloads" / "track.m4a"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc",
                        "-t", "1", str(path)], check=True)
        return DownloadResult(job.job_id, True, 0, workspace / "out", workspace / "err", path.parent)

    with sync.locked_state(tmp_path / "state") as db:
        runner = sync.Sync(tmp_path, fake_server(), directory, db, False)
        runner.catalog._client = Mock()
        runner.catalog.client.search.return_value = [official_song]
        runner.catalog.client.get_album.return_value = album
        runner.mb.get = Mock()
        monkeypatch.setattr(runner.importer.downloader, "download", download)
        requested = replace(SONG, seconds=0)

        for mismatch in ({"title": "Another track"}, {"artist-credit": [{"name": "Cover artist"}]},
                         {"length": 9000}):
            runner.mb.get.return_value = dict(recording, **mismatch)
            runner.recommendation("on-repeat", requested)
            assert runner.rows[-1]["status"] == "review"
        assert not db.execute("SELECT * FROM imports").fetchall()
        assert not list(directory.rglob("*.m4a"))

        runner.mb.get.return_value = recording
        runner.recommendation("on-repeat", requested)
        song = album_tracks(album)[0]
        audio = MP4(directory / library_path(song))
        assert audio[RECORDING_ID_TAG] == [RECORDING.encode()]
        assert audio["©nam"] == [official_song["title"]]
        assert audio["©ART"] == [SONG.artist, "Guest"]


def test_rate_limit_stops_new_work_and_preserves_pending_backfill(tmp_path, monkeypatch):
    inputs = tmp_path / "input"
    inputs.mkdir()
    (inputs / "artists.txt").write_text("Example Artist\n", encoding="utf-8")
    client = Mock()
    client.latest.return_value = {"daily-jams": "daily", "weekly-jams": "weekly"}
    client.tracks.return_value = [SONG, replace(SONG, title="Another")]
    monkeypatch.setattr(sync, "ListenBrainz", Mock(return_value=client))
    batch = Mock()
    monkeypatch.setattr(sync, "AlbumArtistWatch", batch)
    jellyfin = fake_server()

    with sync.locked_state(tmp_path / "state") as db:
        with db:
            db.execute("INSERT INTO imports(path, track) VALUES ('pending.m4a', '{}')")
        runner = sync.Sync(tmp_path, jellyfin, tmp_path, db, False)
        runner.recommendation = Mock(side_effect=RateLimitError("fixture rate limit"))
        runner.watch = Mock()
        assert runner.run("example", ["daily-jams", "weekly-jams"], True, False, album_artist_batch=2) == 1
        client.tracks.assert_called_once_with("daily-jams", "daily")
        runner.recommendation.assert_called_once_with("daily-jams", SONG)
        runner.watch.assert_not_called()
        batch.assert_not_called()
        jellyfin.notify.assert_called_once_with(["pending.m4a"])
        assert db.execute("SELECT count(*) FROM backfills").fetchone() == (1,)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required to generate a silent test file")
def test_silent_import_tags_resume_and_retry_notification(tmp_path, monkeypatch):
    def download(job, workspace):
        path = workspace / "downloads" / "track.m4a"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc",
                        "-t", "1", str(path)], check=True)
        return DownloadResult(job.job_id, True, 0, workspace / "out", workspace / "err", path.parent)

    song = replace(SONG, video=VIDEO, seconds=1, artist="A/B", album_artist="A/B", position=2)
    info = AlbumInfo("EP", ("rock", "pop"), PLAYLIST)
    directory = tmp_path / "music"
    server = fake_server()
    server.notify.side_effect = TimeoutError()
    with sync.locked_state(tmp_path / "state") as db:
        runner = sync.Sync(tmp_path, server, directory, db, False)
        monkeypatch.setattr(runner.importer.downloader, "download", download)
        runner.accept("artists", song, info)
        audio = MP4(directory / library_path(song))
        assert audio["©gen"] == ["rock", "pop"]
        assert audio["aART"] == ["A/B"] and audio["trkn"] == [(2, 0)]
        assert audio["----:com.apple.iTunes:MusicBrainz Track Id"] == [RECORDING.encode()]
        with pytest.raises(TimeoutError):
            runner.notify()
    server = fake_server()
    with sync.locked_state(tmp_path / "state") as db:
        runner = sync.Sync(tmp_path, server, directory, db, False)
        assert song in runner.index
        runner.accept("artists", song, info)
        runner.notify()
        runner.notify()
        server.notify.assert_called_once_with(["A⧸B/An Album/02 - My Song.m4a"])
        assert len(list(directory.rglob("*.m4a"))) == 1


def test_recommendation_uses_exact_yt_album_credits_instead_of_search_hints(tmp_path):
    request = replace(SONG, artist="EXAMPLE", album="Different playlist edition")
    row = dict(RESULT, title="MY SONG (feat. Guest)", trackNumber=7,
               artists=[{"name": "Example"}, {"name": "Guest"}])
    album = dict(ALBUM, title="Official Release", tracks=[row],
                 artists=[{"name": "Collective"}, {"name": "Second owner"}])
    with sync.locked_state(tmp_path / "state") as db:
        runner = sync.Sync(tmp_path, fake_server(), tmp_path, db, False)
        runner.catalog._client = Mock()
        runner.catalog.client.search.return_value = [RESULT]
        runner.catalog.client.get_album.return_value = album
        runner.mb.recording = Mock(return_value=AlbumInfo("Album", ("rock",), PLAYLIST))
        runner.importer.run = Mock(return_value="file.m4a")
        runner.recommendation("daily-jams", request)
        runner.catalog.client.get_album.assert_called_once_with("MPRE1")
        song = runner.importer.run.call_args.args[0]
        assert song == album_tracks(album)[0]
        assert song.title == "MY SONG (feat. Guest)"
        assert song.album == "Official Release"
        assert song.artists == ("Example", "Guest")
        assert song.album_artists == ("Collective", "Second owner")
        assert song.position == 7 and not song.recording
        assert library_path(song).parts[:2] == ("Collective", "Official Release")


def test_album_resolution_does_not_invent_missing_credits_or_guess_duplicate_tracks():
    match = match_song(SONG, [RESULT])
    other_video = dict(RESULT, videoId="12345678901")
    assert resolve_song(match, dict(ALBUM, tracks=[other_video])).video == "12345678901"
    assert resolve_song(match, dict(ALBUM, tracks=[other_video, other_video])) is None
    with pytest.raises(ValueError, match="Incomplete"):
        resolve_song(match, dict(ALBUM, artists=[]))
    with pytest.raises(ValueError, match="Incomplete"):
        resolve_song(match, dict(ALBUM, tracks=[dict(RESULT, artists=[])]))


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required to generate a silent test file")
def test_musicbrainz_cannot_change_four_catalog_tags_on_disk(tmp_path, monkeypatch):
    from ytmusic_artist_downloader.imports import tag
    from ytmusic_artist_downloader.livealbumtagger import scan

    path = tmp_path / "song.m4a"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc",
                    "-t", "1", str(path)], check=True)
    song = Track("One", "My TITLE", "The Album", 1, video=VIDEO, album_artist="Band",
                 additional_artists=("Two",), additional_album_artists=("Group",))
    tag(path, song, AlbumInfo("Album", ("rock",)))
    monkeypatch.setattr(MusicBrainz, "album", Mock(return_value=AlbumInfo("Live")))
    assert scan(tmp_path, apply=True) == 0
    audio = MP4(path)
    assert audio["©nam"] == ["My TITLE"]
    assert audio["©ART"] == ["One", "Two"]
    assert audio["aART"] == ["Band", "Group"]
    assert audio["©alb"] == ["The Album"]
    assert audio["©gen"] == ["rock"]
    assert audio["----:com.apple.iTunes:MusicBrainz Album Type"] == [b"live"]
