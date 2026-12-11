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
    # ANALYZE samples whole pages, where one reference's enhancements sit together, so
    # it finds far too few distinct references. A negative value is a share of the rows.
    op.execute("ALTER TABLE enhancement ALTER COLUMN reference_id SET (n_distinct = -0.24)")
    # The supersession columns have never been analysed on production
    op.execute("ANALYZE enhancement (reference_id, supersedes, root_id)")


def downgrade() -> None:
    op.execute("ALTER TABLE enhancement ALTER COLUMN reference_id RESET (n_distinct)")
    op.execute("ANALYZE enhancement (reference_id)")
