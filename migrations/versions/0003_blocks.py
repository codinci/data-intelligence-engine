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

# A comparison with NULL would pass, so both ends must be there or none.
SOURCE = """
    (row_start IS NULL) = (row_end IS NULL)
    AND (block_start IS NULL) = (block_end IS NULL)
    AND page >= 1 IS NOT FALSE
    AND (row_start >= 1 AND row_end >= row_start) IS NOT FALSE
    AND (block_start >= 1 AND block_end >= block_start) IS NOT FALSE
    AND num_nonnulls(page, row_start, block_start) > 0
"""
OLD_SOURCE = "page IS NOT NULL OR (row_start IS NOT NULL AND row_end >= row_start)"


def upgrade() -> None:
    op.add_column("section", sa.Column("block_start", sa.Integer()))
    op.add_column("section", sa.Column("block_end", sa.Integer()))
    op.add_column(
        "section",
        sa.Column("headings", postgresql.JSONB(), nullable=False, server_default="[]"),
    )
    _replace_source(SOURCE)
    op.execute("UPDATE processing_job SET retryable = true WHERE error_code = 'unsupported_format'")


def downgrade() -> None:
    # The old version has no place for these sections and could not make them.
    op.execute("DELETE FROM section WHERE block_start IS NOT NULL")
    op.execute(
        "UPDATE processing_job SET status = 'failed', error_code = 'unsupported_format',"
        " error_detail = NULL, source_format = NULL, warnings = '[]'"
        " WHERE source_format ->> 'type' = 'docx'"
    )
    _replace_source(OLD_SOURCE)
    for column in ("headings", "block_end", "block_start"):
        op.drop_column("section", column)


def _replace_source(condition: str) -> None:
    op.drop_constraint("section_has_a_source", "section")
    op.create_check_constraint("section_has_a_source", "section", condition)
