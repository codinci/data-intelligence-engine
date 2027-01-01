"""The search index: a copy of what PostgreSQL has, which can be deleted at any time.

Whoever changes a document notes it in the same transaction. One writer at a time brings the
index up to date. Until then searches leave the document out, so that nobody finds what was
withdrawn or restricted a moment ago.

An index has the fingerprint of its own structure. If the code has another one, or if there is
no index, a new one is built from PostgreSQL beside the old one, and then an alias moves over.

Run "python -m nuruiq_engine.search_index" to build it anew by hand.
"""

import hashlib
import json
import logging
import time
import uuid
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy import Connection, delete, insert, select, text
from sqlalchemy.orm import Session

from nuruiq_engine.config import get_settings
from nuruiq_engine.db import session_factory
from nuruiq_engine.logs import configure_logging
from nuruiq_engine.models import (
    Document,
    DocumentVersion,
    JobStatus,
    Observation,
    ObservationStatus,
    ProcessingJob,
    SearchChange,
    Section,
    search_version,
)
from nuruiq_engine.places import name_of
from nuruiq_engine.sections import table_rows

log = logging.getLogger(__name__)

ALIAS = "nuruiq-documents"
# Raise it when the same structure gets other content.
CONTENT_VERSION = 1
# Of one document, with the title and headings that each passage repeats, because all of it is
# in memory at once. The rest of a longer one is not searched, and "is_cut" says so.
MAX_CHARACTERS = 5_000_000
# Of the title and the countries. A document can be about all of them.
MAX_ABOUT = 5_000
# OpenSearch takes 10,000 at most.
MAX_PASSAGES = 9_000
PASSAGE_CHARACTERS = 4_000
BATCH = 20
# Any number, as long as nobody else uses it.
LOCK = 7_263_501

KEYWORD = {"type": "keyword"}
TEXT = {"type": "text", "analyzer": "words"}
STORED = {"type": "keyword", "index": False, "doc_values": False}
STORED_NUMBER = {"type": "integer", "index": False, "doc_values": False}
STRUCTURE: dict[str, Any] = {
    "settings": {
        "number_of_shards": 1,
        "number_of_replicas": 0,
        # How long it remembers the version of what was deleted, so that a late request
        # cannot bring it back.
        "index.gc_deletes": "1h",
        "analysis": {
            "analyzer": {
                "words": {
                    "tokenizer": "standard",
                    # English endings: "forests" finds "forest". Other languages lose little,
                    # because the same is done to the question.
                    "filter": ["lowercase", "english_possessive", "asciifolding", "english"],
                }
            },
            "filter": {
                "english_possessive": {"type": "stemmer", "language": "possessive_english"},
                "english": {"type": "stemmer", "language": "light_english"},
            },
        },
    },
    "mappings": {
        "dynamic": "strict",
        "properties": {
            "document_uuid": KEYWORD,
            "access_level": KEYWORD,
            "owner": KEYWORD,
            "title": STORED,
            "source_url": STORED,
            "licence": STORED,
            "bundle": KEYWORD,
            "language": KEYWORD,
            "domain": KEYWORD,
            "countries": KEYWORD,
            "indicators": KEYWORD,
            "publication_date": {"type": "date"},
            "year": {"type": "integer"},
            # The text may be wrong, and nobody has looked at it.
            "is_doubtful": {"type": "boolean"},
            "is_cut": {"type": "boolean"},
            "passages": {
                "type": "nested",
                "properties": {
                    # The title and the countries, so that "forest Kenya" finds a page about
                    # forests in a report on Kenya.
                    "about": TEXT,
                    "content": TEXT,
                    "headings": TEXT,
                    "page": STORED_NUMBER,
                    "row_start": STORED_NUMBER,
                    "row_end": STORED_NUMBER,
                    "block_start": STORED_NUMBER,
                    "block_end": STORED_NUMBER,
                },
            },
        },
    },
}
FINGERPRINT = hashlib.sha256(json.dumps([STRUCTURE, CONTENT_VERSION]).encode()).hexdigest()[:12]


class SearchUnavailable(Exception):
    """OpenSearch does not answer, or not as expected."""


class Refused(SearchUnavailable):
    """OpenSearch answers, but does not accept this request."""

    def __init__(self, status: int, kind: str) -> None:
        super().__init__(f"OpenSearch answered {status}: {kind}")
        self.status = status


@dataclass(frozen=True)
class Index:
    name: str
    is_live: bool
    fingerprint: str
    # The last document that was copied into it, while it is being built.
    after: str | None

    @property
    def number(self) -> int:
        number = self.name.removeprefix(f"{ALIAS}-").partition("-")[0]
        return int(number) if number.isdecimal() else 0


