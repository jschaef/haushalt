"""receipts: branch number and location of the store

The model reads the store's branch number and town or district when printed
(Jochen, 2026-12-09). Receipts read before stay NULL until they are read
again for it, on request.

Revision ID: 0007
Revises: 0006
"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("receipts", schema=None) as batch_op:
        batch_op.add_column(sa.Column("branch_number", sa.String(length=32), nullable=True))
        batch_op.add_column(sa.Column("branch_location", sa.String(length=64), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("receipts", schema=None) as batch_op:
        batch_op.drop_column("branch_location")
        batch_op.drop_column("branch_number")
