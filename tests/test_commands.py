import json
import subprocess
from unittest.mock import Mock

import pytest

from ytmusic_artist_downloader import __version__, cli, commands, livealbumtagger, sync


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
