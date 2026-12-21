import asyncio
import os
import re
import sys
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
sys.path.insert(0, os.getcwd())

from _fake_embedder import FakeEmbedder
from sqlalchemy import event

from mycelium_core import db
from mycelium_core.embedder import set_embedder_override
from mycelium_core.models.memory_blob import MemoryBlob
from mycelium_core.services import memory

org_s, user_s, *ps = open(os.environ["PERF_IDS"]).read().split()
ORG, USER = uuid.UUID(org_s), uuid.UUID(user_s)
NEW = memory._project_pred


def old_pred(project_id):  # the scalar-only predicate of 8d8d3452
    if isinstance(project_id, memory._AnyProject):
        from sqlalchemy import true

        return true()
    if project_id is None:
        return MemoryBlob.project_id.is_(None)
    return MemoryBlob.project_id == project_id


async def run(label: str, project: uuid.UUID, query: str) -> None:
    captured: list[tuple[str, tuple]] = []
    eng = db.get_engine()

    def grab(conn, cursor, statement, parameters, context, executemany):
        if (
            "FROM memory_blobs" in statement
            and ("plainto_tsquery" in statement or "<#>" in statement)
            and "EXPLAIN" not in statement
        ):
            captured.append((statement, parameters))

    event.listen(eng.sync_engine, "before_cursor_execute", grab)
    try:
        async with db.tenant_session(str(ORG), str(USER)) as s:
            await memory.retrieve(
                s,
                org_id=ORG,
                actor_id=USER,
                project_id=project,
                query=query,
                operation_id=f"perf-{uuid.uuid4().hex[:6]}",
                limit=10,
                humus=False,
            )
            raw = (await s.connection()).sync_connection.connection.driver_connection
            for stmt, params in captured:
                kind = (
                    "dense"
                    if "<#>" in stmt
                    else ("lex_exact" if "'simple'" in stmt else "lex_stem")
                )
                await raw.execute("SET LOCAL hnsw.iterative_scan = strict_order")
                plan = await raw.fetch("EXPLAIN (ANALYZE, BUFFERS, COSTS OFF) " + stmt, *params)
                lines = [r[0] for r in plan]
                total = [ln for ln in lines if "Execution Time" in ln]
                nodes = [
                    ln.strip()
                    for ln in lines
                    if re.search(r"Scan|SubPlan|Join|Filter: .*project|Index Cond", ln)
                ]
                print(f"=== {label} {kind} {total}")
                for n in nodes[:14]:
                    print("   ", n[:200])
    finally:
        event.remove(eng.sync_engine, "before_cursor_execute", grab)


async def main() -> None:
    set_embedder_override(FakeEmbedder)
    scalar_project = uuid.UUID(ps[0])  # 2000 scalar members, no tag members
    tag_project = uuid.UUID(ps[2])  # 2000 tag members at the NULL perimeter
    q = "w17 w42"
    memory._project_pred = old_pred
    await run("OLD scalar-project", scalar_project, q)
    memory._project_pred = NEW
    await run("NEW scalar-project", scalar_project, q)
    await run("NEW tag-project", tag_project, q)


asyncio.run(main())
