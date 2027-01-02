import json
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
import redis
from sqlalchemy import func, select, update
from sqlalchemy.exc import OperationalError

from nuruiq_engine import signing, worker
from nuruiq_engine.config import Settings, get_settings
from nuruiq_engine.db import session_factory
from nuruiq_engine.models import UsedNonce
from nuruiq_engine.signing import signature


def test_matches_the_shared_vector():
    """The CMS repository tests its signer against the same file."""
    vector = json.loads((Path(__file__).parent / "fixtures/signature_vector.json").read_text())
    expected = vector.pop("signature")
    assert signature(vector.pop("secret").encode(), **vector) == expected


def test_valid_signature_passes(cms):
    assert cms.status().status_code == 404


@pytest.mark.parametrize(
    "overrides",
    [
        {"headers": {"X-Nuruiq-Signature": "0" * 64}},
        {"headers": {"X-Nuruiq-Signature": ""}},
        {"headers": {"X-Nuruiq-Key-Id": "unknown"}},
        {"headers": {"X-Nuruiq-Nonce": "short"}},
        {"headers": {"X-Nuruiq-Nonce": "0" * 32}},
        # A day, as the time is taken before the first test, and they can take minutes.
        {"timestamp": int(time.time()) - 86_400},
        {"timestamp": int(time.time()) + 86_400},
        {"url": "/v1/documents/00000000-0000-0000-0000-000000000000/status"},
        {"url": "/v1/documents/7f1c0000-0000-0000-0000-000000000000/status?x=1"},
        {"sent": b"another body"},
    ],
)
def test_tampering_is_rejected(cms, overrides):
    path = "/v1/documents/7f1c0000-0000-0000-0000-000000000000/status"
    response = cms.request("GET", path, **overrides)
    assert response.status_code == 401
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["type"] == "urn:nuruiq:problem:invalid_signature"


def test_unsigned_request_is_rejected(cms):
    assert cms.client.post("/v1/documents").status_code == 401


def test_replay_is_rejected(cms):
    path = f"/v1/documents/{cms.document_uuid}/status"
    assert cms.request("GET", path, nonce="a" * 32).status_code == 404
    assert cms.request("GET", path, nonce="a" * 32).status_code == 401


def test_refuses_when_replays_cannot_be_detected(cms, monkeypatch):
    def down(*_):
        raise OperationalError("", {}, Exception())

    monkeypatch.setattr(signing, "use_nonce", down)
    assert cms.status().status_code == 503


def test_nonces_survive_everything_but_their_expiry(cms, session):
    path = f"/v1/documents/{cms.document_uuid}/status"
    cms.request("GET", path, nonce="a" * 32)
    # Nothing in Redis takes part, so losing it changes nothing.
    redis.Redis.from_url(get_settings().redis_url).flushall()
    worker.sweep()
    assert cms.request("GET", path, nonce="a" * 32).status_code == 401

    ttl = session.scalar(select(UsedNonce.expires_at)) - datetime.now(UTC)
    # A timestamp may lie this far ahead, and is then valid for as long again.
    assert ttl.total_seconds() > 2 * get_settings().signature_tolerance_seconds
    with session_factory().begin() as s:
        s.execute(update(UsedNonce).values(expires_at=datetime.now(UTC)))
    worker.sweep()
    assert session.scalar(select(func.count()).select_from(UsedNonce)) == 0


def test_oversized_body_is_refused(cms, monkeypatch):
    monkeypatch.setattr(get_settings(), "max_body_bytes", 10)
    assert cms.send().status_code == 413


def test_two_keys_allow_rotation():
    settings = Settings(
        database_url="x", redis_url="x", ingestion_keys=f"old:{'a' * 32},new:{'b' * 32}"
    )
    assert settings.key("old") == b"a" * 32
    assert settings.key("new") == b"b" * 32
    assert settings.key("") is None


def test_short_secret_is_refused():
    with pytest.raises(ValueError, match="32 characters"):
        Settings(database_url="x", redis_url="x", ingestion_keys="k:short")
