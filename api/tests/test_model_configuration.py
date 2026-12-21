"""The workspace's model configuration, as a member and an agent read it (task 968ae858).

What it must hold: a member and an agent read the same values; the basis it
reports is the one a call is metered on; no key, ciphertext or URL reaches
the answer; another workspace's choice never shows; and the autonomous work
it lists is every worker job that calls a model.
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path

from httpx import ASGITransport, AsyncClient

from mycelium_api.main import app
from mycelium_core.crypto import encrypt_secret
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.models.billing import CostBasis
from mycelium_core.models.org_embedder_provider import OrgEmbedderProvider
from mycelium_core.models.org_llm_provider import OrgLLMProvider
from mycelium_core.services import agent_tokens as tokens_svc
from mycelium_core.services import ai_assistants as ai_svc
from mycelium_core.services import llm_resolver
from mycelium_core.services import memberships as mem_svc
from mycelium_core.services import workspace_configuration as config_svc
from mycelium_core.services.auth import signup

_LLM_KEY = "sk-llm-secret-968ae858"
_EMB_KEY = "sk-emb-secret-968ae858"
_URL = "https://user:pw-in-url@llm.example.test/v1"


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


def _h(token: str, org: uuid.UUID, role: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "X-Workspace-Id": str(org),
        "X-Workspace-Role": role,
    }


async def test_member_and_agent_read_the_billed_choice_and_no_secret() -> None:
    owner_email, member_email = _email(), _email()
    async with admin_session() as s:
        a = await signup(s, email=owner_email, password="pw-strong-123", org_name="MODELS")
        b = await signup(s, email=member_email, password="pw-strong-123", org_name="OTHER")
    async with tenant_session(str(a.org_id), str(a.user_id)) as s:
        s.add(
            OrgLLMProvider(
                org_id=a.org_id,
                provider="scaleway",
                model="some-instruct",
                api_key_ciphertext=encrypt_secret(_LLM_KEY),
                base_url=_URL,
                is_active=True,
            )
        )
        s.add(
            OrgEmbedderProvider(
                org_id=a.org_id,
                provider="scaleway",
                model="some-embed",
                api_key_ciphertext=encrypt_secret(_EMB_KEY),
                base_url=_URL,
                is_active=True,
            )
        )
        await mem_svc.add_member(
            s, org_id=a.org_id, actor_id=a.user_id, email=member_email, role="member"
        )
        made = await ai_svc.create_assistant(
            s, org_id=a.org_id, actor_id=a.user_id, label="Claude", scope=["billing:read"]
        )
        raw = (
            await tokens_svc.mint(
                s,
                org_id=a.org_id,
                actor_id=a.user_id,
                name="rest",
                scope="cli",
                assistant_id=made.assistant.id,
            )
        ).raw
        _, metered_on = await llm_resolver.resolve_provider(s, a.org_id)
    assert a.token and b.token

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        member = await c.get(
            "/billing/model-configuration", headers=_h(b.token, a.org_id, "member")
        )
        agent = await c.get("/billing/model-configuration", headers=_h(raw, a.org_id, "member"))
        elsewhere = await c.get(
            "/billing/model-configuration", headers=_h(b.token, b.org_id, "owner")
        )
    assert member.status_code == 200, member.text
    assert agent.status_code == 200, agent.text
    assert agent.json() == member.json()

    got = member.json()
    assert got["llm"]["provider"] == "scaleway"
    assert got["llm"]["model"] == "some-instruct"
    assert got["llm"]["basis"] == CostBasis.byok == metered_on
    assert got["embedder"]["hosted_provider"] == "scaleway"
    assert got["embedder"]["hosted_basis"] == CostBasis.byok
    work = {w["job"]: w for w in got["autonomous"]}
    assert work["revision_summary"]["spends_tokens"] is True
    assert work["search_embedding"]["spends_tokens"] is True
    # The test settings leave the garden loop off: on is false, so nothing billed.
    assert work["kg_extraction"]["on"] is False
    assert work["kg_extraction"]["spends_tokens"] is False

    for text in (member.text, agent.text):
        for secret in (_LLM_KEY, _EMB_KEY, "pw-in-url", "llm.example.test", "ciphertext"):
            assert secret not in text, secret

    assert elsewhere.status_code == 200, elsewhere.text
    other = elsewhere.json()
    assert other["llm"]["basis"] == CostBasis.local
    assert other["embedder"]["hosted_provider"] is None
    assert not any(w["spends_tokens"] for w in other["autonomous"])


_WORKER = Path(__file__).resolve().parents[2] / "worker" / "src" / "mycelium_worker"
# A worker job calls a model when it resolves one, or reaches a service that
# does: the resolvers, the embedder, the KG extraction pass, the responder.
# What it does not see: a job that reaches a model only through a service
# not named here (the search backfills embed through note_search); those are
# mapped by hand below and kept by the last assertion.
_CALLS_A_MODEL = re.compile(
    r"resolve_llm|resolve_provider|resolve_hosted_embedder|get_embedder|embed_texts"
    r"|_kg_extraction_pass|responder_svc\.draft"
)
# Which declared work each such job is, and the jobs that call a model only
# when a person asks (a message to the assistant), which are not autonomous.
_JOB_IS = {
    "revisions_summary": config_svc.REVISION_SUMMARY,
    "garden": config_svc.KG_EXTRACTION,
    "email_responder": config_svc.EMAIL_DRAFTING,
    "embedding_migration": config_svc.SEARCH_EMBEDDING,
    "note_search_backfill": config_svc.SEARCH_EMBEDDING,
    "task_search_backfill": config_svc.SEARCH_EMBEDDING,
}
_ON_A_PERSONS_ASK = {"telegram_assistant"}


def test_every_worker_job_that_calls_a_model_is_declared() -> None:
    # The instrument first: it must find the jobs known to call a model.
    calling = {p.stem for p in _WORKER.glob("*.py") if _CALLS_A_MODEL.search(p.read_text())}
    assert {"revisions_summary", "garden", "embedding_migration"} <= calling, calling
    undeclared = calling - set(_JOB_IS) - _ON_A_PERSONS_ASK
    assert not undeclared, f"declare these in AUTONOMOUS_MODEL_WORK: {sorted(undeclared)}"
    assert set(_JOB_IS.values()) == set(config_svc.AUTONOMOUS_MODEL_WORK)
