"""Database tables. PostgreSQL is the authority for everything the engine knows."""

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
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
    latest_revision_id: Mapped[int] = mapped_column(BigInteger)
    # Everything up to this revision was withdrawn and is never accepted again.
    # The row outlives the content, or a late request could bring it back.
    removed_revision_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class DocumentVersion(Base):
    """One published revision with its file. Never changes once written."""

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


class UsedNonce(Base):
    """Nonces of accepted requests, kept until their timestamps are too old.

    In the database and not in Redis: forgetting them would allow a replay.
    """

    __tablename__ = "used_nonce"

    nonce: Mapped[str] = mapped_column(primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(index=True)
