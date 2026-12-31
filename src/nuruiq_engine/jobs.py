"""The life of a document inside the engine: registration, attempts, results.

The database decides everything. A queue message only says "look at this job",
so a lost, late or repeated message does no harm.
"""

import logging
import random
import uuid
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from itertools import batched

from sqlalchemy import delete, func, insert, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from nuruiq_engine.files import FileStore
from nuruiq_engine.models import (
    Document,
    DocumentVersion,
    JobStatus,
    ObservationReview,
    ProcessingJob,
    Section,
)
from nuruiq_engine.observation_store import Collector, retire
from nuruiq_engine.problems import Problem
from nuruiq_engine.schemas import DocumentIn
from nuruiq_engine.search_index import note_change, note_removal
from nuruiq_engine.sections import Extraction

log = logging.getLogger(__name__)


class LeaseLost(Exception):
    """Another worker took the job over, so this result must be dropped."""


def register(
    session: Session, document: DocumentIn, correlation_id: str
) -> tuple[ProcessingJob, bool]:
    """Record a published revision. Returns its job and whether it is new."""
    session.execute(
        pg_insert(Document)
        .values(
            id=document.document_uuid,
            access_level=document.access_level,
            owner=document.owner,
            latest_revision_id=document.revision_id,
        )
        .on_conflict_do_nothing()
    )
    # Requests for one document take turns from here.
    known = session.scalars(
        select(Document).where(Document.id == document.document_uuid).with_for_update()
    ).one()
    if known.removed_revision_id is not None and document.revision_id <= known.removed_revision_id:
        raise Problem(409, "revision_removed", "This revision was withdrawn.")
    if document.revision_id < known.latest_revision_id:
        raise Problem(409, "revision_outdated", "A newer revision is already known.")

    version = session.scalar(
        select(DocumentVersion).where(
            DocumentVersion.document_id == known.id,
            DocumentVersion.revision_id == document.revision_id,
        )
    )
    if version is not None:
        if version.sha256 != document.file.sha256:
            raise Problem(409, "revision_conflict", "This revision has a different file.")
        # The CMS can give a document to somebody else without a new revision.
        if known.owner != document.owner:
            known.owner = document.owner
            note_change(session, version.id)
        job = latest_job(session, version.id)
        if job.status != JobStatus.FAILED or not job.retryable:
            return job, False
        # Sending a revision again is how the CMS retries a failure that may pass.
        return _new_job(session, version.id, correlation_id), True

    replaced = session.scalar(
        select(DocumentVersion.id).where(
            DocumentVersion.document_id == known.id,
            DocumentVersion.revision_id == known.latest_revision_id,
        )
    )
    if replaced is not None:
        retire(session, replaced)
    known.latest_revision_id = document.revision_id
    known.access_level = document.access_level
    known.owner = document.owner
    version = DocumentVersion(
        document_id=known.id,
        revision_id=document.revision_id,
        sha256=document.file.sha256,
        file_name=document.file.name,
        byte_size=document.file.bytes,
        meta=document.model_dump(mode="json", exclude={"file"}),
    )
    session.add(version)
    session.flush()
    note_change(session, version.id)
    return _new_job(session, version.id, correlation_id), True


def reprocess(
    session: Session,
    files: FileStore,
    document_uuid: uuid.UUID,
    revision_id: int,
    correlation_id: str,
) -> tuple[ProcessingJob, bool]:
    """Read the file of the newest revision again. Returns the job and whether it is new."""
    # Requests for one document take turns from here.
    known = session.scalar(select(Document).where(Document.id == document_uuid).with_for_update())
    version = None
    if known and known.latest_revision_id == revision_id:
        version = session.scalar(
            select(DocumentVersion).where(
                DocumentVersion.document_id == known.id, DocumentVersion.revision_id == revision_id
            )
        )
    if version is None or not files.has(version.sha256):
        # Then the CMS sends it, with its file, and asks again.
        raise Problem(404, "unknown_document", "This revision or its file is not here.")
    job = latest_job(session, version.id)
    if job.status in (JobStatus.QUEUED, JobStatus.PROCESSING):
        return job, False
    return _new_job(session, version.id, correlation_id), True


