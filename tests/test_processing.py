import shutil
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import func, select, update

from nuruiq_engine import jobs, worker
from nuruiq_engine.config import get_settings
from nuruiq_engine.db import session_factory
from nuruiq_engine.extraction import Extraction, ExtractionError
from nuruiq_engine.models import ProcessingJob, Section
from tests.conftest import CSV

LEASE = timedelta(seconds=60)


def change_job(**values) -> None:
    with session_factory().begin() as s:
        s.execute(update(ProcessingJob).values(**values))


def fail_with(monkeypatch, error: Exception) -> None:
    def broken(*_):
        raise error

    monkeypatch.setattr(worker, "extract", broken)


def test_stores_the_text_with_its_source(cms, session):
    job_id = cms.send().json()["job_id"]
    worker.process(job_id)

    status = cms.status().json()
    assert (status["status"], status["attempts"]) == ("completed", 1)
    section = session.scalars(select(Section)).one()
    assert section.content == CSV.decode()
    assert (section.row_start, section.row_end) == (1, 3)


def test_doubtful_reading_waits_for_a_person(cms, session):
    worker.process(cms.send(b"1,50;2,50\n3,50;4,50\n").json()["job_id"])
    status = cms.status().json()
    assert (status["status"], status["warnings"]) == ("needs_review", ["delimiter_ambiguous"])
    job = session.scalars(select(ProcessingJob)).one()
    assert job.source_format == {
        "encoding": "utf-8",
        "delimiter": ";",
        "columns": ["1,50", "2,50"],
    }


def test_repeated_message_does_nothing(cms, session):
    job_id = cms.send().json()["job_id"]
    worker.process(job_id)
    worker.process(job_id)
    assert cms.status().json()["attempts"] == 1
    assert session.scalar(select(func.count()).select_from(Section)) == 1


def test_bad_file_fails_without_retry(cms, queued):
    job_id = cms.send(b"%PDF-1.7 pretending").json()["job_id"]
    worker.process(job_id)
    status = cms.status().json()
    assert (status["status"], status["error_code"], status["retryable"]) == (
        "failed",
        "content_mismatch",
        False,
    )
    assert len(queued) == 1
    # Sending the same file again cannot help, so no new job starts.
    assert cms.send(b"%PDF-1.7 pretending").status_code == 200


def test_error_halfway_leaves_no_partial_text(cms, session, monkeypatch):
    monkeypatch.setattr("nuruiq_engine.extraction.ROWS_PER_SECTION", 1)
    rows = b"a,b\n" + b"1,2\n" * 200 + b'3,"never closed\n'
    worker.process(cms.send(rows).json()["job_id"])
    assert cms.status().json()["error_code"] == "malformed_file"
    assert session.scalar(select(func.count()).select_from(Section)) == 0


def test_passing_problem_is_retried_with_growing_delay(cms, queued, monkeypatch):
    fail_with(monkeypatch, OSError("disk"))
    job_id = cms.send().json()["job_id"]
    limit = get_settings().max_attempts
    for _ in range(limit):
        worker.process(job_id)
    status = cms.status().json()
    assert (status["status"], status["error_code"], status["attempts"], status["retryable"]) == (
        "failed",
        "internal_error",
        limit,
        True,
    )
    assert "disk" not in status["error_detail"]
    delays = [delay for _, delay in queued[1:]]
    assert len(delays) == limit - 1
    assert all(5 * 2**n <= delay <= 10 * 2**n for n, delay in enumerate(delays))


def test_sending_again_restarts_a_job_that_may_pass(cms, monkeypatch):
    with monkeypatch.context() as patch:
        fail_with(patch, SoftTimeLimitExceeded())
        first = cms.send().json()["job_id"]
        worker.process(first)
    assert cms.status().json()["error_code"] == "timeout"

    again = cms.send()
    assert again.status_code == 202
    assert again.json()["job_id"] != first
    worker.process(again.json()["job_id"])
    assert cms.status().json()["status"] == "completed"


def test_only_one_worker_gets_a_job(cms, session):
    cms.send()
    job_id = session.scalar(select(ProcessingJob.id))
    with session_factory().begin() as s:
        assert jobs.claim(s, job_id, LEASE) is not None
    with session_factory().begin() as s:
        assert jobs.claim(s, job_id, LEASE) is None


