"""Documents, versions, processing jobs and sections."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def _timestamp(name: str) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)


def _parent(name: str, target: str, kind: sa.types.TypeEngine) -> sa.Column:
    return sa.Column(name, kind, sa.ForeignKey(target, ondelete="CASCADE"), nullable=False)


def upgrade() -> None:
    op.create_table(
        "document",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("access_level", sa.Text(), nullable=False),
        sa.Column("latest_revision_id", sa.BigInteger(), nullable=False),
        _timestamp("created_at"),
        _timestamp("updated_at"),
        sa.CheckConstraint(
            "access_level IN ('public', 'restricted')", name="document_access_level"
        ),
    )
    op.create_table(
        "document_version",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        _parent("document_id", "document.id", sa.Uuid()),
        sa.Column("revision_id", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column("file_name", sa.Text(), nullable=False),
        sa.Column("byte_size", sa.BigInteger(), nullable=False),
        sa.Column("meta", JSONB(), nullable=False),
        _timestamp("created_at"),
        sa.UniqueConstraint("document_id", "revision_id"),
    )
    op.create_table(
        "processing_job",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _parent("version_id", "document_version.id", sa.BigInteger()),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("error_code", sa.Text()),
        sa.Column("error_detail", sa.Text()),
        sa.Column("retryable", sa.Boolean(), nullable=False),
        sa.Column("warnings", JSONB(), nullable=False),
        sa.Column("source_format", JSONB()),
        sa.Column("correlation_id", sa.Text(), nullable=False),
        _timestamp("created_at"),
        _timestamp("updated_at"),
        sa.CheckConstraint(
            "status IN ('queued', 'processing', 'needs_review', 'completed', 'failed')",
            name="processing_job_status",
        ),
    )
    op.create_index(
        "processing_job_unfinished",
        "processing_job",
        ["updated_at"],
        postgresql_where=sa.text("status IN ('queued', 'processing')"),
    )
    op.create_index("processing_job_version", "processing_job", ["version_id", "created_at"])
    op.create_table(
        "section",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        _parent("version_id", "document_version.id", sa.BigInteger()),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("page", sa.Integer()),
        sa.Column("row_start", sa.Integer()),
        sa.Column("row_end", sa.Integer()),
        sa.Column("content", sa.Text(), nullable=False),
        sa.UniqueConstraint("version_id", "ordinal"),
        sa.CheckConstraint(
            "page IS NOT NULL OR (row_start IS NOT NULL AND row_end >= row_start)",
            name="section_has_a_source",
        ),
    )

    op.create_table(
        "used_nonce",
        sa.Column("nonce", sa.Text(), primary_key=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_used_nonce_expires_at", "used_nonce", ["expires_at"])


def downgrade() -> None:
    for table in ("used_nonce", "section", "processing_job", "document_version", "document"):
        op.drop_table(table)
