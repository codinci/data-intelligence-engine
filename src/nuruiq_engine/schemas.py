"""The ingestion contract, version 1."""

import uuid
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from nuruiq_engine.models import ObservationStatus

# PostgreSQL cannot store NUL characters.
NO_NUL = r"^[^\x00]*$"
Short = Annotated[str, StringConstraints(max_length=255, pattern=NO_NUL)]


class FileIn(BaseModel):
    name: Annotated[str, StringConstraints(min_length=1, max_length=255, pattern=NO_NUL)]
    sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    bytes: Annotated[int, Field(gt=0)]


class DocumentIn(BaseModel):
    # Unknown fields are ignored, so the CMS may start sending one first.
    model_config = ConfigDict(extra="ignore")

    schema_version: Literal[1]
    document_uuid: uuid.UUID
    revision_id: Annotated[int, Field(gt=0, lt=2**63)]
    bundle: Short
    title: Annotated[str, StringConstraints(min_length=1, max_length=1000, pattern=NO_NUL)]
    access_level: Literal["public", "restricted"] = "restricted"
    # The UUID of a user in the CMS. Without it, the document is nobody's.
    owner: uuid.UUID | None = None
    language: Short | None = None
    licence: Short | None = None
    publication_date: date | None = None
    domain: Short | None = None
    countries: Annotated[list[Short], Field(max_length=300)] = []
    source_url: Annotated[str, StringConstraints(max_length=2048, pattern=NO_NUL)] | None = None
    file: FileIn

    @field_validator("access_level", mode="before")
    @classmethod
    def _fail_closed(cls, value: Any) -> Any:  # noqa: ANN401
        return "public" if value == "public" else "restricted"


class JobOut(BaseModel):
    job_id: uuid.UUID
    document_uuid: uuid.UUID
    revision_id: int
    status: str
    attempts: int
    error_code: str | None
    error_detail: str | None
    retryable: bool
    warnings: list[str]
    # How many figures there are by status. Nothing if nobody has looked for them.
    observations: dict[str, int] | None = None


class ObservationQuery(BaseModel):
    """Sent as a body, because a signature does not cover the query of a URL."""

    # Strict: "true" is not the number 1.
    model_config = ConfigDict(extra="forbid", strict=True)

    status: ObservationStatus | None = None
    # The last id of the page before.
    after: Annotated[int, Field(ge=0, lt=2**63)] = 0
    limit: Annotated[int, Field(ge=1, le=100)] = 50


class ReviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    # The same again if the CMS did not get the answer.
    decision_id: uuid.UUID
    ids: Annotated[list[Annotated[int, Field(gt=0, lt=2**63)]], Field(min_length=1, max_length=100)]
    decision: Literal["confirmed", "rejected"]
    # The UUID of the user in the CMS.
    reviewer: uuid.UUID


class ConflictOut(BaseModel):
    document_uuid: uuid.UUID
    id: int
    value: str
    unit: str
    page: int | None
    row: int | None
    status: str


class ObservationOut(BaseModel):
    id: int
    indicator_key: str
    indicator: str
    measure_key: str
    measure: str
    # As text, because a JSON number would not keep every digit.
    value: str
    unit: str
    raw_text: str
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
    headings: list[str]
    method: str
    doubts: list[str]
    confidence: float
    status: str
    pack_version: str
    schema_version: int
    conflicts: list[ConflictOut]


class ObservationsOut(BaseModel):
    document_uuid: uuid.UUID
    revision_id: int
    counts: dict[str, int] | None
    items: list[ObservationOut]
    next: int | None
