"""Withdrawn documents leave nothing behind and do not come back."""

import hashlib
import io
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import func, select, text

from nuruiq_engine import jobs, worker
from nuruiq_engine.config import get_settings
from nuruiq_engine.db import session_factory
from nuruiq_engine.extraction import Extraction
from nuruiq_engine.files import FileStore
from nuruiq_engine.models import Document, DocumentVersion, ProcessingJob, Section
from nuruiq_engine.schemas import DocumentIn
from tests.conftest import CSV, Cms

OTHER = b"a,b\n1,2\n"


def file_of(content: bytes) -> Path:
    return FileStore(get_settings().files_path).path(hashlib.sha256(content).hexdigest())


def wait_until_blocked() -> None:
    """Until some other transaction waits for a lock."""
    waiting = text("SELECT count(*) FROM pg_locks WHERE NOT granted")
    for _ in range(100):
        with session_factory()() as s:
            if s.scalar(waiting):
                return
        time.sleep(0.05)
    pytest.fail("Nothing waited for a lock.")


def rows(session, *models) -> list[int]:
    return [session.scalar(select(func.count()).select_from(model)) for model in models]


def test_removal_deletes_everything_but_the_marker(cms, session):
    worker.process(cms.send().json()["job_id"])
    assert file_of(CSV).exists()
    assert rows(session, DocumentVersion, ProcessingJob, Section) == [1, 1, 1]
    session.rollback()

    response = cms.remove()
    assert (response.status_code, response.content) == (204, b"")
    assert rows(session, DocumentVersion, ProcessingJob, Section) == [0, 0, 0]
    assert not file_of(CSV).exists()
    assert cms.status().status_code == 404
    document = session.scalars(select(Document)).one()
    assert (document.removed_revision_id, document.access_level) == (1, "restricted")
    # A repeat is not an error, because the CMS may not have seen the answer.
    assert cms.remove().status_code == 204


@pytest.mark.parametrize("known", [True, False])
def test_late_registration_does_not_bring_it_back(cms, session, known):
    if known:
        cms.send(revision_id=4)
    assert cms.remove(5).status_code == 204
    for revision in (4, 5):
        late = cms.send(revision_id=revision)
        assert late.status_code == 409
        assert late.json()["type"] == "urn:nuruiq:problem:revision_removed"
    assert rows(session, DocumentVersion) == [0]
    assert not file_of(CSV).exists()


def test_document_can_be_published_again(cms, session):
    cms.send(revision_id=1)
    cms.remove(2)
    again = cms.send(revision_id=3)
    assert again.status_code == 202
    worker.process(again.json()["job_id"])
    assert cms.status().json()["status"] == "completed"
    assert session.scalars(select(Document)).one().access_level == "public"


def test_late_removal_spares_the_newer_revision(cms, session):
    cms.send(revision_id=1)
    cms.send(OTHER, revision_id=3)
    assert cms.remove(2).status_code == 204
    assert session.scalars(select(DocumentVersion.revision_id)).all() == [3]
    document = session.scalars(select(Document)).one()
    assert (document.latest_revision_id, document.access_level) == (3, "public")
    assert file_of(OTHER).exists()
    assert not file_of(CSV).exists()
    # An even later one does not lower the mark.
    cms.remove(1)
    session.expire_all()
    assert session.scalars(select(Document)).one().removed_revision_id == 2


def test_file_stays_while_another_document_needs_it(cms):
    other = Cms(cms.client)
    cms.send()
    other.send()
    cms.remove()
    assert file_of(CSV).exists()
    other.remove()
    assert not file_of(CSV).exists()


def test_removal_during_processing(cms, session, queued, monkeypatch):
    job_id = cms.send().json()["job_id"]
    original = worker.extract

    def interrupted(*args):
        cms.remove()
        return original(*args)

    monkeypatch.setattr(worker, "extract", interrupted)
    worker.process(job_id)
    # A message that is still in the queue finds nothing to do.
    worker.process(job_id)
    assert rows(session, ProcessingJob, Section) == [0, 0]
    assert len(queued) == 1


def test_removal_waits_for_a_result_that_is_being_stored(cms, session):
    cms.send()
    job_id = session.scalar(select(ProcessingJob.id))
    session.rollback()
    with session_factory().begin() as s:
        job = jobs.claim(s, job_id, timedelta(seconds=60))
    with ThreadPoolExecutor(1) as pool:
        with session_factory().begin() as s:
            jobs.complete(s, job, Extraction(iter([]), {}), deadline=0)
            removal = pool.submit(cms.remove)
            wait_until_blocked()
            # Needs the version that the removal is waiting to delete.
            s.add(Section(version_id=job.version_id, ordinal=1, page=1, content="x"))
            s.flush()
        assert removal.result(10).status_code == 204
    assert rows(session, DocumentVersion, Section) == [0, 0]