class OpenSearch:
    """The few requests that we need."""

    def __init__(self, url: str, timeout: float) -> None:
        # Never through a proxy of the environment: it would see the documents.
        self._http = httpx.Client(base_url=url, timeout=timeout, trust_env=False)

    def __enter__(self) -> "OpenSearch":
        return self

    def __exit__(self, *_: object) -> None:
        self._http.close()

    def call(self, method: str, path: str, body: object = None) -> Any:  # noqa: ANN401
        try:
            response = self._http.request(method, path, json=body)
        except httpx.HTTPError as error:
            raise SearchUnavailable(type(error).__name__) from error
        if response.is_success:
            return response.json()
        try:
            # Only the kind. The reason can repeat parts of a document.
            kind = str(response.json()["error"]["type"])
        except (ValueError, KeyError, TypeError):
            kind = "unknown"
        raise Refused(response.status_code, kind)

    def indices(self) -> list[Index]:
        found = self.call("GET", f"/{ALIAS}-*")
        return [
            Index(
                name=name,
                is_live=ALIAS in one["aliases"],
                fingerprint=one["mappings"].get("_meta", {}).get("fingerprint", ""),
                after=one["mappings"].get("_meta", {}).get("after"),
            )
            for name, one in sorted(found.items())
        ]

    def create(self) -> None:
        mappings = STRUCTURE["mappings"] | {"_meta": {"fingerprint": FINGERPRINT}}
        # Numbered, because a clock can be set back. The rest is for a late request, which must
        # not reach a new index that got the number of a deleted one.
        number = max((index.number for index in self.indices()), default=0) + 1
        name = f"{ALIAS}-{number}-{uuid.uuid4().hex[:12]}"
        self.call("PUT", f"/{name}", STRUCTURE | {"mappings": mappings})
        log.info("New search index", extra={"index": name})

    def remember(self, index: str, after: uuid.UUID) -> None:
        meta = {"fingerprint": FINGERPRINT, "after": str(after)}
        self.call("PUT", f"/{index}/_mapping", {"_meta": meta})

    def drop(self, index: str) -> None:
        self.call("DELETE", f"/{index}")
        log.info("Search index deleted", extra={"index": index})

    def put(
        self, index: str, document_id: uuid.UUID, version: int, body: dict[str, Any] | None
    ) -> None:
        """Write a document, or delete it. Refused with 409 if a newer version was there."""
        path = f"/{index}/_doc/{document_id}?version={version}&version_type=external"
        if body is not None:
            self.call("PUT", path, body)
            return
        try:
            self.call("DELETE", path)
        except Refused as error:
            # It was not in it.
            if error.status != 404:
                raise

    def refresh(self, index: str) -> None:
        """Without it, a search would still see for a moment what was before."""
        self.call("POST", f"/{index}/_refresh")

    def switch(self, new: str, old: Sequence[str]) -> None:
        actions: list[dict[str, Any]] = [{"add": {"index": new, "alias": ALIAS}}]
        actions += [{"remove": {"index": name, "alias": ALIAS}} for name in old]
        self.call("POST", "/_aliases", {"actions": actions})
        log.info("Search index is live", extra={"index": new})


def note_change(session: Session, version_id: int) -> None:
    """The index has to learn something about the document of this version."""
    # No foreign key: it would wait for the lock on the document, and so could block both.
    session.execute(
        insert(SearchChange).from_select(
            ["document_id"],
            select(DocumentVersion.document_id).where(DocumentVersion.id == version_id),
        )
    )


def note_removal(session: Session, document_id: uuid.UUID) -> None:
    session.execute(insert(SearchChange).values(document_id=document_id))


def _note(session: Session, documents: Iterable[uuid.UUID]) -> None:
    if rows := [{"document_id": one} for one in documents]:
        session.execute(insert(SearchChange), rows)


def update_index(seconds: float) -> bool:
    """Bring the index up to date. Returns whether there is more to do."""
    url = get_settings().search_url
    if url is None:
        return False
    with OpenSearch(url, timeout=30) as search, _only_writer(wait=False) as is_mine:
        if not is_mine:
            return False
        return _work(search, time.monotonic() + seconds)


def rebuild() -> None:
    """Build a new index, also if the present one looks right."""
    url = get_settings().search_url
    if url is None:
        raise SystemExit("ENGINE_SEARCH_URL is not set.")
    with OpenSearch(url, timeout=30) as search, _only_writer(wait=True):
        for index in search.indices():
            if not index.is_live:
                search.drop(index.name)
        search.create()
        while _work(search, time.monotonic() + 60):
            pass


