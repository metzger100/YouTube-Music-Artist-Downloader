"""Planning owner (Phase 4 / Section 5.3).

Converts discovered releases into deterministic download jobs and owns job
state. The downloader only *consumes* jobs; it never creates or mutates the
plan files.

Release-level resume uses a completion record written after publication.
The job snapshot is used for reporting and the completion record is checked
against the files in the requested output directory.
"""

from __future__ import annotations

import threading
from pathlib import Path

from . import utils
from .models import DownloadJob, Release


class JobState:
    """Owns the on-disk job state (``state/jobs.json`` etc.).

    Used both to persist a fresh plan and to resume an interrupted run. Append
    operations are guarded by a lock so multiple download workers can record
    events to the same JSONL files safely.
    """

    def __init__(self, state_dir: Path):
        self.state_dir = Path(state_dir)
        self.jobs_json = self.state_dir / "jobs.json"
        self.jobs_jsonl = self.state_dir / "jobs.jsonl"
        self.failed_jobs = self.state_dir / "failed-jobs.jsonl"
        self.completed_releases = self.state_dir / "completed-releases.jsonl"
        self.summary_json = self.state_dir / "summary.json"
        self._lock = threading.Lock()

    def load_jobs(self) -> list[DownloadJob]:
        raw = utils.read_json(self.jobs_json, default=[])
        return [DownloadJob.from_dict(j) for j in raw]

    def save_jobs(self, jobs: list[DownloadJob]) -> None:
        # jobs.json is the authoritative, deterministic snapshot.
        with self._lock:
            utils.write_json_atomic(self.jobs_json, [j.to_dict() for j in jobs])

    def append_event(self, job: DownloadJob) -> None:
        """Append a status transition to the append-only jobs.jsonl trail."""
        record = job.to_dict()
        record["recorded_at"] = utils.utc_now_iso()
        with self._lock:
            utils.append_jsonl(self.jobs_jsonl, record)

    def record_failure(self, record: dict) -> None:
        with self._lock:
            utils.append_jsonl(self.failed_jobs, record)

    def mark_release_complete(self, job: DownloadJob, published: list[Path]) -> None:
        root = job.output_root.resolve()
        files = sorted({str(path.resolve().relative_to(root)) for path in published})
        if not files or not all((root / file).is_file() for file in files):
            raise OSError("Some published audio files could not be verified")
        with self._lock:
            utils.append_jsonl(
                self.completed_releases,
                {
                    "job_id": job.job_id,
                    "release_url": job.release_url,
                    "output_root": str(root),
                    "files": files,
                    "completed_at": utils.utc_now_iso(),
                },
                durable=True,
            )

    def completed_job_ids(self, output_root: Path) -> set[str]:
        root = output_root.resolve()
        records = {
            rec["job_id"]: rec["files"]
            for rec in utils.read_jsonl(self.completed_releases)
            if (isinstance(rec.get("job_id"), str) and rec.get("output_root") == str(root)
                and isinstance(rec.get("files"), list))
        }
        return {
            job_id for job_id, files in records.items()
            if files and all(isinstance(file, str) and not Path(file).is_absolute()
                             and (root / file).resolve().is_relative_to(root) and (root / file).is_file()
                             for file in files)
        }


class Planner:
    """Creates jobs from releases with deduplication and skip logic."""

    def __init__(
        self,
        output_root: Path,
        completed_job_ids: set[str] | None = None,
    ):
        self.output_root = Path(output_root)
        # Release-level completion comes from our own marker file, not yt-dlp.
        self.completed_job_ids = set(completed_job_ids or set())

    def create_jobs(self, releases: list[Release]) -> list[DownloadJob]:
        """Build the deduplicated, deterministic job list.

        - duplicate releases collapse to a single job (same job_id)
        - jobs present in the completed-releases marker are marked ``done``
        """
        jobs: dict[str, DownloadJob] = {}
        for rel in releases:
            job_id = utils.make_job_id(rel.artist_name, rel.url)
            if job_id in jobs:
                continue  # deduplicate

            jobs[job_id] = DownloadJob(
                job_id=job_id,
                artist_name=rel.artist_name,
                release_title=rel.title,
                release_type=rel.release_type,
                release_url=rel.url,
                output_root=self.output_root,
                status="done" if job_id in self.completed_job_ids else "pending",
            )

        # Deterministic ordering by job_id keeps jobs.json stable across runs.
        return [jobs[k] for k in sorted(jobs)]
