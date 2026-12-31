"""Tests use a real PostgreSQL and Redis; only the queue is replaced."""

import base64
import hashlib
import hmac
import json
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import text

from nuruiq_engine import worker
from nuruiq_engine.api import app
from nuruiq_engine.config import get_settings
from nuruiq_engine.db import session_factory
from nuruiq_engine.signing import signature

CSV = b"country,year,value\nA,2020,1.5\nB,2021,\n"


@pytest.fixture(autouse=True)
def clean_stores(tmp_path, monkeypatch):
    # The tests erase everything, so refuse any database that is not for tests.
    assert get_settings().database_url.endswith("_test")
    with session_factory().begin() as session:
        session.execute(
            text("TRUNCATE document, used_nonce, search_change RESTART IDENTITY CASCADE")
        )
    # Not the files of other tests either. The worker shares this object.
    monkeypatch.setattr(get_settings(), "files_path", tmp_path / "files")


@pytest.fixture
def session():
    with session_factory()() as s:
        yield s


@pytest.fixture
def queued(monkeypatch) -> list[tuple[str, float]]:
    """Messages that would have gone to the workers."""
    messages: list[tuple[str, float]] = []

    def record(args: tuple[str], countdown: float = 0, **_: Any) -> None:
        messages.append((args[0], countdown))

    monkeypatch.setattr(worker.process, "apply_async", record)
    monkeypatch.setattr(worker.update_index, "apply_async", lambda **_: None)
    return messages


@dataclass
class Cms:
    """Sends requests in the way the CMS does."""

    client: TestClient
    key_id: str = "test"
    secret: bytes = b"0123456789abcdef0123456789abcdef"
    document_uuid: str = field(default_factory=lambda: str(uuid.uuid4()))

    def request(self, method: str, path: str, body: bytes = b"", **overrides: Any) -> Response:
        timestamp = str(overrides.get("timestamp", int(time.time())))
        nonce = overrides.get("nonce", os.urandom(16).hex())
        digest = hashlib.sha256(body).hexdigest()
        headers = {
            "X-Nuruiq-Key-Id": self.key_id,
            "X-Nuruiq-Timestamp": timestamp,
            "X-Nuruiq-Nonce": nonce,
            "X-Nuruiq-Content-SHA256": digest,
            "X-Nuruiq-Signature": signature(
                self.secret, method, path, self.key_id, timestamp, nonce, digest
            ),
        } | overrides.get("headers", {})
        return self.client.request(
            method, overrides.get("url", path), content=overrides.get("sent", body), headers=headers
        )

    def metadata(self, content: bytes = CSV, **changes: Any) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "document_uuid": self.document_uuid,
            "revision_id": 1,
            "bundle": "dataset",
            "title": "A dataset",
            "access_level": "public",
            "file": {
                "name": "data.csv",
                "sha256": hashlib.sha256(content).hexdigest(),
                "bytes": len(content),
            },
        } | changes

    def send(self, content: bytes = CSV, metadata: Any = None, **changes: Any) -> Response:
        meta = json.dumps(metadata or self.metadata(content, **changes)).encode()
        part = b'--b\r\nContent-Disposition: form-data; name="'
        body = (
            part + b'metadata"\r\n\r\n' + meta + b"\r\n"
            + part + b'file"; filename="x"\r\nContent-Type: application/octet-stream\r\n\r\n'
            + content + b"\r\n--b--\r\n"
        )  # fmt: skip
        return self.request(
            "POST",
            "/v1/documents",
            body,
            headers={"Content-Type": "multipart/form-data; boundary=b"},
        )

    def remove(self, revision_id: int = 1) -> Response:
        return self.request("DELETE", f"/v1/documents/{self.document_uuid}/revisions/{revision_id}")

    def reprocess(self, revision_id: int = 1) -> Response:
        path = f"/v1/documents/{self.document_uuid}/revisions/{revision_id}/reprocess"
        return self.request("POST", path)

    def status(self) -> Response:
        return self.request("GET", f"/v1/documents/{self.document_uuid}/status")


@pytest.fixture
def cms(queued):
    with TestClient(app) as client:
        yield Cms(client)


@pytest.fixture
def portal(cms):
    return Cms(cms.client, key_id="portal", secret=b"fedcba9876543210fedcba9876543210")


READER_SECRET = b"00112233445566778899aabbccddeeff"


def reader_pass(
    reader: str, restricted: str = "own", *, secret: bytes = READER_SECRET, **changes: Any
) -> str:
    """What the CMS gives the portal for somebody who signed in."""
    known = {"reader": reader, "restricted": restricted, "expires": int(time.time()) + 60}
    content = base64.urlsafe_b64encode(json.dumps(known | changes).encode()).rstrip(b"=")
    mac = hmac.new(secret, b"nuruiq-reader-1\n" + content, hashlib.sha256).hexdigest()
    return f"{content.decode()}.{mac}"
