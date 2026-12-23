"""A usage row says every kind of token and what the provider charged (task e33caea7).

``usage_record`` gains the token kinds a model call reports, the provider,
and what it charges with its currency and the prices it was computed from.
All nullable: on a row already written nobody counted them, and an unknown
cost is NULL rather than zero. The table is append-only, so nothing is
filled in for the past.

``rate_cards`` and ``default_rate_card`` lose ``provider_cost_per_input``
and ``provider_cost_per_output``: what a provider charges is data of
``services.provider_prices``, and a card keeps only what is ours, a price of
our own or a markup. A card whose provider cost somebody had written by hand
keeps charging the same: cost times markup becomes its own price. The seven
fleet cards of revision 0003 still at their seeded cost are not that case,
and go on with their markup over the price in force; two of them name models
that are gone and are switched off.

Downgrade puts the columns back, with the seeded cost on the seeded cards. A
price of our own that the upgrade wrote stays where it is and charges the
same there, because those columns are then NULL.

Revision ID: 0128
Revises: 0119
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0128"
down_revision: str | None = "0119"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CARDS = ("rate_cards", "default_rate_card")
_KINDS = ("cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens", "reasoning_tokens")

#: (model_id, input, output) as revision 0003 seeded them.
_SEEDED = (
    ("mistral-small-3.2-24b-instruct-2506", "0.00000020", "0.00000060"),
    ("gpt-oss-120b", "0.00000015", "0.00000060"),
    ("qwen3-235b-a22b-instruct-2507", "0.00000090", "0.00000090"),
    ("gemma-3-27b-it", "0.00000025", "0.00000050"),
    ("llama-3.3-70b-instruct", "0.00000090", "0.00000090"),
    ("gpt-4o-mini", "0.00000015", "0.00000060"),
    ("claude-3-5-haiku-latest", "0.00000080", "0.00000400"),
)
_SEEDED_VALUES = ", ".join(f"('{m}', {cin}, {cout})" for m, cin, cout in _SEEDED)
_GONE = ("gemma-3-27b-it", "claude-3-5-haiku-latest")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    for name in _KINDS:
        op.add_column("usage_record", sa.Column(name, sa.BigInteger(), nullable=True))
    op.add_column("usage_record", sa.Column("provider", sa.String(80), nullable=True))
    op.add_column("usage_record", sa.Column("provider_cost", sa.Numeric(20, 10), nullable=True))
    op.add_column("usage_record", sa.Column("provider_cost_currency", sa.String(3), nullable=True))
    op.add_column("usage_record", sa.Column("provider_price_source", sa.String(80), nullable=True))
    op.create_check_constraint(
        "ck_usage_record_provider_cost",
        "usage_record",
        "num_nulls(provider_cost, provider_cost_currency, provider_price_source) IN (0, 3)",
    )

    own_price = (
        "SET credits_per_input = c.provider_cost_per_input * c.markup, "
        "credits_per_output = coalesce(c.provider_cost_per_output, 0) * c.markup "
        "WHERE c.provider_cost_per_input IS NOT NULL"
    )
    op.execute(f"UPDATE rate_cards c {own_price}")
    op.execute(
        f"UPDATE default_rate_card c {own_price} AND NOT EXISTS ("
        f"SELECT 1 FROM (VALUES {_SEEDED_VALUES}) AS v(model_id, cin, cout) "
        "WHERE v.model_id = c.model_id AND v.cin = c.provider_cost_per_input "
        "AND v.cout = c.provider_cost_per_output)"
    )
    op.execute(
        "UPDATE default_rate_card SET is_active = false "
        f"WHERE model_id IN ({', '.join(repr(m) for m in _GONE)})"
    )
    for table in _CARDS:
        op.drop_column(table, "provider_cost_per_input")
        op.drop_column(table, "provider_cost_per_output")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    for table in _CARDS:
        op.add_column(table, sa.Column("provider_cost_per_input", sa.Numeric(18, 8)))
        op.add_column(table, sa.Column("provider_cost_per_output", sa.Numeric(18, 8)))
    op.execute(
        "UPDATE default_rate_card c SET provider_cost_per_input = v.cin, "
        "provider_cost_per_output = v.cout, is_active = true "
        f"FROM (VALUES {_SEEDED_VALUES}) AS v(model_id, cin, cout) "
        "WHERE v.model_id = c.model_id "
        "AND c.credits_per_input = 0 AND c.credits_per_output = 0"
    )
    op.drop_constraint("ck_usage_record_provider_cost", "usage_record", type_="check")
    for name in (
        "provider_price_source",
        "provider_cost_currency",
        "provider_cost",
        "provider",
        *reversed(_KINDS),
    ):
        op.drop_column("usage_record", name)