@contextmanager
def _only_writer(*, wait: bool) -> Iterator[bool]:
    """Two writers could overtake each other and leave the older state."""
    function = "pg_advisory_lock" if wait else "pg_try_advisory_lock"
    connection: Connection
    with session_factory().kw["bind"].connect() as connection:
        if wait:
            connection.execute(text("SET statement_timeout = 0"))
        got = connection.scalar(text(f"SELECT {function}({LOCK})"))
        # The lock belongs to the connection. An open transaction would only be in the way.
        connection.commit()
        try:
            # The waiting function returns nothing.
            yield got is not False
        finally:
            # Not back into the pool: it ends here, and with it the lock.
            connection.invalidate()


def _work(search: OpenSearch, deadline: float) -> bool:
    refused: set[uuid.UUID] = set()
    total = 0
    while True:
        known = search.indices()
        live = [index for index in known if index.is_live]
        right = [index for index in known if index.fingerprint == FINGERPRINT]
        newest = max(right, key=lambda index: index.number, default=None)
        is_right = any(index in live for index in right)
        # Only the newest can be under construction. An older one was replaced by it.
        building = [newest] if newest and not newest.is_live else []
        for index in known:
            if index not in live + building:
                search.drop(index.name)
        if not is_right and not building:
            search.create()
            continue
        # What changed goes into both, also while the new one is being built. Each of the two
        # steps handles at least one document, so neither can keep the other from its end.
        written = _apply_changes(search, live + building, refused, deadline)
        total += written or 0
        if building and not _copy_more(search, building[0], deadline):
            search.switch(building[0].name, [index.name for index in live])
        if written is None and not building:
            return False
        if time.monotonic() > deadline:
            # Not at once again after a run that only met documents that are refused. They would
            # keep the worker busy for ever. The next regular run looks at them.
            return bool(building) or (total > 0 and _has_changes(refused))


def _has_changes(refused: set[uuid.UUID]) -> bool:
    with session_factory()() as session:
        left = select(SearchChange.id).where(SearchChange.document_id.not_in(refused)).limit(1)
        return session.scalar(left) is not None


def _apply_changes(
    search: OpenSearch, indices: list[Index], refused: set[uuid.UUID], deadline: float
) -> int | None:
    """Returns how many documents were written, or nothing if there were no changes."""
    with session_factory()() as session:
        changes = session.execute(
            select(SearchChange.id, SearchChange.document_id)
            .where(SearchChange.document_id.not_in(refused))
            .order_by(SearchChange.id)
            .limit(BATCH)
        ).all()
    if not changes:
        return None
    ids = list(dict.fromkeys(document_id for _, document_id in changes))
    written, failed = _write(search, indices, ids, deadline)
    refused |= failed
    # Exactly those that were seen before the documents were read. A later one stays.
    done = [change for change, document_id in changes if document_id in written | failed]
    with session_factory().begin() as session:
        session.execute(delete(SearchChange).where(SearchChange.id.in_(done)))
        # Behind all others, or a slow one would use up the time of every run.
        _note(session, failed)
    return len(written)


def _copy_more(search: OpenSearch, index: Index, deadline: float) -> bool:
    statement = select(Document.id).order_by(Document.id).limit(BATCH)
    if index.after:
        statement = statement.where(Document.id > uuid.UUID(index.after))
    with session_factory()() as session:
        ids = session.scalars(statement).all()
    if not ids:
        return False
    written, failed = _write(search, [index], ids, deadline)
    if failed:
        # So searches leave them out, and somebody tries again.
        with session_factory().begin() as session:
            _note(session, failed)
    search.remember(index.name, max(written | failed))
    return True


def _write(
    search: OpenSearch, indices: list[Index], ids: Sequence[uuid.UUID], deadline: float
) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
    """Write the present state of documents, in their order, until the time is up.

    At least one, so that every run makes progress. Returns those that are written, and those
    that could not be.
    """
    written: set[uuid.UUID] = set()
    failed: set[uuid.UUID] = set()
    for document_id in ids:
        if (written or failed) and time.monotonic() > deadline:
            break
        try:
            with session_factory()() as session:
                # Before the document is read. A request that OpenSearch still carries out after
                # we gave it up has a lower one, and is refused.
                version = session.scalars(select(search_version.next_value())).one()
                session.rollback()
                body = entry(session, document_id)
            for index in indices:
                _put(search, index, document_id, version, body)
        except (Refused, MemoryError) as error:
            # The fault of this document, which must not keep the others. Or somebody wrote a
            # newer version, and then we look again later. Anything else may pass.
            if isinstance(error, Refused) and error.status not in (400, 409, 413):
                raise
            log.exception("Not accepted by the index", extra={"document_uuid": document_id})
            failed.add(document_id)
        else:
            written.add(document_id)
    for index in indices:
        search.refresh(index.name)
    return written, failed


