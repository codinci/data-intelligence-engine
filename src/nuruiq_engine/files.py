"""Content-addressed storage for received files.

The name of a file is its hash. No part of a path comes from a client, and the
same content is stored once. So a file may belong to several documents, and it
goes when the last version that names it is gone.
"""

import hashlib
import logging
import os
import random
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session

from nuruiq_engine.models import DocumentVersion

log = logging.getLogger(__name__)

CHUNK = 1024 * 1024
# Longer than any upload takes.
ABANDONED_AFTER_SECONDS = 24 * 3600


@dataclass(frozen=True)
class Incoming:
    """A received file that is not in its place yet."""

    path: Path
    sha256: str
    size: int


class FileStore:
    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, sha256: str) -> Path:
        return self.root / sha256[:2] / sha256

    def has(self, sha256: str) -> bool:
        return self.path(sha256).is_file()

    @contextmanager
    def receive(self, source: IO[bytes]) -> Iterator[Incoming]:
        """Write a stream to disk. The file disappears unless it is kept."""
        self.root.mkdir(parents=True, exist_ok=True)
        digest, size = hashlib.sha256(), 0
        descriptor, name = tempfile.mkstemp(dir=self.root, prefix="incoming-")
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as target:
                while chunk := source.read(CHUNK):
                    digest.update(chunk)
                    size += len(chunk)
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())
            yield Incoming(temporary, digest.hexdigest(), size)
        finally:
            temporary.unlink(missing_ok=True)

    def keep(self, session: Session, incoming: Incoming) -> None:
        """Move a file to its place, in the transaction that records its version."""
        _lock(session, incoming.sha256)
        final = self.path(incoming.sha256)
        final.parent.mkdir(exist_ok=True)
        # Atomic: a reader sees the whole file or none.
        incoming.path.replace(final)

    def discard_unused(self, session: Session, sha256: str) -> bool:
        """Delete a file unless a version needs it. Returns whether it did."""
        _lock(session, sha256)
        if session.scalar(select(exists().where(DocumentVersion.sha256 == sha256))):
            return False
        path = self.path(sha256)
        found = path.exists()
        path.unlink(missing_ok=True)
        return found

    def stored(self) -> Iterator[str]:
        """The hashes of all files, in directories of random order.

        Whoever runs out of time on the way reaches other files the next time.
        """
        directories = list(self.root.glob("??"))
        random.shuffle(directories)
        for directory in directories:
            try:
                names = [path.name for path in directory.iterdir()]
            except OSError:
                # One directory must not keep the others.
                log.warning("Could not read %s", directory, exc_info=True)
                continue
            yield from names

    def discard_abandoned(self) -> None:
        """Delete uploads that were cut off by a crash."""
        for path in self.root.glob("incoming-*"):
            try:
                if path.stat().st_mtime < time.time() - ABANDONED_AFTER_SECONDS:
                    path.unlink()
            except FileNotFoundError:
                # The upload finished while we looked.
                continue
            except OSError:
                log.warning("Could not delete an upload", extra={"file": path.name}, exc_info=True)


def _lock(session: Session, sha256: str) -> None:
    """Let nobody add or delete this content until the transaction ends.

    Otherwise a file could be deleted between its arrival and the moment its
    version becomes visible.
    """
    session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(sha256, 0))))
