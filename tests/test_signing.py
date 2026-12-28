import json
import time
from pathlib import Path

import pytest
from redis.exceptions import ConnectionError as RedisDown

from nuruiq_engine.config import Settings, get_settings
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
        {"timestamp": int(time.time()) - 900},
        {"timestamp": int(time.time()) + 900},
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
    async def down(*_, **__):
        raise RedisDown

    monkeypatch.setattr(cms.client.app.state.redis, "set", down)
    assert cms.status().status_code == 503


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
