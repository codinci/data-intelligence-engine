"""Who asks, and what they may read.

The CMS decides that, and signs it for a few minutes. The portal only passes it on: with its own
key alone, it gets nothing but public documents.
"""

import base64
import binascii
import hashlib
import hmac
import time
import uuid
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from sqlalchemy import ColumnElement, or_, true

from nuruiq_engine.config import get_settings
from nuruiq_engine.models import Document
from nuruiq_engine.problems import Problem

# So that this signature can never pass for one of another kind.
PURPOSE = b"nuruiq-reader-1\n"
Pass = Annotated[str, StringConstraints(max_length=1000)]


class Reader(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    # The UUID of the user in the CMS. Not strict, because JSON has no UUIDs.
    reader: Annotated[uuid.UUID, Field(strict=False)]
    # Which of the restricted documents.
    restricted: Literal["own", "all"]
    # Unix seconds.
    expires: int


def reader_of(given: str | None) -> Reader | None:
    """Who a pass belongs to. Without one, it is a visitor."""
    if given is None:
        return None
    content, _, mac = given.partition(".")
    signed = PURPOSE + content.encode()
    keys = get_settings().reader_secrets()
    # Not any(): all of them take the same time.
    matches = [
        hmac.compare_digest(hmac.new(key, signed, hashlib.sha256).hexdigest().encode(),
                            mac.encode())
        for key in keys
    ]  # fmt: skip
    if True not in matches:
        raise _refused()
    try:
        padded = content + "=" * (-len(content) % 4)
        reader = Reader.model_validate_json(base64.b64decode(padded, b"-_", validate=True))
    except (binascii.Error, ValidationError) as error:
        raise _refused() from error
    if reader.expires < time.time():
        raise _refused()
    return reader


def _refused() -> Problem:
    # Not an answer with less in it: nobody would know why something is missing.
    return Problem(403, "invalid_reader", "The pass of the reader is not valid any more.")


def may_read(reader: Reader | None) -> ColumnElement[bool]:
    """For a query of the database that has the document."""
    if reader and reader.restricted == "all":
        return true()
    public = Document.access_level == "public"
    return or_(public, Document.owner == reader.reader) if reader else public


def may_find(reader: Reader | None) -> list[dict[str, Any]]:
    """The same for the search index."""
    if reader and reader.restricted == "all":
        return []
    public: dict[str, Any] = {"term": {"access_level": "public"}}
    if not reader:
        return [public]
    own = {"term": {"owner": str(reader.reader)}}
    return [{"bool": {"should": [public, own], "minimum_should_match": 1}}]