def _put(
    search: OpenSearch,
    index: Index,
    document_id: uuid.UUID,
    version: int,
    body: dict[str, Any] | None,
) -> None:
    try:
        search.put(index.name, document_id, version, body)
    except Refused as error:
        if error.status != 400 or index.fingerprint == FINGERPRINT:
            raise
        # An index that is about to be replaced has another structure. It must not keep what the
        # document was before, so it answers without it.
        search.put(index.name, document_id, version, None)


def entry(session: Session, document_id: uuid.UUID) -> dict[str, Any] | None:
    """What the index holds about a document, or nothing if it was withdrawn."""
    # All parts are from the same moment.
    session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    row = session.execute(
        select(Document.access_level, Document.owner, DocumentVersion)
        .join(DocumentVersion)
        .where(
            Document.id == document_id,
            DocumentVersion.revision_id == Document.latest_revision_id,
        )
    ).one_or_none()
    if row is None:
        return None
    access_level, owner, version = row
    meta = version.meta
    published = meta.get("publication_date")
    countries = meta.get("countries") or []
    job = session.execute(
        select(ProcessingJob.status, ProcessingJob.warnings)
        .where(
            ProcessingJob.version_id == version.id,
            ProcessingJob.status.in_([JobStatus.COMPLETED, JobStatus.NEEDS_REVIEW]),
        )
        .order_by(ProcessingJob.created_at.desc())
        .limit(1)
    ).one_or_none()
    about = " \n".join([meta["title"], *(name_of(code) or code for code in countries)])[:MAX_ABOUT]
    # The first has no text: a document that could not be read is still found by its title.
    passages: list[dict[str, Any]] = [{"about": about}]
    is_cut = False
    # A table that can be read in more than one way must not be used before a person decided.
    if job and "delimiter_ambiguous" not in job.warnings:
        is_cut = _add_passages(session, version.id, about, passages)
    return {
        "document_uuid": str(document_id),
        "access_level": access_level,
        "owner": str(owner) if owner else None,
        "title": meta["title"],
        "source_url": meta.get("source_url"),
        "licence": meta.get("licence"),
        "bundle": meta["bundle"],
        "language": meta.get("language"),
        "domain": meta.get("domain"),
        "countries": countries,
        "indicators": _indicators(session, version.id),
        "publication_date": published,
        "year": int(published[:4]) if published else None,
        "is_doubtful": bool(job and job.status == JobStatus.NEEDS_REVIEW),
        "is_cut": is_cut,
        "passages": passages,
    }


def _add_passages(
    session: Session, version_id: int, about: str, passages: list[dict[str, Any]]
) -> bool:
    size = 0
    sections = session.scalars(
        select(Section).where(Section.version_id == version_id).order_by(Section.ordinal),
        execution_options={"yield_per": 5},
    )
    for section in sections:
        repeated = len(about) + sum(map(len, section.headings))
        place = {
            key: getattr(section, key)
            for key in ("page", "row_start", "row_end", "block_start", "block_end")
            if getattr(section, key) is not None
        }
        is_table = section.row_start is not None
        for piece in pieces(cells(section.content) if is_table else section.content):
            size += len(piece) + repeated
            if size > MAX_CHARACTERS or len(passages) >= MAX_PASSAGES:
                return True
            passages.append(
                {"about": about, "content": piece, "headings": section.headings} | place
            )
    return False


def cells(table: str) -> str:
    """A table as people read it. In "2020,1.50", a search would see one number."""
    return "\n".join(
        " | ".join(" ".join(cell.split()) for cell in row) for row in table_rows(table)
    )


def pieces(content: str) -> Iterator[str]:
    """Short enough to be one topic. Ends at a line or at least at a word."""
    start = 0
    while start < len(content):
        end = start + PASSAGE_CHARACTERS
        if end < len(content):
            half = start + PASSAGE_CHARACTERS // 2
            end = (
                max(content.rfind("\n", half, end), 0)
                or max(content.rfind(" ", half, end), 0)
                or end
            )
        if piece := content[start:end].strip():
            yield piece
        start = end


def _indicators(session: Session, version_id: int) -> list[str]:
    """Only those with a figure that is certain, or that a person confirmed."""
    return list(
        session.scalars(
            select(Observation.indicator_key)
            .where(
                Observation.version_id == version_id,
                Observation.status.in_([ObservationStatus.ACCEPTED, ObservationStatus.CONFIRMED]),
            )
            .distinct()
            .order_by(Observation.indicator_key)
        )
    )


if __name__ == "__main__":
    configure_logging(get_settings().log_level)
    rebuild()
