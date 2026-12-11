"""
correct enhancement planner statistics

Revision ID: 3e50ba5f95bc
Revises: 4cff7b0c0931
Create Date: 2026-12-11 01:16:20.000000+00:00

"""
from collections.abc import Sequence
from typing import Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = '3e50ba5f95bc'
down_revision: Union[str, None] = '4cff7b0c0931'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET lock_timeout = '3s'")
    # ANALYZE's page sample finds far too few distinct references, as one reference's
    # rows share a page. Negative means a share of the rows; production measures 0.24.
    op.execute("ALTER TABLE enhancement ALTER COLUMN reference_id SET (n_distinct = -0.24)")
    # Covers the supersession columns: a new column has no statistics until analysed
    op.execute("ANALYZE enhancement (reference_id, supersedes, root_id)")


def downgrade() -> None:
    op.execute("SET lock_timeout = '3s'")
    op.execute("ALTER TABLE enhancement ALTER COLUMN reference_id RESET (n_distinct)")
    op.execute("ANALYZE enhancement (reference_id)")
