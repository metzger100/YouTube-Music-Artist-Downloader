"""Command-line entry point and lifecycle orchestrator.

Wires the independent layers together across the seven phases. The CLI itself
contains no domain logic beyond sequencing and error handling.
"""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack
from pathlib import Path
from typing import Optional

from . import errors
from .config import build_config, validate_config, AppConfig
from .cookies import build_cookie_provider
from .discovery import (
    DiscoveryCache,
    DiscoveryNoMatchError,
    YTMusicDiscoveryProvider,
    manual_release,
)
from .downloader import Downloader
from .inputs import parse_artists_file, parse_direct_releases_file
from .metadata import MetadataProcessor
from .models import Release, RunSummary
from .planner import JobState, Planner
from .reporting import Reporter, setup_logging
from .storage import StorageManager, directory_lock
from . import utils


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="ytmusic_artist_downloader",
        description=(
            "Discover artists/releases via ytmusicapi and download them with "
            "yt-dlp. Resumable, conservative, and safe with existing files."
        ),
    )
    add_download_options(p)
    return p


def add_download_options(parser: argparse.ArgumentParser, source: str | None = None) -> None:
    inputs = parser.add_argument_group("release selection")
    if source == "artists":
        inputs.add_argument("artists", metavar="FILE", help="File containing artist names.")
    else:
        inputs.add_argument("--artists", help="File containing artist names.")
    if source == "releases":
        inputs.add_argument("direct_releases", metavar="FILE", help="File containing release URLs or IDs.")
    else:
        inputs.add_argument("--direct-releases", help="File containing direct release URLs.")
    inputs.add_argument("--refresh-discovery", action="store_true",
                        help="Fetch discovery data again and update the cache.")
    inputs.add_argument("--allow-low-confidence", action="store_true",
                        help="Allow low-confidence artist matches.")

    storage = parser.add_argument_group("storage")
    storage.add_argument("--output-dir", default="music", help="Final music folder. Default: music")
    storage.add_argument("--work-dir", default="work", help="Temporary working folder. Default: work")
    storage.add_argument("--cache-dir", default="cache", help="Discovery cache folder. Default: cache")
    storage.add_argument("--state-dir", default="state", help="Runtime state folder. Default: state")
    storage.add_argument("--conflict-policy", default="merge-safe",
                         choices=["merge-safe", "rename-existing", "rename-new",
                                  "replace-existing", "skip-existing"],
                         help="Release folder conflict policy. Default: merge-safe")

    p = parser.add_argument_group("yt-dlp")
    p.add_argument("--auth", choices=["none", "cookies"], default="none",
                   help="yt-dlp authentication mode. Default: none")
    p.add_argument("--cookies", help="Static Netscape cookie file for yt-dlp.")
    p.add_argument("--workers", type=int, default=1,
                   help="Number of parallel yt-dlp jobs. Default: 1")
    p.add_argument("--concurrent-fragments", type=int, default=2,
                   help="yt-dlp concurrent fragment count. Default: 2")
    p.add_argument("--yt-dlp-arg", action="append", default=[],
                   help=("Pass one extra argument directly to yt-dlp. "
                         "Repeat for arguments and their values. For values "
                         "that start with '-', use '='; e.g. "
                         "--yt-dlp-arg=--extractor-args "
                         "--yt-dlp-arg youtube:player_client=mweb."))
    p.add_argument("--yt-dlp-args", action="append", default=[],
                   help=("Pass shell-style extra arguments directly to yt-dlp. "
                         "Can be repeated. Example: "
                         "--yt-dlp-args='--remote-components ejs:github'."))
    p.add_argument("--no-metadata-patch", action="store_true",
                   help="Keep the original yt-dlp tags without the YouTube Music album lookup.")

    execution = parser.add_argument_group("execution")
    execution.add_argument("--dry-run", action="store_true",
                           help="Preview downloads. Exit 1 if artist discovery is incomplete.")
    execution.add_argument("--fail-fast", action="store_true",
                           help="Stop scheduling new jobs after the first failed job.")
    execution.add_argument("--verbose", action="store_true", help="Print detailed logs.")
    execution.add_argument("--fix-covers", action="store_true",
                           help="Square embedded covers on newly downloaded tracks.")