def remove(session: Session, document_uuid: uuid.UUID, revision_id: int) -> set[str]:
    """Withdraw a document up to a revision. Returns the hashes of its files.

    A newer revision stays, so a request that arrives after the document was
    published again does no harm. An unknown document is remembered too: its
    registration may still be on the way.
    """
    session.execute(
        pg_insert(Document)
        .values(id=document_uuid, access_level="restricted", latest_revision_id=revision_id)
        .on_conflict_do_nothing()
    )
    known = session.scalars(
        select(Document).where(Document.id == document_uuid).with_for_update()
    ).one()
    known.removed_revision_id = max(known.removed_revision_id or 0, revision_id)
    if known.latest_revision_id <= revision_id:
        known.latest_revision_id = revision_id
        known.access_level = "restricted"
        known.owner = None

    old = select(DocumentVersion.id).where(
        DocumentVersion.document_id == known.id, DocumentVersion.revision_id <= revision_id
    )
    # The jobs first. A worker that stores a result locks its job and then needs
    # the version; the other order could block both.
    session.execute(
        delete(ProcessingJob)
        .where(ProcessingJob.version_id.in_(old))
        .execution_options(synchronize_session=False)
    )
    hashes = set(
        session.scalars(
            delete(DocumentVersion)
            .where(DocumentVersion.id.in_(old))
            .returning(DocumentVersion.sha256)
            .execution_options(synchronize_session=False)
        )
    )
    note_removal(session, document_uuid)
    # What people decided about files that no newer revision has.
    kept = select(DocumentVersion.sha256).where(DocumentVersion.document_id == known.id)
    session.execute(
        delete(ObservationReview)
        .where(ObservationReview.document_id == known.id, ObservationReview.sha256.not_in(kept))
        .execution_options(synchronize_session=False)
    )
    return hashes


def _new_job(session: Session, version_id: int, correlation_id: str) -> ProcessingJob:
    job = ProcessingJob(
        version_id=version_id,
        correlation_id=correlation_id,
        # Not when the transaction began: it may have waited for the job before this one.
        created_at=func.clock_timestamp(),
    )
    session.add(job)
    session.flush()
    return job


def latest_job(session: Session, version_id: int) -> ProcessingJob:
    return session.scalars(
        select(ProcessingJob)
        .where(ProcessingJob.version_id == version_id)
        .order_by(ProcessingJob.created_at.desc())
        .limit(1)
    ).one()


def claim(session: Session, job_id: uuid.UUID, lease: timedelta) -> ProcessingJob | None:
    """Start an attempt, unless the job is finished or someone is working on it."""
    now = datetime.now(UTC)
    return session.scalar(
        update(ProcessingJob)
        .where(
            ProcessingJob.id == job_id,
            or_(
                ProcessingJob.status == JobStatus.QUEUED,
                (ProcessingJob.status == JobStatus.PROCESSING) & (ProcessingJob.lease_until < now),
            ),
        )
        .values(
            status=JobStatus.PROCESSING,
            attempts=ProcessingJob.attempts + 1,
            lease_until=now + lease,
            updated_at=now,
        )
        .returning(ProcessingJob)
    )


