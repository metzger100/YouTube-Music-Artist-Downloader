import shutil
import subprocess
from io import BytesIO
from unittest.mock import Mock

import pytest
from mutagen.mp4 import MP4, MP4Cover
from PIL import Image

from ytmusic_artist_downloader import cli, commands, covers, sync
from ytmusic_artist_downloader.imports import Importer, library_path
from ytmusic_artist_downloader.library import Track
from ytmusic_artist_downloader.livealbumtagger import AlbumInfo
from ytmusic_artist_downloader.models import DownloadJob, DownloadResult
from ytmusic_artist_downloader.storage import StorageManager


def image_cover(size):
    with Image.new("RGB", size, "red") as image, BytesIO() as data:
        image.save(data, "PNG")
        return MP4Cover(data.getvalue(), imageformat=MP4Cover.FORMAT_PNG)


def size(cover):
    with Image.open(BytesIO(cover)) as image:
        return image.size


@pytest.fixture
def silent_m4a(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg is required for the silent M4A fixture")
    path = tmp_path / "music folder" / "track.m4a"
    path.parent.mkdir()
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc", "-t", "1", str(path)],
        check=True,
    )
    audio = MP4(path)
    audio["covr"] = [image_cover((320, 180)), image_cover((300, 300))]
    audio["©nam"] = ["Test title"]
    audio.save()
    return path


def test_cover_command_dry_run_and_atomic_jpeg_conversion(silent_m4a):
    def audio_packets():
        return subprocess.check_output(
            ["ffmpeg", "-v", "error", "-i", str(silent_m4a), "-map", "0:a", "-c", "copy", "-f", "md5", "-"]
        )

    before = silent_m4a.read_bytes()
    before_audio = audio_packets()
    square_cover = MP4(silent_m4a)["covr"][1]
    command = ["albums", "fix-covers", str(silent_m4a.parent), "--jobs", "1", "--max-px", "100"]
    assert commands.main([*command, "--dry-run"]) == 0
    assert silent_m4a.read_bytes() == before
    assert commands.main(command) == 0

    updated = MP4(silent_m4a)
    front, back = updated["covr"]
    assert size(front) == (100, 100)
    assert front.imageformat == MP4Cover.FORMAT_JPEG
    assert back == square_cover
    assert updated["©nam"] == ["Test title"]
    assert audio_packets() == before_audio
    assert covers.fix_file(silent_m4a) == "already_square"


def test_failed_tag_write_preserves_original(silent_m4a, monkeypatch):
    before = silent_m4a.read_bytes()
    monkeypatch.setattr(MP4, "save", Mock(side_effect=OSError("test write error")))
    with pytest.raises(OSError, match="test write error"):
        covers.fix_file(silent_m4a)
    assert silent_m4a.read_bytes() == before
    assert list(silent_m4a.parent.iterdir()) == [silent_m4a]


@pytest.mark.parametrize("fix_covers, expected_size", [(False, (320, 180)), (True, (180, 180))])
def test_import_cover_correction_is_opt_in(silent_m4a, tmp_path, monkeypatch, fix_covers, expected_size):
    def download(job, workspace):
        destination = workspace / "downloads"
        shutil.copyfile(silent_m4a, destination / "track.m4a")
        return DownloadResult(job.job_id, True, 0, workspace / "out", workspace / "err", destination)

    library = tmp_path / "library"
    track = Track("Artist", "Title", "Album", 1, video="abcdefghijk", album_artist="Artist")
    importer = Importer(tmp_path, library, fix_covers=fix_covers)
    monkeypatch.setattr(importer.downloader, "download", download)
    importer.run(track, AlbumInfo("Album"))
    assert size(MP4(library / library_path(track))["covr"][0]) == expected_size


def test_manual_download_corrects_staged_cover(silent_m4a, tmp_path):
    args = cli.build_parser().parse_args(["--fix-covers", "--output-dir", str(tmp_path / "output"),
                                         "--work-dir", str(tmp_path / "work")])
    config = cli.build_config(args)
    storage = StorageManager(config.work_dir, config.output_dir)
    job = DownloadJob("job", "Artist", "Album", "album", "unused", config.output_dir)

    def download(job, workspace):
        destination = workspace / "downloads"
        shutil.copyfile(silent_m4a, destination / "track.m4a")
        return DownloadResult(job.job_id, True, 0, workspace / "out", workspace / "err", destination)

    finished, _ = cli._process_job(job, config, Mock(download=download), storage, Mock(), Mock(), Mock())
    assert finished.status == "done"
    assert size(MP4(config.output_dir / "track.m4a")["covr"][0]) == (180, 180)


def test_library_cover_flag_reaches_worker(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("MUSIC_DIR", str(tmp_path))
    monkeypatch.setenv("PLAYLISTS", "")
    monkeypatch.setenv("JELLYFIN_API_KEY", "test-token")
    monkeypatch.setenv("JELLYFIN_URL", "http://example.test")
    monkeypatch.delenv("JELLYFIN_API_KEY_FILE", raising=False)
    monkeypatch.setattr(sync, "Jellyfin", Mock())
    worker = Mock()
    worker.return_value.run.return_value = 0
    monkeypatch.setattr(sync, "Sync", worker)
    assert commands.main(["library", "sync", "--fix-covers"]) == 0
    assert worker.call_args.kwargs["fix_covers"] is True
    monkeypatch.setenv("FIX_COVERS", "1")
    assert commands.main(["library", "sync"]) == 0
    assert worker.call_args.kwargs["fix_covers"] is True
    assert commands.main(["library", "plan"]) == 0
    assert worker.call_args.kwargs["fix_covers"] is False