# ── Phase 3: discovery ────────────────────────────────────────────────────--
def run_discovery(
    config: AppConfig,
    reporter: Reporter,
    cache: DiscoveryCache,
    summary: RunSummary,
) -> list[Release]:
    artists: list = []
    inline_releases: list = []
    if config.input_file:
        artists, inline = parse_artists_file(config.input_file)
        inline_releases += inline
    if config.direct_releases_file:
        inline_releases += parse_direct_releases_file(config.direct_releases_file)

    summary.artists_requested = len(artists)
    manual = [manual_release(r) for r in inline_releases]
    if not artists:
        summary.releases_found = len(manual)
        return manual

    # Fingerprint the artist input so a changed input file invalidates the
    # cache. Includes every identity-relevant field, not just the display name,
    # so two entries that differ only by channel/browse ID hash differently.
    fingerprint = utils.input_fingerprint(
        *[
            "|".join(
                [
                    a.query or "",
                    a.provided_name or "",
                    a.provided_url or "",
                    a.provided_browse_id or "",
                ]
            )
            for a in artists
        ]
    )
    # Cache hit: reuse releases only if the input fingerprint matches.
    if config.discovery_cache and not config.refresh_discovery:
        cached = cache.load_releases(fingerprint)
        if cached is not None:
            reporter.log.info("Using cached discovery (%d releases).", len(cached))
            # Manual releases always merge in fresh (they bypass discovery).
            combined = cached + manual
            summary.artists_resolved = len(artists)
            summary.releases_found = len(combined)
            return combined

    provider = YTMusicDiscoveryProvider(config.confidence_threshold)
    identities = []
    releases: list[Release] = []

    for req in artists:
        try:
            identity = provider.resolve_artist(req)
        except DiscoveryNoMatchError as exc:
            reporter.log.warning("No match for %r: %s", req.query, exc)
            cache.record_error(errors.DISCOVERY_NO_MATCH, req.query, str(exc))
            summary.discovery_failures += 1
            continue
        except errors.DiscoveryError as exc:
            reporter.log.warning("Discovery failed for %r: %s", req.query, exc)
            cache.record_error(errors.DISCOVERY_API_ERROR, req.query, str(exc))
            summary.discovery_failures += 1
            continue

        if identity.confidence < config.confidence_threshold and not config.allow_low_confidence:
            reporter.log.warning(
                "Skipping low-confidence match for %r (%.2f).",
                req.query, identity.confidence,
            )
            cache.record_error(
                errors.DISCOVERY_LOW_CONFIDENCE, req.query,
                f"confidence={identity.confidence}",
            )
            summary.discovery_failures += 1
            continue

        identities.append(identity)
        summary.artists_resolved += 1
        try:
            releases.extend(provider.get_releases(identity, complete=True))
        except errors.DiscoveryError as exc:
            reporter.log.warning("Release fetch failed for %s: %s",
                                 identity.resolved_name, exc)
            cache.record_error(errors.DISCOVERY_API_ERROR, identity.resolved_name, str(exc))
            summary.discovery_failures += 1

    # Persist only the discovered (non-manual) releases under the fingerprint;
    # manual releases are appended afterwards so they are never cached against
    # the wrong input.
    if config.discovery_cache:
        cache.save(identities, releases, fingerprint, complete=not summary.discovery_failures)

    combined = releases + manual
    summary.releases_found = len(combined)
    return combined


