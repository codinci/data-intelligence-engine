"""Documents whose entry in the search index is out of date."""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Nothing for the documents that exist: the first index is built from all of them.
    op.create_table(
        "search_change",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("document_id", sa.Uuid(), nullable=False),
    )
    op.execute(sa.schema.CreateSequence(sa.Sequence("search_version")))


def downgrade() -> None:
    op.execute(sa.schema.DropSequence(sa.Sequence("search_version")))
    op.drop_table("search_change")
