"""The figures that the portal shows a reader.

They stand in the newest revision of a document that this reader may see, and the engine was
certain of them or a person confirmed them. Nothing else is counted, listed or named as a
contradiction.
"""

import uuid
from datetime import date
from typing import Annotated, Any, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import ColumnExpressionArgument, Select, String, func, select, text
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.orm import Session

from nuruiq_engine.domains import packs
from nuruiq_engine.models import Document, DocumentVersion, Observation, Section
from nuruiq_engine.observation_store import conflicts_of, is_shown, names_of, plain
from nuruiq_engine.places import name_of
from nuruiq_engine.readers import Pass, Reader, reader_of

# "environment.forest_cover.area"
MeasureKey = Annotated[
    str, StringConstraints(max_length=200, pattern=r"^[a-z0-9_]+(\.[a-z0-9_]+){2}$")
]
PlaceCode = Annotated[str, StringConstraints(max_length=20, pattern=r"^[A-Z0-9-]+$")]
Year = Annotated[int, Field(ge=1, le=9998)]

TIMEOUT_MS = 5_000
MEASURE = Observation.indicator_key + "." + Observation.measure_key
Chosen = list[ColumnExpressionArgument[bool]]
# The start counts, so "2023" is newer than an average of "1990 to 2024".
NEWEST_FIRST = (
    func.lower(Observation.period).desc().nulls_last(),
    func.upper(Observation.period).desc().nulls_last(),
)


class FiguresIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    # With it, the figures are in the order of the document. Otherwise by what they are about.
    # Not strict, because JSON has no UUIDs.
    document_uuid: Annotated[uuid.UUID | None, Field(strict=False)] = None
    measures: Annotated[list[MeasureKey], Field(max_length=50)] = []
    places: Annotated[list[PlaceCode], Field(max_length=50)] = []
    # Figures whose period touches these years.
    from_year: Year | None = None
    to_year: Year | None = None
    # For each measure and place only the newest period that has begun, with all its figures.
    newest: bool = False
    offset: Annotated[int, Field(ge=0, le=10_000)] = 0
    limit: Annotated[int, Field(ge=1, le=5_000)] = 50
    # Who asks, signed by the CMS. Without it, a visitor.
    reader: Pass | None = None

    @model_validator(mode="after")
    def _years_are_in_order(self) -> Self:
        if self.from_year and self.to_year and self.from_year > self.to_year:
            raise ValueError("from_year is after to_year")
        return self


class FigureConflict(BaseModel):
    id: int
    document_uuid: uuid.UUID
    value: str
    unit: str
    page: int | None
    row: int | None


class FigureOut(BaseModel):
    id: int
    document_uuid: uuid.UUID
    indicator_key: str
    indicator: str
    measure_key: str
    measure: str
    # As text, because a JSON number would not keep every digit.
    value: str
    unit: str
    quote: str
    period: str | None
    period_start: date | None
    # The day after the last.
    period_end: date | None
    place: str | None
    place_code: str | None
    page: int | None
    block: int | None
    row: int | None
    # Otherwise only the engine looked at it.
    is_confirmed: bool
    conflicts: list[FigureConflict]


class DocumentName(BaseModel):
    title: str
    bundle: str
    # Not everybody can see this document.
    is_restricted: bool


class MeasureCount(BaseModel):
    key: str
    indicator: str
    measure: str
    count: int


class PlaceCount(BaseModel):
    key: str
    name: str | None
    count: int


class FiguresOut(BaseModel):
    total: int
    items: list[FigureOut]
    # Every document that is named in the items.
    documents: dict[uuid.UUID, DocumentName]
    # What one can choose, each counted without the choice of its own kind.
    measures: list[MeasureCount]
    places: list[PlaceCount]


class DashboardMeasure(BaseModel):
    key: MeasureKey
    indicator: str
    measure: str
    unit: str


class DomainOut(BaseModel):
    key: str
    name: str
    # In the order in which the pack wants them shown.
    dashboard: list[DashboardMeasure]


class DomainsOut(BaseModel):
    domains: list[DomainOut]


def domains() -> DomainsOut:
    """What the packs say about how to show their figures."""
    return DomainsOut(
        domains=[
            DomainOut(
                key=pack.key,
                name=pack.name,
                dashboard=[
                    DashboardMeasure(
                        key=f"{pack.key}.{key}",
                        indicator=pack.measures[key][0].name,
                        measure=pack.measures[key][1].name,
                        unit=pack.measures[key][1].unit,
                    )
                    for key in pack.dashboard
                ],
            )
            for pack in packs().values()
        ]
    )


