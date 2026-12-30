"""Stored figures: what was found, what people decided, and what contradicts it."""

import hashlib
import json
import time
import uuid
from collections import defaultdict
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from itertools import batched

from sqlalchemy import case, func, insert, select, update
from sqlalchemy.dialects.postgresql import Range, distinct_on
from sqlalchemy.orm import Session, aliased

from nuruiq_engine import finder
from nuruiq_engine.domains import packs
from nuruiq_engine.finder import Context
from nuruiq_engine.models import (
    Document,
    DocumentVersion,
    Observation,
    ObservationReview,
    ObservationStatus,
    Section,
)
from nuruiq_engine.observations import Finder
from nuruiq_engine.places import is_country
from nuruiq_engine.problems import Problem
from nuruiq_engine.schemas import (
    ConflictOut,
    ObservationOut,
    ObservationQuery,
    ObservationsOut,
    ReviewIn,
)
from nuruiq_engine.sections import ExtractedSection

SCHEMA_VERSION = 1
# More than any report has. A table with a million rows is not reviewed figure by figure.
MAX_OBSERVATIONS = 50_000
# Values that are nearer than this are one value that was rounded: 8.8% and 8.83%.
AGREEMENT = Decimal("0.01")
MAX_CONFLICTS = 5


class Collector:
    """Finds the figures of one version, section by section, and stores them."""

    def __init__(
        self, session: Session, version: DocumentVersion, *, doubtful: bool, deadline: float
    ) -> None:
        self.session, self.version, self.deadline = session, version, deadline
        self.count = 0
        # Whether a part of the document was not searched. That must not stay hidden.
        self.is_incomplete = False
        meta = version.meta
        countries = meta.get("countries") or []
        published = meta.get("publication_date")
        context = Context(
            country=countries[0] if len(countries) == 1 and is_country(countries[0]) else None,
            language=meta.get("language"),
            doubtful=doubtful,
            published=date.fromisoformat(published) if published else None,
        )
        known, domain = packs(), meta.get("domain")
        chosen = known.values() if domain is None else [known[domain]] if domain in known else []
        self.finders = [(pack, Finder(pack, context)) for pack in chosen]

    def read(self, section: ExtractedSection, section_id: int) -> None:
        if self.is_incomplete:
            return
        rows: list[dict[str, object]] = []
        for pack, reader in self.finders:
            for found in reader.read(section):
                if self.count + len(rows) >= MAX_OBSERVATIONS:
                    self.is_incomplete = True
                    break
                rows.append(
                    self._row(f"{pack.key}.{found.indicator_key}", found, section)
                    | {"section_id": section_id, "pack_version": pack.version}
                )
        for batch in batched(rows, 1000, strict=False):
            self.session.execute(insert(Observation), list(batch))
        self.count += len(rows)
        # The text is worth more than the figures, so they do not use up its time.
        self.is_incomplete |= bool(self.finders) and time.monotonic() > self.deadline

    def _row(
        self, indicator_key: str, found: finder.Observation, section: ExtractedSection
    ) -> dict[str, object]:
        status = ObservationStatus.ACCEPTED if found.is_certain else ObservationStatus.NEEDS_REVIEW
        period = (
            Range(found.period_start, found.period_end, bounds="[)") if found.period_start else None
        )
        said = {
            "indicator_key": indicator_key,
            "measure_key": found.measure_key,
            "value": found.value,
            "unit": found.unit,
            "raw_text": found.raw_text,
            "period_text": found.period_text,
            "place_text": found.place_text,
            "place_code": found.place_code,
            "row": found.row,
        }
        # Everything that a person looked at. If a new version of the finder reads any of it
        # in another way, the decision no longer holds.
        seen = [
            *said.values(),
            found.period_start,
            found.period_end,
            section.page,
            section.block_start,
        ]
        text = json.dumps([None if part is None else str(part) for part in seen])
        return said | {
            "version_id": self.version.id,
            "quote": found.quote,
            "period": period,
            "method": found.method,
            "position": found.position,
            "doubts": found.doubts,
            "confidence": found.confidence,
            "status": status,
            "schema_version": SCHEMA_VERSION,
            "fingerprint": hashlib.sha256(text.encode()).hexdigest(),
        }

    def finish(self) -> None:
        """Apply what people decided when the file was read before."""
        latest = (
            select(ObservationReview.fingerprint, ObservationReview.decision)
            .ext(distinct_on(ObservationReview.fingerprint))
            .where(
                ObservationReview.document_id == self.version.document_id,
                ObservationReview.sha256 == self.version.sha256,
            )
            .order_by(ObservationReview.fingerprint, ObservationReview.id.desc())
            .subquery()
        )
        self.session.execute(
            update(Observation)
            .where(
                Observation.version_id == self.version.id,
                Observation.fingerprint == latest.c.fingerprint,
            )
            .values(status=latest.c.decision)
            .execution_options(synchronize_session=False)
        )


def counts(session: Session, version_id: int) -> dict[str, int]:
    rows = session.execute(
        select(Observation.status, func.count())
        .where(Observation.version_id == version_id)
        .group_by(Observation.status)
    )
    found = {status: count for status, count in rows}
    return {status.value: found.get(status.value, 0) for status in ObservationStatus}


def _newest(session: Session, document_uuid: uuid.UUID, lock: bool = False) -> DocumentVersion:
    statement = (
        select(DocumentVersion)
        .join(Document)
        .where(
            Document.id == document_uuid,
            DocumentVersion.revision_id == Document.latest_revision_id,
        )
    )
    if lock:
        # Two people who decide about the same figures take turns.
        statement = statement.with_for_update(of=Document)
    version = session.scalar(statement)
    if version is None:
        raise Problem(404, "unknown_document", "The engine does not have this document.")
    return version


