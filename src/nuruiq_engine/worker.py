"""Celery application and tasks."""

import logging
import resource
import time
import uuid
from datetime import timedelta
from itertools import batched
from typing import Any

from celery import Celery
from celery.exceptions import SoftTimeLimitExceeded
from celery.signals import setup_logging, worker_process_init
from sqlalchemy import select

from nuruiq_engine import jobs, search_index
from nuruiq_engine.config import get_settings
from nuruiq_engine.db import session_factory
from nuruiq_engine.domains import packs
from nuruiq_engine.extraction import extract
from nuruiq_engine.files import FileStore
from nuruiq_engine.logs import configure_logging, correlation_id
from nuruiq_engine.models import DocumentVersion, ProcessingJob
from nuruiq_engine.sections import ExtractionError
from nuruiq_engine.signing import forget_old_nonces

log = logging.getLogger(__name__)
settings = get_settings()
# A mistake in a domain pack stops the worker and the API here, and not a job later.
packs()

app = Celery("nuruiq", broker=settings.redis_url)
app.conf.update(
    task_ignore_result=True,
    task_serializer="json",
    accept_content=["json"],
    # One message at a time: jobs differ a lot in length.
    worker_prefetch_multiplier=1,
    task_soft_time_limit=settings.soft_time_limit_seconds,
    task_time_limit=settings.hard_time_limit_seconds,
    # Give memory back after unusually large files, or the next one would lack it.
    worker_max_tasks_per_child=100,
    worker_max_memory_per_child=settings.memory_limit_bytes // 2 // 1024,
    broker_connection_retry_on_startup=True,
    # Fail quickly when Redis is away; the sweeper repeats lost messages.
    broker_transport_options={"socket_timeout": 5, "socket_connect_timeout": 5},
    beat_schedule={
        "sweep": {"task": "nuruiq.sweep", "schedule": 60.0},
        # Also when no message came: after a new start, or if OpenSearch was away.
        "index": {"task": "nuruiq.index", "schedule": 60.0},
        "discard-files": {"task": "nuruiq.discard_files", "schedule": 3600.0},
    },
)


@setup_logging.connect
def _setup_logging(**_: Any) -> None:  # noqa: ANN401
    configure_logging(settings.log_level)


@worker_process_init.connect
def limit_memory(**_: Any) -> None:  # noqa: ANN401
    """Turn a file that fills the memory into an error that a person can see."""
    hard = resource.getrlimit(resource.RLIMIT_DATA)[1]
    resource.setrlimit(resource.RLIMIT_DATA, (settings.memory_limit_bytes, hard))


def dispatch(job_id: uuid.UUID, countdown: float = 0) -> None:
    """Announce a job. Failure is tolerable, because the sweeper finds it later."""
    try:
        process.apply_async(args=(str(job_id),), countdown=countdown, retry=False)
    except Exception:
        log.warning("Could not queue job", extra={"job_id": job_id}, exc_info=True)


def announce_changes() -> None:
    """Have the search index updated soon, and not only at the next regular time."""
    if settings.search_url is None:
        return
    try:
        update_index.apply_async(retry=False)
    except Exception:
        log.warning("Could not queue the update of the index", exc_info=True)


@app.task(name="nuruiq.index")
def update_index() -> None:
    try:
        # In parts, so that new documents do not wait for a whole new index.
        has_more = search_index.update_index(seconds=settings.soft_time_limit_seconds / 4)
    except search_index.SearchUnavailable as error:
        log.warning("The search index was not updated", extra={"reason": str(error)})
        return
    if has_more:
        announce_changes()


