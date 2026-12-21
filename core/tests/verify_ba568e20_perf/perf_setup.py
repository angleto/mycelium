import asyncio
import os
import uuid

os.environ.setdefault("MYCELIUM_JWT_SECRET", "test-only-secret-min-32-bytes-aaaaaaaaaa")
os.environ.setdefault("MYCELIUM_SECRET_KEY", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
os.environ.setdefault("MYCELIUM_ISSUER_KEY_PEPPER", "test-only-issuer-key-pepper-aaaaaaaaaaaa")
os.environ.setdefault(
    "MYCELIUM_DATABASE_URL",
    "postgresql+asyncpg://mycelium_app:mycelium_app@localhost:5520/mycelium",
)
os.environ.setdefault(
    "MYCELIUM_DATABASE_URL_SYNC", "postgresql+psycopg://mycelium:mycelium@localhost:5520/mycelium"
)
os.environ.setdefault("MYCELIUM_DB_APP_PASSWORD", "mycelium_app")

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.services import taxonomy
from mycelium_core.services.auth import signup


async def main() -> None:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="PERF",
        )
    org, user = r.org_id, r.user_id
    ps = []
    async with tenant_session(str(org), str(user)) as s:
        for i in range(10):
            ps.append(
                (await taxonomy.create_project(s, org_id=org, actor_id=user, name=f"Perf{i}")).id
            )
    # a one-off timing script, run by hand: a blocking write once, at the end
    with open(os.environ["PERF_IDS"], "w") as f:  # noqa: ASYNC230
        f.write(f"{org} {user} {' '.join(map(str, ps))}\n")
    print(org, user, ps)


asyncio.run(main())
