"""Figures that were found in documents, and what people decided about them."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Empty: nobody has looked for figures in it. That is so for all documents from before.
    op.add_column("document_version", sa.Column("figures_version", sa.SmallInteger()))
    op.create_table(
        "observation",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "version_id",
            sa.BigInteger(),
            sa.ForeignKey("document_version.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "section_id",
            sa.BigInteger(),
            sa.ForeignKey("section.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("indicator_key", sa.Text(), nullable=False),
        sa.Column("measure_key", sa.Text(), nullable=False),
        sa.Column("value", sa.Numeric(), nullable=False),
        sa.Column("unit", sa.Text(), nullable=False),
        sa.Column("raw_text", sa.Text(), nullable=False),
        sa.Column("quote", sa.Text(), nullable=False),
        sa.Column("period_text", sa.Text()),
        sa.Column("period", postgresql.DATERANGE()),
        sa.Column("place_text", sa.Text()),
        sa.Column("place_code", sa.Text()),
        sa.Column("method", sa.Text(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("row", sa.Integer()),
        sa.Column("doubts", postgresql.JSONB(), nullable=False),
        sa.Column("confidence", sa.Numeric(3, 2), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("is_current", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("pack_version", sa.Text(), nullable=False),
        sa.Column("schema_version", sa.SmallInteger(), nullable=False),
        sa.Column("fingerprint", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "status IN ('accepted', 'needs_review', 'confirmed', 'rejected')",
            name="observation_status",
        ),
        sa.CheckConstraint("method IN ('text', 'table')", name="observation_method"),
        sa.CheckConstraint(
            "value NOT IN ('NaN', 'Infinity', '-Infinity')", name="observation_value_is_a_number"
        ),
        sa.CheckConstraint("confidence BETWEEN 0 AND 1", name="observation_confidence"),
    )
    op.create_index("observation_version_status", "observation", ["version_id", "status", "id"])
    op.create_index("observation_section", "observation", ["section_id"])
    op.create_index(
        "observation_subject",
        "observation",
        ["indicator_key", "measure_key", "place_code", "unit", "period", "value", "id"],
        postgresql_where=sa.text("is_current AND status <> 'rejected' AND place_code IS NOT NULL"),
    )
    op.create_table(
        "observation_review",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "document_id",
            sa.Uuid(),
            sa.ForeignKey("document.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column("fingerprint", sa.Text(), nullable=False),
        sa.Column("decision_id", sa.Uuid(), nullable=False),
        sa.Column("decision", sa.Text(), nullable=False),
        sa.Column("reviewer", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "decision IN ('confirmed', 'rejected')", name="observation_review_decision"
        ),
    )
    op.create_index(
        "observation_review_figure",
        "observation_review",
        ["document_id", "sha256", "fingerprint", "id"],
    )
    op.create_index(
        "observation_review_decision_id", "observation_review", ["document_id", "decision_id"]
    )


def downgrade() -> None:
    op.drop_table("observation_review")
    op.drop_table("observation")
    op.drop_column("document_version", "figures_version")
