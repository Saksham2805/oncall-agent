"""Add the "merged" incident status: a later alert can bridge two open incidents that
turn out to be the same fault seen from two sides; the newer is merged into the older
rather than left open as a duplicate investigation.

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

OLD_STATUSES = (
    "open",
    "investigating",
    "awaiting_approval",
    "mitigating",
    "monitoring",
    "resolved",
    "failed",
)
NEW_STATUSES = (*OLD_STATUSES, "merged")


def _set_check(statuses: tuple[str, ...]) -> None:
    op.drop_constraint("incidents_status_check", "incidents", type_="check")
    op.create_check_constraint(
        "incidents_status_check",
        "incidents",
        sa.column("status").in_(statuses),
    )


def upgrade() -> None:
    _set_check(NEW_STATUSES)


def downgrade() -> None:
    op.execute("UPDATE incidents SET status = 'failed' WHERE status = 'merged'")
    _set_check(OLD_STATUSES)
