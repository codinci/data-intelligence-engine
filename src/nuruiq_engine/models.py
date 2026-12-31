"""Database tables. PostgreSQL is the authority for everything the engine knows."""

import enum
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Numeric,
    Sequence,
    SmallInteger,
    Text,
    UniqueConstraint,
    func,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import DATERANGE, JSONB, Range
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class JobStatus(enum.StrEnum):
    QUEUED = "queued"
    PROCESSING = "processing"
    NEEDS_REVIEW = "needs_review"
    COMPLETED = "completed"
    FAILED = "failed"


class Base(DeclarativeBase):
    type_annotation_map = {  # noqa: RUF012
        str: Text,
        datetime: DateTime(timezone=True),
        dict[str, Any]: JSONB,
        list[str]: JSONB,
    }


class Document(Base):
    """A document of the CMS, identified by its node UUID."""

    __tablename__ = "document"
    __table_args__ = (
        CheckConstraint("access_level IN ('public', 'restricted')", name="document_access_level"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    access_level: Mapped[str]
    # Who may read it although it is restricted. The UUID of a user in the CMS.
    owner: Mapped[uuid.UUID | None]
    latest_revision_id: Mapped[int] = mapped_column(BigInteger)
    # Everything up to this revision was withdrawn and is never accepted again.
    # The row outlives the content, or a late request could bring it back.
    removed_revision_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class DocumentVersion(Base):
    """One published revision with its file. Of it, only the version of the figures changes."""

    __tablename__ = "document_version"
    __table_args__ = (
        UniqueConstraint("document_id", "revision_id"),
        # Tells whether a stored file is still needed.
        Index("document_version_sha256", "sha256"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    document_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("document.id", ondelete="CASCADE"))
    revision_id: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str]
    file_name: Mapped[str]
    byte_size: Mapped[int] = mapped_column(BigInteger)
    # What the CMS said about this revision, as received.
    meta: Mapped[dict[str, Any]]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    # The schema version of its observations. Empty if nobody has looked for any.
    figures_version: Mapped[int | None] = mapped_column(SmallInteger)


class ProcessingJob(Base):
    __tablename__ = "processing_job"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'processing', 'needs_review', 'completed', 'failed')",
            name="processing_job_status",
        ),
        # The sweeper looks for unfinished jobs only.
        Index(
            "processing_job_unfinished",
            "updated_at",
            postgresql_where=text("status IN ('queued', 'processing')"),
        ),
        Index("processing_job_version", "version_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    version_id: Mapped[int] = mapped_column(ForeignKey("document_version.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(default=JobStatus.QUEUED)
    # Also the fencing token: a worker may only finish the attempt it started.
    attempts: Mapped[int] = mapped_column(default=0)
    lease_until: Mapped[datetime | None]
    error_code: Mapped[str | None]
    error_detail: Mapped[str | None]
    retryable: Mapped[bool] = mapped_column(default=False)
    warnings: Mapped[list[str]] = mapped_column(default=list)
    # How the file was read: encoding, delimiter and first record of a table.
    source_format: Mapped[dict[str, Any] | None]
    correlation_id: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())

    version: Mapped[DocumentVersion] = relationship()


