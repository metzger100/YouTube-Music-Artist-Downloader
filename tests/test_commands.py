import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from ytmusic_artist_downloader import __version__, cli, commands, livealbumtagger, sync
from ytmusic_artist_downloader.errors import DiscoveryError
from ytmusic_artist_downloader.models import ArtistIdentity, Release
from ytmusic_artist_downloader.storage import directory_lock


def test_root_help_and_version(capsys):
    assert commands.main([]) == 0
    help_text = capsys.readouterr().out
    for area in ("library", "albums", "download"):
        assert area in help_text

    with pytest.raises(SystemExit) as exc:
        commands.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"ytmad {__version__}"


@pytest.mark.parametrize("mode", ["plan", "sync", "serve"])
@pytest.mark.parametrize("prefix", [["library"], []])
def test_sync_commands_forward_the_mode_and_backfill(mode, prefix, monkeypatch):
    run = Mock(return_value=1)
    monkeypatch.setattr(sync, "run_command", run)

    assert commands.main([*prefix, mode, "--backfill"]) == 1
    args, parser = run.call_args.args
    assert (args.mode, args.backfill) == (mode, True)
    assert parser.prog == f"ytmad library {mode}"


def test_legacy_sync_defaults_to_plan(monkeypatch):
    run = Mock(return_value=0)
    monkeypatch.setattr(sync, "run_command", run)

    assert sync.main([]) == 0
    args = run.call_args.args[0]
    assert (args.mode, args.backfill) == ("plan", False)


@pytest.mark.parametrize("action,apply", [("scan", False), ("tag", True)])
def test_album_actions_pass_the_directory_and_write_mode(action, apply, tmp_path, monkeypatch):
    scan = Mock(return_value=0)
    monkeypatch.setattr(livealbumtagger, "scan", scan)

    assert commands.main(["albums", action, str(tmp_path)]) == 0
    scan.assert_called_once_with(tmp_path, apply, frozenset({"genre", "live"}))


def test_legacy_livealbumtagger_preserves_its_flags(tmp_path, monkeypatch):
    scan = Mock(return_value=0)
    monkeypatch.setattr(livealbumtagger, "scan", scan)
    assert livealbumtagger.main(["-p", str(tmp_path), "--apply"]) == 0
    scan.assert_called_once_with(tmp_path, True, frozenset({"genre", "live"}))


@pytest.mark.parametrize(("area", "actions"), [
    ("library", ("plan", "sync", "serve")),
    ("albums", ("scan", "tag")),
    ("download", ("artists", "releases")),
])
def test_area_help_lists_its_actions(area, actions, capsys):
    assert commands.main([area]) == 0
    output = capsys.readouterr().out
    assert f"usage: ytmad {area}" in output
    assert all(action in output for action in actions)


def test_download_artists_preserves_the_optional_release_input(monkeypatch):
    run = Mock(return_value=0)
    monkeypatch.setattr(cli, "run_command", run)

    assert commands.main(["download", "artists", "artists with spaces.txt",
                          "--direct-releases", "releases.txt", "--dry-run"]) == 0
    args = run.call_args.args[0]
    assert (args.artists, args.direct_releases, args.dry_run) == (
        "artists with spaces.txt", "releases.txt", True,
    )


def test_download_dry_run_uses_the_manual_planner(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    releases = tmp_path / "releases.txt"
    releases.write_text("Test artist, https://music.youtube.com/browse/MPREb_test\n", encoding="utf-8")
    download = Mock(side_effect=AssertionError("dry run launched a subprocess"))
    monkeypatch.setattr(subprocess, "run", download)

    assert commands.main(["download", "releases", str(releases), "--dry-run"]) == 0
    assert (tmp_path / "state" / "summary.json").is_file()
    download.assert_not_called()


@pytest.mark.parametrize("dry_run", [True, False])
def test_incomplete_artist_discovery_retries_after_failed_refresh(tmp_path, monkeypatch, dry_run):
    monkeypatch.chdir(tmp_path)
    artists = tmp_path / "artists.txt"
    artists.write_text("First\nSecond\n", encoding="utf-8")
    monkeypatch.setattr(cli, "validate_config", Mock(return_value=[]))
    provider = Mock()
    monkeypatch.setattr(cli, "YTMusicDiscoveryProvider", Mock(return_value=provider))
    provider.resolve_artist.side_effect = lambda request: ArtistIdentity(
        request.query, request.query, request.query, 1.0,
    )
    failing = False

    def get_releases(artist, *, complete):
        assert complete
        if failing and artist.resolved_name == "Second":
            raise DiscoveryError("fixture timeout")
        name = artist.resolved_name
        return [Release(name, name, "album", f"MPREb_{name}", f"https://music.youtube.com/browse/MPREb_{name}",
                        "ytmusicapi")]

    provider.get_releases.side_effect = get_releases

    def stage(command, **_kwargs):
        album = Path(command[command.index("-o") + 1]).parent.parent / "Album"
        album.mkdir(parents=True)
        (album / "track.m4a").write_bytes(b"fixture")
        return subprocess.CompletedProcess(command, 0, "", "")

    downloader = Mock(side_effect=stage)
    monkeypatch.setattr(subprocess, "run", downloader)
    base = ["download", "artists", str(artists), "--no-metadata-patch"]
    args = base + ["--dry-run"] if dry_run else base
    assert commands.main(base + ["--dry-run"]) == 0
    failing = True
    assert commands.main(args + ["--refresh-discovery"]) == 1
    summary = json.loads((tmp_path / "state" / "summary.json").read_text())
    assert summary["discovery_failures"] == 1 and summary["jobs_created"] == 1
    assert downloader.call_count == (0 if dry_run else 1)

    failing = False
    assert commands.main(args) == 0
    assert provider.resolve_artist.call_count == 6
    assert commands.main(args) == 0
    assert provider.resolve_artist.call_count == 6
    assert downloader.call_count == (0 if dry_run else 2)


def test_manual_cli_rejects_work_directory_used_by_another_process(tmp_path):
    releases = tmp_path / "releases.txt"
    releases.write_text("Test artist, MPREb_one\n", encoding="utf-8")
    work = tmp_path / "work"
    project = Path(__file__).resolve().parents[1]
    command = [sys.executable, "-B", "-c",
               "import sys; sys.path.insert(0, sys.argv.pop(1)); "
               "from ytmusic_artist_downloader.commands import main; raise SystemExit(main(sys.argv[1:]))",
               str(project), "download", "releases", str(releases), "--dry-run"]
    with directory_lock(work / ".ytmad-run.lock"):
        blocked = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, timeout=10)
    assert blocked.returncode == 1
    assert "Another download is using" in blocked.stderr
    assert not (tmp_path / "state" / "summary.json").exists()
    subprocess.run(command, cwd=tmp_path, check=True, timeout=10)


