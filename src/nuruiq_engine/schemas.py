"""The ingestion contract, version 1."""

import uuid
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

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
