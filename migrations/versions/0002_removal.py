"""Withdrawn documents.

Empties the engine. Until now it was not told about withdrawals, so it cannot
know which documents it should not have. The CMS sends the published ones again
(its update 11001), and the hourly task deletes the files. Upgrade the engine
before the CMS.
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DELETE FROM document")
    op.add_column("document", sa.Column("removed_revision_id", sa.BigInteger()))
    op.create_index("document_version_sha256", "document_version", ["sha256"])


def downgrade() -> None:
    op.drop_index("document_version_sha256", "document_version")
    op.drop_column("document", "removed_revision_id")
