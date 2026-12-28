from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import func, select, update

from nuruiq_engine import worker
from nuruiq_engine.db import session_factory
from nuruiq_engine.models import Document, DocumentVersion, ProcessingJob
from tests.conftest import CSV


def count(session, model) -> int:
    return session.scalar(select(func.count()).select_from(model))


def test_registers_a_document(cms, queued, session):
    response = cms.send()
    assert response.status_code == 202
    body = response.json()
    assert (body["status"], body["revision_id"]) == ("queued", 1)
    assert queued == [(body["job_id"], 0)]
    assert cms.status().json() == body

    version = session.scalars(select(DocumentVersion)).one()
    assert version.byte_size == len(CSV)
    assert version.meta["title"] == "A dataset"


def test_sending_twice_creates_one_job(cms, queued, session):
    first, second = cms.send(), cms.send()
    assert (first.status_code, second.status_code) == (202, 200)
    assert first.json()["job_id"] == second.json()["job_id"]
    assert len(queued) == 1
    assert count(session, ProcessingJob) == 1


def test_simultaneous_sends_create_one_job(cms, session):
    with ThreadPoolExecutor(8) as pool:
        codes = sorted(r.status_code for r in pool.map(lambda _: cms.send(), range(8)))
    assert codes == [200] * 7 + [202]
    assert count(session, ProcessingJob) == 1


def test_older_revision_cannot_replace_a_newer_one(cms, session):
    assert cms.send(revision_id=5, access_level="restricted").status_code == 202
    late = cms.send(revision_id=4, access_level="public")
    assert late.status_code == 409
    assert late.json()["type"] == "urn:nuruiq:problem:revision_outdated"
    document = session.scalars(select(Document)).one()
    assert (document.latest_revision_id, document.access_level) == (5, "restricted")


def test_repeated_old_revision_is_refused(cms, session, queued):
    cms.send(revision_id=1, access_level="public")
    # Even a failure that may pass is not worth repeating for an old revision.
    with session_factory().begin() as s:
        s.execute(update(ProcessingJob).values(status="failed", retryable=True))
    cms.send(revision_id=2, access_level="restricted")
    assert cms.send(revision_id=1, access_level="public").status_code == 409
    assert len(queued) == 2
    assert session.scalars(select(Document)).one().access_level == "restricted"


def test_one_revision_cannot_have_two_files(cms):
    cms.send()
    assert cms.send(b"other,file\n1,2\n").json()["type"].endswith("revision_conflict")


@pytest.mark.parametrize("level", ["restricted", "Public", "", None, 1])
def test_unclear_access_level_means_restricted(cms, session, level):
    assert cms.send(access_level=level).status_code == 202
    assert session.scalars(select(Document)).one().access_level == "restricted"


def test_missing_access_level_means_restricted(cms, session):
    metadata = cms.metadata()
    del metadata["access_level"]
    assert cms.send(metadata=metadata).status_code == 202
    assert session.scalars(select(Document)).one().access_level == "restricted"


@pytest.mark.parametrize(
    "changes",
    [
        {"schema_version": 2},
        {"document_uuid": "not-a-uuid"},
        {"revision_id": 0},
        {"title": "with a \0 character"},
        {"file": {"name": "x.csv", "sha256": "0" * 64, "bytes": len(CSV)}},
    ],
)
def test_invalid_metadata_is_refused(cms, session, changes):
    response = cms.send(**changes)
    assert response.status_code == 422
    assert "with a" not in response.text
    assert count(session, Document) == 0


def test_malformed_multipart_is_refused(cms):
    headers = {"Content-Type": "multipart/form-data; boundary=b"}
    response = cms.request("POST", "/v1/documents", b"nonsense", headers=headers)
    assert response.status_code in (400, 422)


def test_registration_survives_a_broken_queue(cms, monkeypatch):
    def broken(**_):
        raise ConnectionError

    monkeypatch.setattr(worker.process, "apply_async", broken)
    assert cms.send().status_code == 202
    assert cms.status().json()["status"] == "queued"


def test_correlation_id_is_kept_only_when_harmless(cms, session):
    given = {"X-Correlation-ID": "abcdef0123456789"}
    assert (
        cms.client.get("/health", headers=given).headers["x-correlation-id"]
        == given["X-Correlation-ID"]
    )
    bad = {"X-Correlation-ID": "evil value {}"}
    assert cms.client.get("/health", headers=bad).headers["x-correlation-id"] != "evil value {}"


def test_health(cms):
    assert cms.client.get("/health").json() == {"status": "ok"}
