"""Withdrawn documents."""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("document", sa.Column("removed_revision_id", sa.BigInteger()))
    op.create_index("document_version_sha256", "document_version", ["sha256"])


def downgrade() -> None:
    op.drop_index("document_version_sha256", "document_version")
    op.drop_column("document", "removed_revision_id")