# ── Phase 5+6: download a single job (used by the worker pool) ───────────────
def _process_job(
    job,
    config: AppConfig,
    downloader: Downloader,
    storage: StorageManager,
    metadata: MetadataProcessor,
    reporter: Reporter,
    state: JobState,
):
    reporter.job_started(job)
    running = job.with_status("running")
    state.append_event(running)

    workspace = storage.prepare_job_workspace(job)
    downloads = workspace / "downloads"
    ready = workspace / "ready.json"
    saved_files = utils.read_json(ready)
    reuse_staging = False
    if isinstance(saved_files, list):
        try:
            staged = storage.staged_audio(job)
            reuse_staging = saved_files == sorted(str(path.relative_to(downloads)) for path in staged)
        except errors.StorageError:
            pass

    result = None
    if not reuse_staging:
        ready.unlink(missing_ok=True)
        result = downloader.download(job, workspace)
        reporter.job_finished(job, result)
        if not result.success:
            record = reporter.record_failed_job(job, result, result.error_category or errors.YT_DLP_ERROR)
            failed = job.with_status("failed")
            state.append_event(failed)
            return failed, record

    try:
        expected = storage.staged_audio(job)
        if not reuse_staging:
            metadata.process_release_folder(downloads, job.release_url)
            if config.fix_covers:
                from .covers import cover_files, fix_file

                for path in cover_files(downloads):
                    fix_file(path)
            utils.write_json_atomic(ready, sorted(str(path.relative_to(downloads)) for path in expected))
        published = storage.finalize_job(job)
        if len(set(published)) == len(expected):
            finished = job.with_status("done")
            state.mark_release_complete(finished, published)
            reporter.log.info("  published: %s", job.release_title)
        elif config.conflict_policy == "skip-existing":
            finished = job.with_status("skipped")
            reporter.log.info("  skipped existing release: %s", job.release_title)
        else:
            raise errors.StorageError("The published audio files do not match the staged release")
        storage.cleanup_job(job)
    except Exception as exc:  # noqa: BLE001
        category = (
            errors.POSTPROCESS_ERROR
            if "audio" in str(exc).lower() or "temporary" in str(exc).lower()
            else errors.FILESYSTEM_ERROR
        )
        record = reporter.record_failed_job(job, result, category)
        reporter.log.warning("  postprocess failed: %s", exc)
        failed = job.with_status("failed")
        state.append_event(failed)
        return failed, record

    state.append_event(finished)
    return finished, None


# ── Main ─────────────────────────────────────────────────────────────────--
def main(argv: Optional[list[str]] = None) -> int:
    return run_command(build_parser().parse_args(argv))


def run_command(args: argparse.Namespace) -> int:
    config = build_config(args)

    try:
        warnings = validate_config(config)
    except errors.ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    with ExitStack() as locks:
        try:
            dirs = {path.resolve() for path in (config.work_dir, config.state_dir, config.cache_dir)}
            for directory in sorted(dirs):
                locks.enter_context(directory_lock(directory / ".ytmad-run.lock"))
        except (errors.StorageError, OSError) as exc:
            print(f"Cannot start download: {exc}", file=sys.stderr)
            return 1
        return _run_downloads(config, warnings)


