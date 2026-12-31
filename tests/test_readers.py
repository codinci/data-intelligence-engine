"""A pass that the CMS did not sign, or that is too old, opens nothing."""

import json
import time
import uuid
from pathlib import Path

import pytest
from pydantic import SecretStr

from nuruiq_engine.config import get_settings
from nuruiq_engine.problems import Problem
from nuruiq_engine.readers import reader_of
from tests.conftest import READER_SECRET, reader_pass

ME = str(uuid.uuid4())
OTHER_SECRET = b"ffeeddccbbaa99887766554433221100"


def test_matches_the_shared_vector(monkeypatch):
    vector = json.loads((Path(__file__).parent / "fixtures/reader_vector.json").read_text())
    assert vector["secret"].encode() == READER_SECRET
    monkeypatch.setattr(time, "time", lambda: vector["content"]["expires"])
    assert reader_of(vector["pass"]).model_dump(mode="json") == vector["content"]
    monkeypatch.setattr(time, "time", lambda: vector["content"]["expires"] + 1)
    with pytest.raises(Problem):
        reader_of(vector["pass"])


def changed(given: str) -> str:
    """The rights of one pass with the signature of another."""
    return reader_pass(ME, "all").partition(".")[0] + "." + given.partition(".")[2]


@pytest.mark.parametrize("path", ["/v1/search", "/v1/observations/search"])
@pytest.mark.parametrize(
    "given",
    [
        "",
        ".",
        "x.y",
        "é.é",
        reader_pass(ME, "all", secret=OTHER_SECRET),
        # What the portal has itself.
        reader_pass(ME, "all", secret=b"fedcba9876543210fedcba9876543210"),
        reader_pass(ME, "all", secret=b""),
        changed(reader_pass(ME, "own")),
        reader_pass(ME, expires=int(time.time()) - 1),
        reader_pass(ME, "everything"),
        reader_pass("me"),
        reader_pass(ME, more="1"),
        reader_pass(ME, expires="never"),
    ],
)
def test_a_bad_pass_is_refused(portal, path, given):
    answer = portal.request("POST", path, json.dumps({"reader": given}).encode())
    assert answer.status_code == 403
    assert answer.json()["type"].endswith("invalid_reader")


def test_the_key_can_be_replaced(portal, monkeypatch):
    def status(secret: bytes) -> int:
        body = json.dumps({"reader": reader_pass(ME, secret=secret)}).encode()
        return portal.request("POST", "/v1/observations/search", body).status_code

    def use(keys: str) -> None:
        monkeypatch.setattr(get_settings(), "reader_keys", SecretStr(keys))

    use(f"new:{OTHER_SECRET.decode()}, old:{READER_SECRET.decode()}")
    assert (status(READER_SECRET), status(OTHER_SECRET)) == (200, 200)
    use(f"new:{OTHER_SECRET.decode()}")
    assert (status(READER_SECRET), status(OTHER_SECRET)) == (403, 200)
    use("")
    assert (status(READER_SECRET), status(OTHER_SECRET), status(b"")) == (403, 403, 403)


def test_a_pass_opens_nothing_for_others(cms):
    body = json.dumps({"reader": reader_pass(ME, "all")}).encode()
    assert cms.request("POST", "/v1/search", body).status_code == 401