def search(session: Session, document_uuid: uuid.UUID, query: ObservationQuery) -> ObservationsOut:
    """The figures of the newest revision, in the order of the document."""
    version = _newest(session, document_uuid)
    statement = (
        select(Observation, Section.page, Section.block_start, Section.headings)
        .join(Section)
        .where(Observation.version_id == version.id, Observation.id > query.after)
        .order_by(Observation.id)
        .limit(query.limit + 1)
    )
    if query.status:
        statement = statement.where(Observation.status == query.status)
    rows = session.execute(statement).all()
    page = rows[: query.limit]
    conflicts = _conflicts(session, [one.id for one, *_ in page])
    return ObservationsOut(
        document_uuid=document_uuid,
        revision_id=version.revision_id,
        counts=counts(session, version.id),
        items=[_out(*row, conflicts[row[0].id]) for row in page],
        next=page[-1][0].id if len(rows) > query.limit else None,
    )


def _out(
    one: Observation,
    page: int | None,
    block: int | None,
    headings: list[str],
    conflicts: list[ConflictOut],
) -> ObservationOut:
    domain, _, indicator_key = one.indicator_key.partition(".")
    pack = packs().get(domain)
    names = {
        (i.key, m.key): (i.name, m.name)
        for i in (pack.indicators if pack else ())
        for m in i.measures
    }
    # An older pack may have had measures that this one has not.
    indicator, measure = names.get(
        (indicator_key, one.measure_key), (one.indicator_key, one.measure_key)
    )
    return ObservationOut(
        id=one.id,
        indicator_key=one.indicator_key,
        indicator=indicator,
        measure_key=one.measure_key,
        measure=measure,
        value=plain(one.value),
        unit=one.unit,
        raw_text=one.raw_text,
        quote=one.quote,
        period=one.period_text,
        period_start=one.period.lower if one.period else None,
        period_end=one.period.upper if one.period else None,
        place=one.place_text,
        place_code=one.place_code,
        page=page,
        block=block,
        row=one.row,
        headings=headings,
        method=one.method,
        doubts=one.doubts,
        confidence=float(one.confidence),
        status=one.status,
        pack_version=one.pack_version,
        schema_version=one.schema_version,
        conflicts=conflicts,
    )


def plain(value: Decimal) -> str:
    """All digits, without zeros at the end that say nothing: "0.5" and "4000000"."""
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _conflicts(session: Session, ids: Sequence[int]) -> dict[int, list[ConflictOut]]:
    """Other figures for the same measure, place and period that say something else.

    From all documents, also restricted ones: the CMS decides who may see them.
    """
    mine, other = aliased(Observation), aliased(Observation)
    largest = case(
        (func.abs(mine.value) > func.abs(other.value), func.abs(mine.value)),
        else_=func.abs(other.value),
    )
    pairs = (
        select(
            mine.id.label("mine"),
            other.id.label("other"),
            func.row_number().over(partition_by=mine.id, order_by=other.id).label("number"),
        )
        .join(
            other,
            (other.indicator_key == mine.indicator_key)
            & (other.measure_key == mine.measure_key)
            & (other.unit == mine.unit)
            & (other.place_code == mine.place_code)
            & (other.period == mine.period)
            & (func.abs(other.value - mine.value) > AGREEMENT * largest),
        )
        .join(DocumentVersion, DocumentVersion.id == other.version_id)
        .join(Document, Document.id == DocumentVersion.document_id)
        .where(
            mine.id.in_(ids),
            mine.status != ObservationStatus.REJECTED,
            other.status != ObservationStatus.REJECTED,
            DocumentVersion.revision_id == Document.latest_revision_id,
        )
        .subquery()
    )
    found: dict[int, list[ConflictOut]] = defaultdict(list)
    for mine_id, one, page, document_id in session.execute(
        select(pairs.c.mine, Observation, Section.page, DocumentVersion.document_id)
        .join(Observation, Observation.id == pairs.c.other)
        .join(Section, Section.id == Observation.section_id)
        .join(DocumentVersion, DocumentVersion.id == Observation.version_id)
        .where(pairs.c.number <= MAX_CONFLICTS)
        .order_by(pairs.c.mine, pairs.c.other)
    ):
        found[mine_id].append(
            ConflictOut(
                document_uuid=document_id,
                id=one.id,
                value=plain(one.value),
                unit=one.unit,
                page=page,
                row=one.row,
                status=one.status,
            )
        )
    return found


def review(session: Session, document_uuid: uuid.UUID, given: ReviewIn) -> dict[str, int]:
    """Record a decision about some figures of the newest revision, or about none of them."""
    version = _newest(session, document_uuid, lock=True)
    ids = sorted(set(given.ids))
    # First, because it waits for a worker that is reading the file again.
    fingerprints = session.scalars(
        update(Observation)
        .where(Observation.version_id == version.id, Observation.id.in_(ids))
        .values(status=given.decision)
        .returning(Observation.fingerprint)
        .execution_options(synchronize_session=False)
    ).all()
    if len(fingerprints) != len(ids):
        raise Problem(409, "observations_changed", "The document was read again. Load them anew.")
    session.execute(
        insert(ObservationReview),
        [
            {
                "document_id": document_uuid,
                "sha256": version.sha256,
                "fingerprint": fingerprint,
                "decision": given.decision,
                "reviewer": given.reviewer,
            }
            for fingerprint in sorted(set(fingerprints))
        ],
    )
    # The same statement twice on a page is one statement.
    session.execute(
        update(Observation)
        .where(Observation.version_id == version.id, Observation.fingerprint.in_(fingerprints))
        .values(status=given.decision)
        .execution_options(synchronize_session=False)
    )
    return counts(session, version.id)