def test_file_is_not_deleted_while_another_document_arrives(cms, session):
    """The other version is not visible yet when the removal looks for it."""
    cms.send()
    other = Cms(cms.client)
    document = DocumentIn.model_validate(other.metadata())
    files = FileStore(get_settings().files_path)
    with ThreadPoolExecutor(1) as pool:
        with files.receive(io.BytesIO(CSV)) as incoming, session_factory().begin() as s:
            jobs.register(s, document, "test")
            files.keep(s, incoming)
            removal = pool.submit(cms.remove)
            wait_until_blocked()
        assert removal.result(10).status_code == 204
    assert session.scalars(select(DocumentVersion.document_id)).all() == [document.document_uuid]
    assert file_of(CSV).exists()


def test_simultaneous_removals_and_registrations(cms):
    with ThreadPoolExecutor(8) as pool:
        for _ in range(15):
            old, new = Cms(cms.client), Cms(cms.client)
            assert old.send().status_code == 202
            removal, registration = pool.submit(old.remove), pool.submit(new.send)
            assert (removal.result().status_code, registration.result().status_code) == (204, 202)
            assert new.status().status_code == 200
            assert file_of(CSV).exists()
            assert new.remove().status_code == 204
            assert not file_of(CSV).exists()


def test_file_of_a_refused_request_is_not_kept(cms):
    cms.send(OTHER, revision_id=2)
    content = f"late,{uuid.uuid4()}\n".encode()
    assert cms.send(content, revision_id=1).status_code == 409
    assert not file_of(content).exists()
    assert list(get_settings().files_path.glob("incoming-*")) == []


def test_hourly_task_deletes_only_what_nobody_needs(cms):
    cms.send()
    files = FileStore(get_settings().files_path)
    orphan = file_of(OTHER)
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_bytes(OTHER)
    recent, abandoned = files.root / "incoming-recent", files.root / "incoming-abandoned"
    for path in (recent, abandoned):
        path.write_bytes(b"")
    os.utime(abandoned, (0, 0))

    worker.discard_files()
    assert file_of(CSV).exists()
    assert not orphan.exists()
    assert (recent.exists(), abandoned.exists()) == (True, False)


def test_hourly_task_survives_single_failures(cms, monkeypatch):
    files = FileStore(get_settings().files_path)
    orphans = [file_of(content) for content in (OTHER, b"second", b"third")]
    for path in orphans:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
    # An upload that is finished between listing and looking.
    (files.root / "incoming-gone").symlink_to(files.root / "nowhere")
    # The first file that is tried cannot be deleted, whichever it is.
    failures = iter([OSError("busy")])
    original = FileStore.discard_unused

    def once_broken(self, session, sha256):
        if error := next(failures, None):
            raise error
        return original(self, session, sha256)

    monkeypatch.setattr(FileStore, "discard_unused", once_broken)
    worker.discard_files()
    assert sorted(path.exists() for path in orphans) == [False, False, True]
    worker.discard_files()
    assert not any(path.exists() for path in orphans)


def test_hourly_task_starts_elsewhere_each_time(cms):
    """Otherwise it never gets to the end of a store that is too large for one run."""
    cms.send()
    cms.send(OTHER, revision_id=2)
    files = FileStore(get_settings().files_path)
    first = {next(files.stored()) for _ in range(100)}
    assert first == {file_of(CSV).name, file_of(OTHER).name}


def test_hourly_task_survives_unreadable_directories(cms):
    root = get_settings().files_path
    orphan = file_of(OTHER)
    orphan.parent.mkdir(parents=True)
    orphan.write_bytes(OTHER)
    # Listing a file fails, like listing a directory without permission.
    (root / "xx").write_bytes(b"")
    (root / "yy").mkdir(mode=0)
    # The order is random, so make sure that the broken ones come first once.
    for _ in range(20):
        worker.discard_files()
        assert not orphan.exists()
        orphan.write_bytes(OTHER)


def test_hourly_task_may_run_out_of_time(monkeypatch, caplog):
    def endless(_):
        raise SoftTimeLimitExceeded

    monkeypatch.setattr(FileStore, "stored", endless)
    worker.discard_files()
    assert "Not all files were checked" in caplog.text


def test_removal_succeeds_when_the_file_cannot_be_deleted(cms, session, monkeypatch):
    cms.send()

    def broken(*_):
        raise OSError("read-only")

    with monkeypatch.context() as patch:
        patch.setattr(FileStore, "discard_unused", broken)
        assert cms.remove().status_code == 204
    assert file_of(CSV).exists()
    worker.discard_files()
    assert not file_of(CSV).exists()


def test_receiving_checks_before_keeping(tmp_path):
    files = FileStore(tmp_path)
    with files.receive(io.BytesIO(CSV)) as incoming:
        assert incoming.path.read_bytes() == CSV
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("revision", ["0", "-1", "x", str(2**63)])
def test_invalid_removal_is_refused(cms, session, revision):
    cms.send()
    path = f"/v1/documents/{cms.document_uuid}/revisions/{revision}"
    assert cms.request("DELETE", path).status_code == 422
    assert rows(session, DocumentVersion) == [1]


def test_unsigned_removal_is_refused(cms, session):
    cms.send()
    path = f"/v1/documents/{cms.document_uuid}/revisions/1"
    assert cms.client.delete(path).status_code == 401
    # A signature for another revision does not fit.
    other = f"/v1/documents/{cms.document_uuid}/revisions/2"
    assert cms.request("DELETE", path, url=other).status_code == 401
    assert rows(session, DocumentVersion) == [1]
