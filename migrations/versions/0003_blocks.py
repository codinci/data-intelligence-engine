"""Places in files that have paragraphs and headings, but no pages.

Also lets the CMS send files again that had no extractor so far.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

ROWS = "(row_start IS NOT NULL AND row_end >= row_start)"
BLOCKS = "(block_start IS NOT NULL AND block_end >= block_start)"


def upgrade() -> None:
    op.add_column("section", sa.Column("block_start", sa.Integer()))
    op.add_column("section", sa.Column("block_end", sa.Integer()))
    op.add_column(
        "section",
        sa.Column("headings", postgresql.JSONB(), nullable=False, server_default="[]"),
    )
    _source(f"page IS NOT NULL OR {ROWS} OR {BLOCKS}")
    op.execute("UPDATE processing_job SET retryable = true WHERE error_code = 'unsupported_format'")


def downgrade() -> None:
    op.execute("DELETE FROM section WHERE page IS NULL AND row_start IS NULL")
    _source(f"page IS NOT NULL OR {ROWS}")
    for column in ("headings", "block_end", "block_start"):
        op.drop_column("section", column)


def _source(condition: str) -> None:
    op.drop_constraint("section_has_a_source", "section")
    op.create_check_constraint("section_has_a_source", "section", condition)
