"""Whose document it is. That person may read it, also if it is restricted."""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Empty until the CMS sends the document again. Then it is nobody's.
    op.add_column("document", sa.Column("owner", sa.Uuid()))


def downgrade() -> None:
    op.drop_column("document", "owner")
