from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, BrokenBarrierError

import pytest

from ytmusic_artist_downloader import storage
from ytmusic_artist_downloader.errors import StorageError
from ytmusic_artist_downloader.models import DownloadJob
from ytmusic_artist_downloader.storage import StorageManager


def _job(tmp_path, job_id="job1"):
    return DownloadJob(
        job_id=job_id,
        artist_name="Artist",
        release_title="Album",
        release_type="album",
        release_url="https://music.youtube.com/browse/MPRE1",
        output_root=tmp_path / "music",
    )


def _populate(ws, artist="Artist", album="Album", track="01 - Song.m4a"):
    d = ws / "downloads" / artist / album
    d.mkdir(parents=True, exist_ok=True)
    (d / track).write_text("audio", encoding="utf-8")
    return d


def test_invalid_policy_rejected(tmp_path):
    with pytest.raises(StorageError):
        StorageManager(tmp_path / "work", tmp_path / "music", "destroy-everything")


def test_finalize_moves_audio(tmp_path):
    sm = StorageManager(tmp_path / "work", tmp_path / "music")
    job = _job(tmp_path)
    ws = sm.prepare_job_workspace(job)
    _populate(ws)
    sm.finalize_job(job)
    assert (tmp_path / "music" / "Artist" / "Album" / "01 - Song.m4a").is_file()


def test_partial_file_blocks_finalize(tmp_path):
    sm = StorageManager(tmp_path / "work", tmp_path / "music")
    job = _job(tmp_path)
    ws = sm.prepare_job_workspace(job)
    d = _populate(ws)
    (d / "01 - Song.m4a.part").write_text("incomplete", encoding="utf-8")
    with pytest.raises(StorageError):
        sm.finalize_job(job)


def test_no_audio_blocks_finalize(tmp_path):
    sm = StorageManager(tmp_path / "work", tmp_path / "music")
    job = _job(tmp_path)
    ws = sm.prepare_job_workspace(job)
    d = ws / "downloads" / "Artist" / "Album"
    d.mkdir(parents=True)
    (d / "cover.webp").write_text("img", encoding="utf-8")
    # leftover webp is itself a partial marker -> StorageError
    with pytest.raises(StorageError):
        sm.finalize_job(job)


def test_merge_safe_never_overwrites(tmp_path):
    sm = StorageManager(tmp_path / "work", tmp_path / "music", "merge-safe")
    # pre-existing file in final location
    existing = tmp_path / "music" / "Artist" / "Album" / "01 - Song.m4a"
    existing.parent.mkdir(parents=True)
    existing.write_text("ORIGINAL", encoding="utf-8")

    job = _job(tmp_path)
    ws = sm.prepare_job_workspace(job)
    _populate(ws)  # same path, content "audio"
    sm.finalize_job(job)

    # original must be untouched
    assert existing.read_text(encoding="utf-8") == "ORIGINAL"
    # new file kept under an alternate name
    alt = tmp_path / "music" / "Artist" / "Album" / "01 - Song (1).m4a"
    assert alt.is_file()


@pytest.mark.parametrize("separate_publishers", [False, True])
def test_parallel_merge_safe_preserves_every_track(tmp_path, monkeypatch, separate_publishers):
    sm = StorageManager(tmp_path / "work", tmp_path / "music", "merge-safe")
    filename = "01 - Song.m4a"
    album = sm.output_root / "Artist" / "Album"
    album.mkdir(parents=True)
    (album / filename).write_bytes(b"original")
    jobs = [_job(tmp_path, job_id) for job_id in ("first", "second")]
    publishers = [sm, StorageManager(tmp_path / "other-work", sm.output_root) if separate_publishers else sm]
    for publisher, job in zip(publishers, jobs):
        staged = _populate(publisher.prepare_job_workspace(job))
        (staged / filename).write_bytes(job.job_id.encode())

    start = Barrier(2, timeout=5)
    move_race = Barrier(2, timeout=1)
    copy = storage.shutil.copy2

    def competing_copy(source, destination):
        if Path(source).suffix == ".m4a":
            # Without publication locking, both workers can pick the same name.
            try:
                move_race.wait()
            except BrokenBarrierError:
                pass
        return copy(source, destination)

    def finalize(publisher, job):
        start.wait()
        return publisher.finalize_job(job)

    monkeypatch.setattr(storage.shutil, "copy2", competing_copy)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(finalize, publishers, jobs))
    assert (album / filename).read_bytes() == b"original"
    assert sorted(path.read_bytes() for path in album.glob("*.m4a")) == [b"first", b"original", b"second"]


def test_skip_existing_keeps_original(tmp_path):
    sm = StorageManager(tmp_path / "work", tmp_path / "music", "skip-existing")
    existing = tmp_path / "music" / "Artist" / "Album"
    existing.mkdir(parents=True)
    (existing / "marker.txt").write_text("keep", encoding="utf-8")

    job = _job(tmp_path)
    ws = sm.prepare_job_workspace(job)
    _populate(ws)
    assert sm.finalize_job(job) == []
    assert (existing / "marker.txt").read_text(encoding="utf-8") == "keep"
    job = _job(tmp_path, "second")
    _populate(sm.prepare_job_workspace(job), album="New album")
    assert sm.finalize_job(job) == [existing.parent / "New album" / "01 - Song.m4a"]


@pytest.mark.parametrize("interrupt", [False, True])
def test_replace_existing_preserves_other_albums_and_recovers(tmp_path, monkeypatch, interrupt):
    sm = StorageManager(tmp_path / "work", tmp_path / "music", "replace-existing")
    artist = sm.output_root / "Artist"
    old_album = artist / "Album"
    old_album.mkdir(parents=True)
    (old_album / "old.m4a").write_bytes(b"old")
    unrelated = artist / "Unrelated album"
    unrelated.mkdir()
    (unrelated / "other.m4a").write_bytes(b"other")
    job = _job(tmp_path)
    _populate(sm.prepare_job_workspace(job))
    backup = sm._replacement_backup(old_album, job)

    if interrupt:
        # A forced stop after moving the original aside leaves the backup
        # available. The next process can finish publishing from staging.
        old_album.rename(backup)
    else:
        rename = Path.rename

        def fail_final_rename(src, dest):
            if src.name == "release":
                assert (backup / "old.m4a").read_bytes() == b"old"
                raise OSError("injected final rename failure")
            return rename(src, dest)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "rename", fail_final_rename)
            with pytest.raises(OSError, match="injected"):
                sm.finalize_job(job)
        assert (old_album / "old.m4a").read_bytes() == b"old"

    sm = StorageManager(tmp_path / "work", tmp_path / "music", "replace-existing")
    assert sm.finalize_job(job) == [old_album / "01 - Song.m4a"]
    assert not (old_album / "old.m4a").exists()
    assert not backup.exists()
    assert (unrelated / "other.m4a").read_bytes() == b"other"


def test_cleanup_removes_workspace(tmp_path):
    sm = StorageManager(tmp_path / "work", tmp_path / "music")
    job = _job(tmp_path)
    ws = sm.prepare_job_workspace(job)
    assert ws.is_dir()
    sm.cleanup_job(job)
    assert not ws.exists()
