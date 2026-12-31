"""Storage owner (Phase 6 / Section 5.6).

Manages per-job workspaces, validates downloads, and publishes finished releases
into the final music folder using a conflict policy that, by default, never
deletes or overwrites existing files.
"""

from __future__ import annotations

import errno
import filecmp
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from threading import Lock

from .errors import StorageError
from .models import DownloadJob
from .utils import input_fingerprint

# Files that indicate an incomplete or non-final download.
PARTIAL_SUFFIXES = (".part", ".ytdl", ".webm", ".webp", ".temp", ".tmp")

VALID_CONFLICT_POLICIES = frozenset(
    {"merge-safe", "rename-new", "rename-existing", "skip-existing", "replace-existing"}
)

AUDIO_SUFFIXES = (".m4a", ".mp3", ".opus", ".flac", ".ogg", ".aac", ".wav")


@contextmanager
def directory_lock(path: Path, *, wait: bool = False):
    """Lock a stable file until its handle closes, including on process exit."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                mode = fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB
                fcntl.flock(lock, mode)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            raise StorageError(f"Another download is using {path.parent}") from exc
        yield


class StorageManager:
    def __init__(
        self,
        work_dir: Path,
        output_root: Path,
        conflict_policy: str = "merge-safe",
    ):
        if conflict_policy not in VALID_CONFLICT_POLICIES:
            raise StorageError(f"Unknown conflict policy: {conflict_policy}")
        self.work_dir = Path(work_dir)
        self.output_root = Path(output_root)
        self.conflict_policy = conflict_policy
        self._publish_lock = Lock()

    # ── workspace ─────────────────────────────────────────────────────────--
    def prepare_job_workspace(self, job: DownloadJob) -> Path:
        ws = self.work_dir / f"job-{job.job_id}"
        (ws / "downloads").mkdir(parents=True, exist_ok=True)
        (ws / "logs").mkdir(parents=True, exist_ok=True)
        return ws

    def workspace_for(self, job: DownloadJob) -> Path:
        return self.work_dir / f"job-{job.job_id}"

    # ── validation ─────────────────────────────────────────────────────────-
    def find_partial_files(self, folder: Path) -> list[Path]:
        return [
            p
            for p in Path(folder).rglob("*")
            if p.is_file() and p.suffix.lower() in PARTIAL_SUFFIXES
        ]

    def find_audio_files(self, folder: Path) -> list[Path]:
        return [
            p
            for p in Path(folder).rglob("*")
            if p.is_file() and p.suffix.lower() in AUDIO_SUFFIXES
        ]

    # ── finalisation ─────────────────────────────────────────────────────--
    def staged_audio(self, job: DownloadJob) -> list[Path]:
        downloads = self.workspace_for(job) / "downloads"
        if not downloads.is_dir():
            raise StorageError(f"No downloads directory for job {job.job_id}")

        partials = self.find_partial_files(downloads)
        if partials:
            raise StorageError(
                f"Leftover temporary files detected: "
                f"{', '.join(p.name for p in partials[:5])}"
            )

        audio = self.find_audio_files(downloads)
        if not audio:
            raise StorageError(f"No audio files produced for job {job.job_id}")
        return audio

    def finalize_job(self, job: DownloadJob) -> list[Path]:
        """Publish the staged files, retaining the workspace until completion is recorded."""
        self.staged_audio(job)
        downloads = self.workspace_for(job) / "downloads"
        published = []
        with self._publish_lock, directory_lock(self.output_root / ".ytmad-publish.lock", wait=True):
            for artist in sorted(downloads.iterdir()):
                destination = self.output_root / artist.name
                if artist.is_dir():
                    if destination.is_symlink() or destination.exists() and not destination.is_dir():
                        raise StorageError(f"Artist folder is blocked: {destination}")
                    destination.mkdir(exist_ok=True)
                    for release in sorted(artist.iterdir()):
                        published.extend(self._publish_release(release, destination / release.name, job))
                else:
                    published.extend(self._publish_release(artist, destination, job))
        return published

    def _publish_release(self, src: Path, dest: Path, job: DownloadJob) -> list[Path]:
        if dest.is_symlink():
            raise StorageError(f"Release path is a symbolic link: {dest}")
        if self._same_content(src, dest):
            self._discard_replaced_release(dest, job)
            return self._audio_at(src, dest)
        if not dest.exists():
            self._publish_copy(src, dest)
            self._discard_replaced_release(dest, job)
            return self._audio_at(src, dest)

        policy = self.conflict_policy
        if policy == "skip-existing":
            return []
        if policy == "replace-existing":
            backup = self._replacement_backup(dest, job)
            self._publish_copy(src, dest, backup=backup)
            self._discard_replaced_release(dest, job)
        elif policy == "rename-existing":
            self._publish_copy(src, dest, backup=self._next_available(dest))
        elif policy == "rename-new":
            dest = self._publish_under_available_name(src, dest)
        else:
            return self._merge_safe(src, dest)
        return self._audio_at(src, dest)

    def _merge_safe(self, src: Path, dest: Path) -> list[Path]:
        if self._same_content(src, dest):
            return self._audio_at(src, dest)
        if not dest.exists() and not dest.is_symlink():
            self._publish_copy(src, dest)
            return self._audio_at(src, dest)
        if src.is_dir() and dest.is_dir():
            if dest.is_symlink():
                raise StorageError(f"Directory is a symbolic link: {dest}")
            published = []
            for child in sorted(src.iterdir()):
                published.extend(self._merge_safe(child, dest / child.name))
            return published
        return self._audio_at(src, self._publish_under_available_name(src, dest))

    def _publish_under_available_name(self, src: Path, dest: Path) -> Path:
        candidate = self._next_available(dest, matching=src)
        if not candidate.exists():
            self._publish_copy(src, candidate)
        return candidate

    def _audio_at(self, src: Path, dest: Path) -> list[Path]:
        if src.is_dir():
            return [dest / path.relative_to(src) for path in self.find_audio_files(src)]
        return [dest] if src.suffix.lower() in AUDIO_SUFFIXES else []

    @classmethod
    def _same_content(cls, src: Path, dest: Path) -> bool:
        if dest.is_symlink():
            return False
        if src.is_dir():
            return (dest.is_dir() and {p.name for p in src.iterdir()} == {p.name for p in dest.iterdir()}
                    and all(cls._same_content(path, dest / path.name) for path in src.iterdir()))
        return dest.is_file() and filecmp.cmp(src, dest, shallow=False)

    @staticmethod
    def _replacement_backup(dest: Path, job: DownloadJob) -> Path:
        key = input_fingerprint(job.job_id, dest.name)[:24]
        return dest.with_name(f".ytmad-replace-{key}")

    def _discard_replaced_release(self, dest: Path, job: DownloadJob) -> None:
        if self.conflict_policy == "replace-existing":
            self._remove(self._replacement_backup(dest, job))

    @staticmethod
    def _publish_copy(src: Path, dest: Path, *, backup: Path | None = None) -> None:
        # Prepare the full copy on the destination filesystem before renaming.
        # A failed copy never exposes partial audio or moves the old release.
        with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".ytmad-publish-") as directory:
            staged = Path(directory) / "release"
            if src.is_dir():
                shutil.copytree(src, staged)
            else:
                shutil.copy2(src, staged)
            if backup is not None:
                if backup.exists() or backup.is_symlink():
                    raise StorageError(f"Backup already exists: {backup}")
                dest.rename(backup)
            try:
                if dest.exists() or dest.is_symlink():
                    raise FileExistsError(dest)
                staged.rename(dest)
            except BaseException:
                if backup is not None and not dest.exists() and not dest.is_symlink():
                    backup.rename(dest)
                raise

    @classmethod
    def _next_available(cls, dest: Path, *, matching: Path | None = None) -> Path:
        stem, suffix = dest.stem, dest.suffix
        parent = dest.parent
        n = 1
        while True:
            candidate = parent / f"{stem} ({n}){suffix}"
            if (not candidate.exists() and not candidate.is_symlink()
                    or matching is not None and cls._same_content(matching, candidate)):
                return candidate
            n += 1

    @staticmethod
    def _remove(path: Path) -> None:
        if path.is_symlink():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()

    # ── cleanup ───────────────────────────────────────────────────────────--
    def cleanup_job(self, job: DownloadJob) -> None:
        """Remove a finished job's workspace. Failed jobs are left in place."""
        ws = self.workspace_for(job)
        if ws.is_dir():
            shutil.rmtree(ws, ignore_errors=True)