def _run_downloads(config: AppConfig, warnings: list[str]) -> int:
    setup_logging(config)
    reporter = Reporter(config)
    for w in warnings:
        reporter.log.warning("Warning: %s", w)

    summary = RunSummary(
        started_at=utils.utc_now_iso(),
        cookie_mode=config.cookie_mode,
        download_workers=config.download_workers,
    )

    cache = DiscoveryCache(config.cache_dir)
    state = JobState(config.state_dir)
    planner = Planner(config.output_dir, completed_job_ids=state.completed_job_ids(config.output_dir))

    # Phase 3 (guard the input/discovery boundary so bad input is a clean exit).
    try:
        releases = run_discovery(config, reporter, cache, summary)
    except errors.InputError as exc:
        reporter.log.error("Input error: %s", exc)
        return 2
    except errors.DiscoveryError as exc:
        reporter.log.error("Discovery error: %s", exc)
        return 1
    if summary.discovery_failures:
        reporter.log.error("Artist discovery incomplete (%d failed). Rerun to retry.",
                           summary.discovery_failures)

    # Phase 4 (resume-aware).
    jobs = planner.create_jobs(releases)
    state.save_jobs(jobs)
    summary.jobs_created = len(jobs)

    pending = [j for j in jobs if j.status == "pending"]
    summary.jobs_skipped = sum(1 for j in jobs if j.status == "skipped")
    summary.jobs_done = sum(1 for j in jobs if j.status == "done")

    reporter.log.info(
        "Plan: %d jobs (%d pending, %d already done, %d skipped).",
        len(jobs), len(pending), summary.jobs_done, summary.jobs_skipped,
    )

    if config.dry_run:
        reporter.log.info("Dry run — no downloads performed. Planned releases:")
        for j in jobs:
            reporter.log.info("  [%s] %s — %s", j.status, j.artist_name, j.release_title)
        summary.finished_at = utils.utc_now_iso()
        reporter.write_summary(summary)
        return int(bool(summary.discovery_failures))

    downloader = Downloader(config, build_cookie_provider(config))
    storage = StorageManager(config.work_dir, config.output_dir, config.conflict_policy)
    metadata = MetadataProcessor(enabled=config.metadata_patch)

    final_jobs = {j.job_id: j for j in jobs}

    # Incremental scheduling: keep at most `workers` jobs in flight so that on a
    # --fail-fast failure we can stop submitting the remaining queue. Note this
    # cancels not-yet-started jobs; jobs already running finish naturally (we do
    # not kill live yt-dlp subprocesses).
    pool_failed = False
    try:
        _run_jobs(config, pending, final_jobs, summary,
                  downloader, storage, metadata, reporter, state)
    except Exception as exc:  # noqa: BLE001 - last-resort guard around the pool
        reporter.log.error("Unexpected error during downloads: %s", exc)
        pool_failed = True

    state.save_jobs([final_jobs[k] for k in sorted(final_jobs)])
    summary.finished_at = utils.utc_now_iso()
    reporter.write_summary(summary)
    reporter.print_final(summary)
    return int(pool_failed or summary.discovery_failures > 0 or summary.jobs_failed > 0)


def _run_jobs(
    config: AppConfig,
    pending: list,
    final_jobs: dict,
    summary: RunSummary,
    downloader: Downloader,
    storage: StorageManager,
    metadata: MetadataProcessor,
    reporter: Reporter,
    state: JobState,
) -> None:
    queue = iter(pending)
    stop = False
    with ThreadPoolExecutor(max_workers=config.download_workers) as pool:
        in_flight = {}
        while True:
            while not stop and len(in_flight) < config.download_workers:
                job = next(queue, None)
                if job is None:
                    break
                in_flight[pool.submit(_process_job, job, config, downloader, storage,
                                      metadata, reporter, state)] = job
            if not in_flight:
                break

            done_futures, _ = wait(in_flight, return_when=FIRST_COMPLETED)
            for future in done_futures:
                job = in_flight.pop(future)
                try:
                    updated, _failure = future.result()
                except Exception as exc:
                    reporter.log.error("Unexpected error for %s: %s", job.release_title, exc)
                    updated = job.with_status("failed")
                    reporter.record_failed_job(job, None, errors.UNKNOWN_ERROR)
                    state.append_event(updated)
                final_jobs[updated.job_id] = updated
                if updated.status == "done":
                    summary.jobs_done += 1
                elif updated.status == "skipped":
                    summary.jobs_skipped += 1
                elif updated.status == "failed":
                    summary.jobs_failed += 1
                    if config.fail_fast and not stop:
                        stop = True
                        reporter.log.warning("--fail-fast: not scheduling remaining jobs.")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