def complete(
    session: Session, job: ProcessingJob, extraction: Extraction, deadline: float
) -> tuple[int, int]:
    """Store the text and the figures, and finish the job, in one transaction.

    Returns how many of both there are. After the deadline no more figures are looked for.
    """
    # First, so that the row lock keeps other workers away while we write.
    _finish(
        session,
        job,
        status=JobStatus.NEEDS_REVIEW if extraction.needs_review else JobStatus.COMPLETED,
        warnings=extraction.warnings,
        source_format=extraction.source_format,
    )
    # Before its figures, as whoever decides about them does.
    version = session.get_one(
        DocumentVersion, job.version_id, with_for_update={"key_share": True}, populate_existing=True
    )
    session.execute(delete(Section).where(Section.version_id == job.version_id))
    collector = Collector(session, version, doubtful=extraction.needs_review, deadline=deadline)
    count = 0
    for batch in batched(extraction.sections, 10, strict=False):
        ids = session.scalars(
            insert(Section).returning(Section.id, sort_by_parameter_order=True),
            [{"version_id": job.version_id, **asdict(s)} for s in batch],
        ).all()
        for section, section_id in zip(batch, ids, strict=True):
            collector.read(section, section_id)
        count += len(batch)
    collector.finish()
    if collector.warnings:
        session.execute(
            update(ProcessingJob)
            .where(ProcessingJob.id == job.id)
            .values(warnings=[*extraction.warnings, *collector.warnings])
            .execution_options(synchronize_session=False)
        )
    note_change(session, job.version_id)
    return count, collector.count


def retire_if_replaced(session: Session, job: ProcessingJob) -> None:
    """Catch up on what registration left to the worker, once the result is stored."""
    latest = session.execute(
        select(Document.latest_revision_id, DocumentVersion.revision_id)
        .join(DocumentVersion)
        .where(DocumentVersion.id == job.version_id)
        .with_for_update(of=Document)
    ).one_or_none()
    if latest and latest[0] != latest[1]:
        retire(session, job.version_id)


def fail(session: Session, job: ProcessingJob, code: str, detail: str, retryable: bool) -> None:
    _finish(
        session,
        job,
        status=JobStatus.FAILED,
        error_code=code,
        error_detail=detail[:500],
        retryable=retryable,
    )
    # An earlier job may have left some. A failure never comes with text.
    session.execute(delete(Section).where(Section.version_id == job.version_id))
    note_change(session, job.version_id)


def release(session: Session, job: ProcessingJob) -> None:
    """Return a job to the queue after a failure that may pass."""
    _finish(session, job, status=JobStatus.QUEUED)


def _finish(session: Session, job: ProcessingJob, **values: object) -> None:
    done = session.execute(
        update(ProcessingJob)
        .where(
            ProcessingJob.id == job.id,
            ProcessingJob.status == JobStatus.PROCESSING,
            ProcessingJob.attempts == job.attempts,
        )
        .values(lease_until=None, updated_at=datetime.now(UTC), **values)
        .returning(ProcessingJob.id)
        .execution_options(synchronize_session=False)
    ).first()
    if done is None:
        raise LeaseLost(str(job.id))


def take_stale_jobs(session: Session, stale_after: timedelta) -> list[uuid.UUID]:
    """Find jobs whose message or worker disappeared.

    Touches them, so a long backlog is announced once per period and not on
    every sweep.
    """
    now = datetime.now(UTC)
    stale = (
        select(ProcessingJob.id)
        .where(
            ProcessingJob.updated_at < now - stale_after,
            or_(
                ProcessingJob.status == JobStatus.QUEUED,
                (ProcessingJob.status == JobStatus.PROCESSING) & (ProcessingJob.lease_until < now),
            ),
        )
        .order_by(ProcessingJob.updated_at)
        .limit(100)
        .with_for_update(skip_locked=True)
    )
    return list(
        session.scalars(
            update(ProcessingJob)
            .where(ProcessingJob.id.in_(stale))
            .values(updated_at=now)
            .returning(ProcessingJob.id)
            .execution_options(synchronize_session=False)
        )
    )


def backoff_seconds(attempt: int) -> float:
    """10 s, 20 s, 40 s ... up to 5 minutes, spread so that retries do not align."""
    return min(10 * 2.0 ** (attempt - 1), 300) * random.uniform(0.5, 1)  # noqa: S311