def test_result_of_a_replaced_worker_is_dropped(cms, session):
    cms.send()
    job_id = session.scalar(select(ProcessingJob.id))
    with session_factory().begin() as s:
        slow = jobs.claim(s, job_id, LEASE)
    change_job(lease_until=datetime.now(UTC) - LEASE)
    with session_factory().begin() as s:
        assert jobs.claim(s, job_id, LEASE) is not None

    with pytest.raises(jobs.LeaseLost), session_factory().begin() as s:
        jobs.complete(s, slow, Extraction(iter([]), {}))
    assert cms.status().json()["status"] == "processing"


def test_sweeper_announces_lost_jobs_once_per_period(cms, queued):
    job_id = cms.send().json()["job_id"]
    queued.clear()
    worker.sweep()
    assert queued == []

    old = datetime.now(UTC) - timedelta(hours=1)
    change_job(updated_at=old)
    worker.sweep()
    worker.sweep()
    assert queued == [(job_id, 0)]

    # A worker that still holds its lease is left alone.
    change_job(status="processing", updated_at=old, lease_until=datetime.now(UTC) + LEASE)
    worker.sweep()
    assert len(queued) == 1
    change_job(updated_at=old, lease_until=old)
    worker.sweep()
    assert len(queued) == 2


def test_job_that_keeps_killing_workers_is_given_up(cms):
    job_id = cms.send().json()["job_id"]
    change_job(attempts=get_settings().max_attempts)
    worker.process(job_id)
    assert cms.status().json()["error_code"] == "worker_lost"


def test_reading_a_document_again(cms, queued, session, monkeypatch):
    first = cms.send().json()["job_id"]
    # Nothing to do while it is under way.
    assert (cms.reprocess().status_code, cms.reprocess().json()["job_id"]) == (200, first)
    worker.process(first)

    response = cms.reprocess()
    second = response.json()["job_id"]
    assert (response.status_code, response.json()["status"]) == (202, "queued")
    assert second != first
    assert [job_id for job_id, _ in queued] == [first, second]
    assert cms.status().json() == response.json()
    monkeypatch.setattr("nuruiq_engine.extraction.ROWS_PER_SECTION", 1)
    worker.process(second)
    assert cms.status().json()["status"] == "completed"
    # The new text replaces the old one.
    assert session.scalar(select(func.count()).select_from(Section)) == 3


def test_a_failure_leaves_no_old_text(cms, session, monkeypatch):
    worker.process(cms.send().json()["job_id"])
    fail_with(monkeypatch, ExtractionError("malformed_file", "Not any more."))
    worker.process(cms.reprocess().json()["job_id"])
    assert cms.status().json()["status"] == "failed"
    assert session.scalar(select(func.count()).select_from(Section)) == 0
    # That may be repeated as well, unlike sending the same file again.
    assert cms.send().status_code == 200
    assert cms.reprocess().status_code == 202


def test_only_the_newest_revision_is_read_again(cms):
    assert cms.reprocess().status_code == 404
    worker.process(cms.send(revision_id=1).json()["job_id"])
    worker.process(cms.send(revision_id=2).json()["job_id"])
    assert [cms.reprocess(n).status_code for n in (1, 2, 3)] == [404, 202, 404]
    cms.remove(2)
    assert cms.reprocess(2).json()["type"] == "urn:nuruiq:problem:unknown_document"


def test_a_lost_file_is_sent_again(cms, session):
    worker.process(cms.send().json()["job_id"])
    shutil.rmtree(get_settings().files_path)
    # The text stays until there is a new one.
    assert cms.reprocess().json()["type"] == "urn:nuruiq:problem:unknown_document"
    assert session.scalar(select(func.count()).select_from(Section)) == 1
    response = cms.send()
    assert response.status_code == 202
    assert cms.send().json()["job_id"] == response.json()["job_id"]
    worker.process(response.json()["job_id"])
    assert cms.status().json()["status"] == "completed"
    assert [cms.send().status_code, cms.reprocess().status_code] == [200, 202]


def test_simultaneous_requests_start_one_job(cms, session):
    worker.process(cms.send().json()["job_id"])
    with ThreadPoolExecutor(8) as pool:
        codes = sorted(r.status_code for r in pool.map(lambda _: cms.reprocess(), range(8)))
    assert codes == [200] * 7 + [202]
    assert session.scalar(select(func.count()).select_from(ProcessingJob)) == 2
