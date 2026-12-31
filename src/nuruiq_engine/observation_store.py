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

from sqlalchemy import func, insert, literal, select, true, union_all, update
from sqlalchemy.dialects.postgresql import JSONB, Range, distinct_on
from sqlalchemy.orm import Session, aliased

from nuruiq_engine import finder
from nuruiq_engine.domains import packs
from nuruiq_engine.finder import DOUBTS, Context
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
# Values that differ by less than 1% are one value that was rounded: 8.8% and 8.83%.
AGREEMENT = Decimal("0.99")
MAX_CONFLICTS = 5


class Collector:
    """Finds the figures of one version, section by section, and stores them."""

    def __init__(
        self, session: Session, version: DocumentVersion, *, doubtful: bool, deadline: float
    ) -> None:
        self.session, self.version, self.deadline = session, version, deadline
        self.count = 0
        # What was not searched, as a warning. It must not stay hidden.
        self.warnings: list[str] = []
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
        if not self.finders:
            self.warnings.append("domain_unsupported")

    def read(self, section: ExtractedSection, section_id: int) -> None:
        if self.warnings:
            return
        # The text is worth more than the figures, so they do not use up its time.
        if time.monotonic() > self.deadline:
            self._stop()
            return
        rows: list[dict[str, object]] = []
        for pack, reader in self.finders:
            for found in reader.read(section):
                if self.count + len(rows) >= MAX_OBSERVATIONS:
                    self.warnings.append("figures_incomplete")
                    break
                rows.append(
                    self._row(f"{pack.key}.{found.indicator_key}", found, section)
                    | {"section_id": section_id, "pack_version": pack.version}
                )
        for batch in batched(rows, 1000, strict=False):
            self.session.execute(insert(Observation), list(batch))
        self.count += len(rows)
        if self.warnings:
            self._stop()
        self._add_late_doubts()

    def _stop(self) -> None:
        self.warnings = ["figures_incomplete"]
        for _, reader in self.finders:
            reader.stop()
        self._add_late_doubts()

    def _add_late_doubts(self) -> None:
        """A note can be about tables that were stored already."""
        doubt = "note_not_understood"
        for pack, reader in self.finders:
            if reader.doubted_since is None:
                continue
            sections = select(Section.id).where(
                Section.version_id == self.version.id, Section.ordinal >= reader.doubted_since
            )
            self.session.execute(
                update(Observation)
                .where(
                    Observation.version_id == self.version.id,
                    Observation.section_id.in_(sections),
                    Observation.method == "table",
                    Observation.indicator_key.startswith(f"{pack.key}.", autoescape=True),
                    ~Observation.doubts.contains([doubt]),
                )
                .values(
                    doubts=literal([doubt], JSONB).op("||")(Observation.doubts),
                    confidence=func.round(
                        Observation.confidence * Decimal(str(1 - DOUBTS[doubt])), 2
                    ),
                    status=ObservationStatus.NEEDS_REVIEW,
                )
                .execution_options(synchronize_session=False)
            )
            reader.doubted_since = None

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
            found.quote,
            # Two columns can say the same.
            section.ordinal,
            section.page,
            section.block_start,
            found.position,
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
        self.version.figures_version = SCHEMA_VERSION if self.finders else None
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


def counts(session: Session, version: DocumentVersion) -> dict[str, int] | None:
    """How many figures there are by status, or nothing if nobody looked for them."""
    if version.figures_version is None:
        return None
    rows = session.execute(
        select(Observation.status, func.count())
        .where(Observation.version_id == version.id)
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
        # Two people who decide about the same figures take turns, and so does a worker that
        # reads the file again. It locks this row first as well.
        statement = statement.with_for_update(of=DocumentVersion, key_share=True)
    version = session.scalar(statement)
    if version is None:
        raise Problem(404, "unknown_document", "The engine does not have this document.")
    return version


def search(session: Session, document_uuid: uuid.UUID, query: ObservationQuery) -> ObservationsOut:
    """The figures of the newest revision, in the order of the document."""
    # All parts of the answer are from the same moment.
    session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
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
        counts=counts(session, version),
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
    ends = (mine.value * AGREEMENT, mine.value / AGREEMENT)
    same = (
        select(other.id, other.value)
        .join(DocumentVersion, DocumentVersion.id == other.version_id)
        .join(Document, Document.id == DocumentVersion.document_id)
        .where(
            other.indicator_key == mine.indicator_key,
            other.measure_key == mine.measure_key,
            other.unit == mine.unit,
            other.place_code == mine.place_code,
            other.period == mine.period,
            other.status != ObservationStatus.REJECTED,
            DocumentVersion.revision_id == Document.latest_revision_id,
        )
        .correlate(mine)
        .limit(MAX_CONFLICTS)
    )
    # The index has the values in their order, so each half ends after a few rows, however many
    # figures there are.
    lower = same.where(other.value < func.least(*ends)).order_by(other.value, other.id)
    higher = same.where(other.value > func.greatest(*ends)).order_by(
        other.value.desc(), other.id.desc()
    )
    pairs = union_all(lower.subquery().select(), higher.subquery().select()).lateral()
    found: dict[int, list[ConflictOut]] = defaultdict(list)
    for mine_id, one, page, document_id in session.execute(
        select(mine.id, Observation, Section.page, DocumentVersion.document_id)
        .select_from(mine)
        .join(pairs, true())
        .join(Observation, Observation.id == pairs.c.id)
        .join(Section, Section.id == Observation.section_id)
        .join(DocumentVersion, DocumentVersion.id == Observation.version_id)
        .where(mine.id.in_(ids), mine.status != ObservationStatus.REJECTED)
        .order_by(mine.id, Observation.id)
    ):
        if len(found[mine_id]) == MAX_CONFLICTS:
            continue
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


def review(session: Session, document_uuid: uuid.UUID, given: ReviewIn) -> dict[str, int] | None:
    """Record a decision about some figures of the newest revision, or about none of them."""
    version = _newest(session, document_uuid, lock=True)
    # A repeat must not undo what somebody decided after it, and its figures may be gone.
    if session.scalar(
        select(ObservationReview.id)
        .where(
            ObservationReview.document_id == document_uuid,
            ObservationReview.decision_id == given.decision_id,
        )
        .limit(1)
    ):
        return counts(session, version)
    ids = sorted(set(given.ids))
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
                "decision_id": given.decision_id,
                "decision": given.decision,
                "reviewer": given.reviewer,
            }
            for fingerprint in sorted(fingerprints)
        ],
    )
    return counts(session, version)
