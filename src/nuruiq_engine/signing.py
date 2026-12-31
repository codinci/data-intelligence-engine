"""Verification of signed requests from the CMS and the portal.

Checks run from cheap to expensive. The signature covers the declared hash of
the body, so a caller without a key is rejected before any body is read.
"""

import hashlib
import hmac
import re
import tempfile
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import IO, Annotated

from fastapi import Depends, Request
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from nuruiq_engine.config import Settings, get_settings
from nuruiq_engine.db import session_factory
from nuruiq_engine.models import UsedNonce
from nuruiq_engine.problems import Problem

HEX_64 = re.compile(r"[0-9a-f]{64}")
HEX_32 = re.compile(r"[0-9a-f]{32}")
SPOOL_BYTES = 1024 * 1024


def signature(secret: bytes, method: str, path: str, key_id: str, timestamp: str, nonce: str,
              content_sha256: str) -> str:  # fmt: skip
    message = "\n".join([method, path, key_id, timestamp, nonce, content_sha256])
    return hmac.new(secret, message.encode(), hashlib.sha256).hexdigest()


def _unauthorised(detail: str) -> Problem:
    return Problem(401, "invalid_signature", detail)


def check_headers(
    request: Request, settings: Settings, now: float, *, portal: bool = False
) -> tuple[str, str]:
    """Verify the signature. Returns the nonce and the declared body hash."""
    h = request.headers
    key_id = h.get("x-nuruiq-key-id", "")
    timestamp = h.get("x-nuruiq-timestamp", "")
    nonce = h.get("x-nuruiq-nonce", "")
    declared = h.get("x-nuruiq-content-sha256", "")
    given = h.get("x-nuruiq-signature", "")
    if not (
        re.fullmatch(r"[0-9]{1,12}", timestamp)
        and HEX_32.fullmatch(nonce)
        and HEX_64.fullmatch(declared)
        and HEX_64.fullmatch(given)
    ):
        raise _unauthorised("Signature headers are missing or malformed.")
    if request.url.query:
        raise _unauthorised("Query strings are not covered by the signature.")

    secret = settings.key(key_id, portal=portal)
    # Compute something for an unknown key too, so timing does not reveal it.
    expected = signature(
        secret or b"unknown", request.method, request.url.path, key_id, timestamp, nonce, declared
    )
    if not hmac.compare_digest(expected, given) or secret is None:
        raise _unauthorised("The signature does not match.")
    if abs(now - int(timestamp)) > settings.signature_tolerance_seconds:
        raise _unauthorised("The timestamp is outside the accepted window.")
    return nonce, declared


async def _spool_body(request: Request, declared: str, limit: int) -> IO[bytes]:
    body = tempfile.SpooledTemporaryFile(max_size=SPOOL_BYTES)  # noqa: SIM115
    digest, size = hashlib.sha256(), 0
    try:
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise Problem(413, "body_too_large", f"The limit is {limit} bytes.")
            digest.update(chunk)
            body.write(chunk)
        if not hmac.compare_digest(digest.hexdigest(), declared):
            raise _unauthorised("The body does not match its signed hash.")
    except BaseException:
        body.close()
        raise
    body.seek(0)
    return body


def use_nonce(nonce: str, ttl_seconds: int) -> bool:
    """Remember a nonce. Returns False if it was used before."""
    with session_factory().begin() as session:
        added = session.execute(
            insert(UsedNonce)
            .values(nonce=nonce, expires_at=datetime.now(UTC) + timedelta(seconds=ttl_seconds))
            .on_conflict_do_nothing()
            .returning(UsedNonce.nonce)
        ).first()
    return added is not None


def forget_old_nonces(session: Session) -> None:
    """Delete nonces whose requests would be refused for their age anyway."""
    session.execute(delete(UsedNonce).where(UsedNonce.expires_at < datetime.now(UTC)))


async def verified_body(
    request: Request, settings: Annotated[Settings, Depends(get_settings)]
) -> AsyncIterator[IO[bytes]]:
    """FastAPI dependency: the body of a genuine, unrepeated request of the CMS."""
    async for body in _verified(request, settings, portal=False):
        yield body


async def verified_portal_body(
    request: Request, settings: Annotated[Settings, Depends(get_settings)]
) -> AsyncIterator[IO[bytes]]:
    """The same for the portal, whose key opens nothing else."""
    async for body in _verified(request, settings, portal=True):
        yield body


async def _verified(
    request: Request, settings: Settings, *, portal: bool
) -> AsyncIterator[IO[bytes]]:
    nonce, declared = check_headers(request, settings, time.time(), portal=portal)

    try:
        fresh = await run_in_threadpool(use_nonce, nonce, settings.nonce_ttl_seconds)
    except SQLAlchemyError as error:
        # Without the nonce store a replay cannot be ruled out, so refuse.
        raise Problem(503, "unavailable", "Try again later.") from error
    if not fresh:
        raise _unauthorised("The nonce was already used.")

    body = await _spool_body(request, declared, settings.max_body_bytes)
    try:
        yield body
    finally:
        body.close()
