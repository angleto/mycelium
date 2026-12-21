"""The autonomous spend leaves the garden's health snapshots (task 2d7930d4,
docs/adr/0109).

``garden_health_daily.metrics`` carried ``autonomous_spend_today``: the
credits the workspace's autonomous jobs spent that day and the daily cap,
written every night and served to every member by ``garden.health`` and
``garden.health.timeseries``. The spend and the cap are the owner's; the
owner now reads them from ``GET /billing/autonomous-budget``. The live sensor
is gone from the code, and this removes the key from the snapshots already
written, so no member reads a history of the spend.

Irreversible by design: putting the figures back would publish them again.
The downgrade does nothing.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0068"
down_revision: str | None = "0066"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(
        "UPDATE garden_health_daily SET metrics = metrics - 'autonomous_spend_today' "
        "WHERE metrics ? 'autonomous_spend_today'"
    )


def downgrade() -> None:
    pass
