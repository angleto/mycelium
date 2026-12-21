"""The refusal of a write with no worker tells the browser extension to
update itself (task 06283377, docs/adr/0115).

``credential_is_browser_extension(subject)``
    True exactly when ``subject`` is an agent token minted for the browser
    extension: bound to an assistant whose provider is
    ``mycelium-extension``, which the device ceremony writes on the
    extension's path and nowhere else (migration 0014 scoped its revocation
    by the same value). ``tenant_session`` asks it only when the database
    has refused a write on a task for naming no worker, to word that
    refusal for the client that met it: an extension older than 2.6.5
    opens no worker and shows the server's sentence as it comes. SECURITY
    DEFINER because an account-bound token's row lives in the workspace it
    was minted in, which is not necessarily the one being written.

    A boolean rather than the provider: a member reads other credentials'
    ids in the activity log, and the function answers about any id it is
    given, so it says no more than which of them are a browser.

Revision ID: 0083
Revises: 0082
Create Date: 2026-12-11
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0083"
down_revision: str | None = "0082"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SIGNATURE = "public.credential_is_browser_extension(uuid)"

_FUNCTION = """
CREATE FUNCTION public.credential_is_browser_extension(p_subject uuid)
    RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $fn$
    SELECT EXISTS (
        SELECT 1
          FROM agent_tokens t
          JOIN ai_assistants a ON a.id = t.assistant_id
         WHERE t.id = p_subject
           AND a.provider = 'mycelium-extension')
$fn$
"""


def upgrade() -> None:
    op.execute(_FUNCTION)
    op.execute(f"REVOKE ALL ON FUNCTION {_SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {_SIGNATURE} TO mycelium_app")


def downgrade() -> None:
    op.execute(f"DROP FUNCTION IF EXISTS {_SIGNATURE}")