@pytest.mark.parametrize("fail_fast, expected_failures", [(False, 2), (True, 1)])
def test_download_failures_exit_nonzero_and_fail_fast_controls_scheduling(
        tmp_path, monkeypatch, fail_fast, expected_failures):
    monkeypatch.chdir(tmp_path)
    releases = tmp_path / "releases.txt"
    releases.write_text("Test artist, MPREb_one\nTest artist, MPREb_two\n", encoding="utf-8")
    monkeypatch.setattr(cli, "validate_config", Mock(return_value=[]))
    download = Mock(return_value=subprocess.CompletedProcess([], 1, "", "ERROR: failed in test"))
    monkeypatch.setattr(subprocess, "run", download)
    flags = ["--fail-fast"] if fail_fast else []

    assert commands.main(["download", "releases", str(releases), *flags]) == 1
    summary = json.loads((tmp_path / "state" / "summary.json").read_text())
    assert summary["jobs_failed"] == download.call_count == expected_failures


def test_unexpected_download_exception_is_a_failed_job(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    releases = tmp_path / "releases.txt"
    releases.write_text("Test artist, MPREb_test\n", encoding="utf-8")
    monkeypatch.setattr(cli, "validate_config", Mock(return_value=[]))
    monkeypatch.setattr(cli.Downloader, "download", Mock(side_effect=OSError("test I/O failure")))

    assert commands.main(["download", "releases", str(releases)]) == 1
    jobs = json.loads((tmp_path / "state" / "jobs.json").read_text())
    assert jobs[0]["status"] == "failed"


def test_release_jobs_publish_shared_tracks_to_both_albums(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    releases = tmp_path / "releases.txt"
    releases.write_text("Test artist, MPREb_one\nTest artist, MPREb_two\n", encoding="utf-8")
    monkeypatch.setattr(cli, "validate_config", Mock(return_value=[]))
    archived = set()

    def download(command, **_kwargs):
        release = command[-1].rsplit("/", 1)[-1]
        album = Path(command[command.index("-o") + 1]).parent.parent / release
        album.mkdir(parents=True, exist_ok=True)
        for track in ("shared", release):
            if "--download-archive" not in command or track not in archived:
                (album / f"{track}.m4a").write_bytes(track.encode())
                archived.add(track)
        return subprocess.CompletedProcess(command, 0, "", "")

    runner = Mock(side_effect=download)
    monkeypatch.setattr(subprocess, "run", runner)
    args = ["download", "releases", str(releases), "--no-metadata-patch"]
    assert commands.main(args) == 0
    for release in ("MPREb_one", "MPREb_two"):
        assert sorted(path.stem for path in (tmp_path / "music" / "Test artist" / release).glob("*.m4a")) == [
            release, "shared",
        ]
    assert commands.main(args) == 0
    assert runner.call_count == 2
    assert commands.main(args + ["--output-dir", "another-library"]) == 0
    assert runner.call_count == 4
    assert len(list((tmp_path / "another-library").rglob("*.m4a"))) == 4


def test_manual_release_retries_failed_completion_write_without_republishing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    releases = tmp_path / "releases.txt"
    releases.write_text("Test artist, MPREb_one\n", encoding="utf-8")
    existing = tmp_path / "music" / "Test artist" / "Album" / "track.m4a"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"original")
    monkeypatch.setattr(cli, "validate_config", Mock(return_value=[]))

    def download(command, **_kwargs):
        album = Path(command[command.index("-o") + 1]).parent.parent / "Album"
        album.mkdir(parents=True)
        (album / "track.m4a").write_bytes(b"download")
        return subprocess.CompletedProcess(command, 0, "", "")

    runner = Mock(side_effect=download)
    monkeypatch.setattr(subprocess, "run", runner)
    args = ["download", "releases", str(releases), "--no-metadata-patch"]
    with monkeypatch.context() as patch:
        patch.setattr(cli.JobState, "mark_release_complete", Mock(side_effect=OSError("test I/O failure")))
        assert commands.main(args) == 1
    assert commands.main(args) == 0
    runner.assert_called_once()
    assert [path.read_bytes() for path in sorted(existing.parent.glob("*.m4a"))] == [b"download", b"original"]
    assert cli.JobState(tmp_path / "state").completed_job_ids(tmp_path / "music")