def find(session: Session, query: FiguresIn) -> FiguresOut:
    reader = reader_of(query.reader)
    # All parts of the answer are from the same moment.
    session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    # Anyone can ask, so nobody may keep the database busy. For all queries together. After
    # it, PostgreSQL ends the connection, and the pool opens another one.
    session.execute(text(f"SET LOCAL transaction_timeout = {TIMEOUT_MS}"))
    by_measure: Chosen = [MEASURE.in_(query.measures)] if query.measures else []
    by_place: Chosen = [Observation.place_code.in_(query.places)] if query.places else []
    rows = session.execute(
        _shown(
            select(Observation, Section.page, Section.block_start, DocumentVersion.document_id)
            .join(Section, Section.id == Observation.section_id),
            query,
            reader,
            *by_measure,
            *by_place,
        )
        .order_by(*_order(query))
        .offset(query.offset)
        .limit(query.limit)
    ).all()  # fmt: skip
    conflicts = conflicts_of(
        session, [one.id for one, *_ in rows], lambda other: is_shown(other, reader)
    )
    items = []
    for one, page, block, document_id in rows:
        indicator, measure = names_of(one.indicator_key, one.measure_key)
        items.append(
            FigureOut(
                id=one.id,
                document_uuid=document_id,
                indicator_key=one.indicator_key,
                indicator=indicator,
                measure_key=one.measure_key,
                measure=measure,
                value=plain(one.value),
                unit=one.unit,
                quote=one.quote,
                period=one.period_text,
                period_start=one.period.lower if one.period else None,
                period_end=one.period.upper if one.period else None,
                place=one.place_text,
                place_code=one.place_code,
                page=page,
                block=block,
                row=one.row,
                is_confirmed=one.status == "confirmed",
                conflicts=[
                    FigureConflict(**other.model_dump(exclude={"status"}))
                    for other in conflicts[one.id]
                ],
            )
        )
    return FiguresOut(
        total=session.scalar(
            _shown(select(func.count(Observation.id)), query, reader, *by_measure, *by_place)
        )
        or 0,
        items=items,
        documents=_documents(
            session,
            {one.document_uuid for one in items}
            | {other.document_uuid for one in items for other in one.conflicts},
        ),
        measures=_measures(session, query, reader, by_place),
        places=_places(session, query, reader, by_measure),
    )


def _shown[S: Select[*tuple[Any, ...]]](
    statement: S,
    query: FiguresIn,
    reader: Reader | None,
    *chosen: ColumnExpressionArgument[bool],
) -> S:
    """Only what this reader may see, and of that, what the query is about and what was chosen."""
    found = (
        statement.join(DocumentVersion, DocumentVersion.id == Observation.version_id)
        .join(Document, Document.id == DocumentVersion.document_id)
        .where(*is_shown(Observation, reader), *chosen)
    )
    if query.document_uuid:
        found = found.where(Document.id == query.document_uuid)
    if query.from_year or query.to_year:
        years = Range(
            date(query.from_year, 1, 1) if query.from_year else None,
            date(query.to_year + 1, 1, 1) if query.to_year else None,
        )
        found = found.where(Observation.period.overlaps(years))
    if query.newest:
        rank = func.rank().over(
            partition_by=(
                Observation.indicator_key,
                Observation.measure_key,
                Observation.place_code,
            ),
            order_by=NEWEST_FIRST,
        )
        ranked = _shown(
            select(Observation.id, rank.label("rank")),
            query.model_copy(update={"newest": False}),
            reader,
            *chosen,
            Observation.place_code.is_not(None),
            # Also none without a period. What is said of the future is not known yet.
            func.lower(Observation.period) <= func.current_date(),
        ).subquery()
        found = found.where(Observation.id.in_(select(ranked.c.id).where(ranked.c.rank == 1)))
    return found


def _order(query: FiguresIn) -> list[ColumnExpressionArgument[Any]]:
    if query.document_uuid:
        return [Observation.id]
    return [
        Observation.indicator_key,
        Observation.measure_key,
        Observation.place_code.asc().nulls_last(),
        *NEWEST_FIRST,
        Observation.id,
    ]


def _measures(
    session: Session, query: FiguresIn, reader: Reader | None, chosen: Chosen
) -> list[MeasureCount]:
    keys = (Observation.indicator_key, Observation.measure_key)
    rows = session.execute(
        _shown(select(*keys, func.count()).select_from(Observation), query, reader, *chosen)
        .group_by(*keys)
        .order_by(*keys)
    )
    found = []
    for indicator_key, measure_key, count in rows:
        indicator, measure = names_of(indicator_key, measure_key)
        key = f"{indicator_key}.{measure_key}"
        found.append(MeasureCount(key=key, indicator=indicator, measure=measure, count=count))
    return found


def _places(
    session: Session, query: FiguresIn, reader: Reader | None, chosen: Chosen
) -> list[PlaceCount]:
    code = func.coalesce(Observation.place_code, "", type_=String)
    rows = session.execute(
        _shown(
            select(code, func.count()).select_from(Observation),
            query,
            reader,
            Observation.place_code.is_not(None),
            *chosen,
        ).group_by(code)
    )
    found = [PlaceCount(key=key, name=name_of(key), count=count) for key, count in rows]
    return sorted(found, key=lambda one: one.name or one.key)


def _documents(session: Session, ids: set[uuid.UUID]) -> dict[uuid.UUID, DocumentName]:
    rows = session.execute(
        select(Document.id, Document.access_level, DocumentVersion.meta)
        .join(DocumentVersion)
        .where(Document.id.in_(ids), DocumentVersion.revision_id == Document.latest_revision_id)
    )
    return {
        one: DocumentName(
            title=meta["title"], bundle=meta["bundle"], is_restricted=level != "public"
        )
        for one, level, meta in rows
    }