@app.task(name="nuruiq.process")
def process(job_id: str) -> None:
    sessions = session_factory()
    # Outlive the hard limit, or a second worker could start while we still run.
    lease = timedelta(seconds=settings.hard_time_limit_seconds + 30)
    with sessions.begin() as session:
        job = jobs.claim(session, uuid.UUID(job_id), lease)
        if job is None:
            return
        version = job.version
        correlation_id.set(job.correlation_id)
    context = {"job_id": job.id, "document_uuid": version.document_id, "attempt": job.attempts}

    try:
        if job.attempts > settings.max_attempts:
            # Only reached when workers die without reporting an error.
            raise ExtractionError("worker_lost", "Processing was cut off repeatedly.")
        # Then there is time left to store the text.
        deadline = time.monotonic() + settings.soft_time_limit_seconds / 2
        extraction = extract(FileStore(settings.files_path).path(version.sha256), version.file_name)
        with sessions.begin() as session:
            sections, figures = jobs.complete(session, job, extraction, deadline)
        with sessions.begin() as session:
            jobs.retire_if_replaced(session, job)
        announce_changes()
        log.info(
            "Job completed",
            extra={
                **context,
                "sections": sections,
                "figures": figures,
                "needs_review": extraction.needs_review,
            },
        )
    except jobs.LeaseLost:
        log.warning("Job is gone or was taken over", extra=context)
    except ExtractionError as error:
        # A later version of the engine may read more formats.
        retryable = error.code in ("worker_lost", "unsupported_format")
        _fail(job, error.code, error.detail, retryable)
        log.warning("Job failed", extra={**context, "error_code": error.code})
    except MemoryError:
        _fail(job, "too_large", "Processing needs too much memory.", retryable=False)
        log.warning("Job failed", extra={**context, "error_code": "too_large"})
    except SoftTimeLimitExceeded:
        _fail(job, "timeout", "Processing took too long.", retryable=True)
        log.warning("Job failed", extra={**context, "error_code": "timeout"})
    except Exception:
        log.exception("Attempt failed", extra=context)
        if job.attempts >= settings.max_attempts:
            _fail(job, "internal_error", "Processing failed repeatedly.", retryable=True)
            return
        try:
            with sessions.begin() as session:
                jobs.release(session, job)
        except jobs.LeaseLost:
            # For example because the document and its file were removed.
            log.warning("Job is gone or was taken over", extra=context)
            return
        dispatch(job.id, countdown=jobs.backoff_seconds(job.attempts))


def _fail(job: ProcessingJob, code: str, detail: str, retryable: bool) -> None:
    try:
        with session_factory().begin() as session:
            jobs.fail(session, job, code, detail, retryable)
        announce_changes()
    except jobs.LeaseLost:
        log.warning("Job is gone or was taken over", extra={"job_id": job.id})


@app.task(name="nuruiq.sweep")
def sweep() -> None:
    """Announce jobs again whose message or worker was lost, and drop old nonces."""
    with session_factory().begin() as session:
        forget_old_nonces(session)
        stale = jobs.take_stale_jobs(session, timedelta(seconds=settings.stale_after_seconds))
    for job_id in stale:
        log.warning("Announcing stale job again", extra={"job_id": job_id})
        dispatch(job_id)


@app.task(name="nuruiq.discard_files")
def discard_files() -> None:
    """Delete files that no version needs: of refused requests, or after a crash."""
    try:
        _discard_files(FileStore(settings.files_path))
    except SoftTimeLimitExceeded:
        log.warning("Not all files were checked. The next run starts elsewhere.")


def _discard_files(files: FileStore) -> None:
    files.discard_abandoned()
    for batch in batched(files.stored(), 1000, strict=False):
        with session_factory()() as session:
            needed = set(
                session.scalars(
                    select(DocumentVersion.sha256).where(DocumentVersion.sha256.in_(batch))
                )
            )
        for sha256 in set(batch) - needed:
            # Looks again, because a version may have arrived since.
            try:
                with session_factory().begin() as session:
                    if files.discard_unused(session, sha256):
                        log.info("Unused file deleted", extra={"sha256": sha256})
            except OSError:
                # One file must not keep the others.
                log.warning("Could not delete a file", extra={"sha256": sha256}, exc_info=True)