class Section(Base):
    """Extracted text together with the place it came from."""

    __tablename__ = "section"
    __table_args__ = (
        UniqueConstraint("version_id", "ordinal"),
        CheckConstraint(
            # A comparison with NULL would pass, so both ends must be there or none.
            "(row_start IS NULL) = (row_end IS NULL)"
            " AND (block_start IS NULL) = (block_end IS NULL)"
            " AND page >= 1 IS NOT FALSE"
            " AND (row_start >= 1 AND row_end >= row_start) IS NOT FALSE"
            " AND (block_start >= 1 AND block_end >= block_start) IS NOT FALSE"
            " AND num_nonnulls(page, row_start, block_start) > 0",
            name="section_has_a_source",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    version_id: Mapped[int] = mapped_column(ForeignKey("document_version.id", ondelete="CASCADE"))
    ordinal: Mapped[int]
    page: Mapped[int | None]
    # Records of a table, counted from 1, including the header.
    row_start: Mapped[int | None]
    row_end: Mapped[int | None]
    # Paragraphs and tables that are not empty, for files without pages.
    block_start: Mapped[int | None]
    block_end: Mapped[int | None]
    # The headings above the text, from the outermost to the nearest.
    headings: Mapped[list[str]] = mapped_column(server_default="[]")
    content: Mapped[str]


class ObservationStatus(enum.StrEnum):
    # By the engine
    ACCEPTED = "accepted"
    NEEDS_REVIEW = "needs_review"
    # By a person
    CONFIRMED = "confirmed"
    REJECTED = "rejected"


class Observation(Base):
    """A figure that a document states. Two that disagree are two rows."""

    __tablename__ = "observation"
    __table_args__ = (
        CheckConstraint(
            "status IN ('accepted', 'needs_review', 'confirmed', 'rejected')",
            name="observation_status",
        ),
        CheckConstraint("method IN ('text', 'table')", name="observation_method"),
        CheckConstraint(
            "value NOT IN ('NaN', 'Infinity', '-Infinity')", name="observation_value_is_a_number"
        ),
        CheckConstraint("confidence BETWEEN 0 AND 1", name="observation_confidence"),
        Index("observation_version_status", "version_id", "status", "id"),
        Index("observation_section", "section_id"),
        Index(
            "observation_subject",
            "indicator_key",
            "measure_key",
            "place_code",
            "unit",
            "period",
            "value",
            "id",
            # What a person rejected contradicts nothing.
            postgresql_where=text("is_current AND status <> 'rejected' AND place_code IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    version_id: Mapped[int] = mapped_column(ForeignKey("document_version.id", ondelete="CASCADE"))
    section_id: Mapped[int] = mapped_column(ForeignKey("section.id", ondelete="CASCADE"))
    # With the key of the pack before it, as in the CMS: "environment.rainfall".
    indicator_key: Mapped[str]
    measure_key: Mapped[str]
    # There is no row without a value. What a document does not say stays missing.
    value: Mapped[Decimal] = mapped_column(Numeric)
    unit: Mapped[str]
    raw_text: Mapped[str]
    quote: Mapped[str]
    period_text: Mapped[str | None]
    period: Mapped[Range[date] | None] = mapped_column(DATERANGE)
    place_text: Mapped[str | None]
    place_code: Mapped[str | None]
    method: Mapped[str]
    # Where it starts in the text of the section; in a record, the number of the column.
    position: Mapped[int]
    row: Mapped[int | None]
    doubts: Mapped[list[str]]
    confidence: Mapped[Decimal] = mapped_column(Numeric(3, 2))
    status: Mapped[str]
    # Not set for figures of a revision that was replaced. For a moment it can be set too long,
    # so it only makes a search fast: the document says which revision is the newest.
    is_current: Mapped[bool] = mapped_column(server_default=true())
    pack_version: Mapped[str]
    # Of the finder and of this table. It says how to read the other columns.
    schema_version: Mapped[int] = mapped_column(SmallInteger)
    # The same for the same statement in the same file, so that a decision of a person
    # still holds after the file was read again.
    fingerprint: Mapped[str]


class ObservationReview(Base):
    """A decision of a person. It is never changed; a later one counts."""

    __tablename__ = "observation_review"
    __table_args__ = (
        CheckConstraint(
            "decision IN ('confirmed', 'rejected')", name="observation_review_decision"
        ),
        Index("observation_review_figure", "document_id", "sha256", "fingerprint", "id"),
        Index("observation_review_decision_id", "document_id", "decision_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    document_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("document.id", ondelete="CASCADE"))
    sha256: Mapped[str]
    fingerprint: Mapped[str]
    decision_id: Mapped[uuid.UUID]
    decision: Mapped[str]
    # The user of the CMS.
    reviewer: Mapped[uuid.UUID]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class SearchChange(Base):
    """A document that changed since it was written to the search index.

    Kept until the index has it. Searches leave these documents out.
    """

    __tablename__ = "search_change"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    document_id: Mapped[uuid.UUID]


# Gives every write to the search index its version. No clock, because one can be set back.
search_version = Sequence("search_version", metadata=Base.metadata)


class UsedNonce(Base):
    """Nonces of accepted requests, kept until their timestamps are too old.

    In the database and not in Redis: forgetting them would allow a replay.
    """

    __tablename__ = "used_nonce"

    nonce: Mapped[str] = mapped_column(primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(index=True)
