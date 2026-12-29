"""直接验证排队、重试和补偿交叠的边界。"""

import asyncio
import os
from uuid import uuid4

import httpx
import pytest

from hub import billing, knowledge
from hub.db import Row, one, rows, stores
from showcase import platform_server

pytestmark = pytest.mark.skipif(
    not os.getenv("HUB_TEST", "").startswith("hub-test-"), reason="通过 verify.py 运行"
)
PATH = "/v1/chat/completions"


def test_wait_and_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    token = uuid4().hex
    monkeypatch.setenv("HUB_ADMIN_TOKEN", token)

    async def check() -> None:
        async with (
            platform_server() as url,
            stores() as db,
            httpx.AsyncClient(
                base_url=url, headers={"X-Console": token}, trust_env=False
            ) as client,
        ):
            target = dict(provider="mock", model="primary")
            route = dict(name="timeline", timeout=1, slots=1, targets=[target])
            (await client.post("/lab/routes", json=route)).raise_for_status()
            created = (await client.post("/lab/apps/b?title=recovery")).json()
            policy = "/lab/apps/b/" + created["app"] + "/policy"
            (
                await client.post(policy, json=dict(routes="timeline", can_read=True))
            ).raise_for_status()
            client.headers["Authorization"] = "Bearer " + created["key"]

            async def send(q: str, key: str = "", **options: object) -> httpx.Response:
                body: Row = dict(
                    model="timeline",
                    messages=[dict(role="user", content=q)],
                    mock_chunk_ms=5,
                    mock_ttft_ms=5,
                )
                return await client.post(
                    PATH,
                    json=body | options,
                    headers={"Idempotency-Key": key or uuid4().hex},
                )

            async def item(r: httpx.Response) -> Row:
                return (
                    (await client.get("/lab/record/" + r.headers["x-request-id"]))
                    .raise_for_status()
                    .json()
                )

            key = uuid4().hex
            first = asyncio.create_task(send("E17", key, mock_chunk_ms=525))
            for _ in range(80):
                if await db.command("ZCARD", "slots:timeline"):
                    break
                await asyncio.sleep(0.01)
            conflict = await send("E17", key, mock_chunk_ms=525)
            assert conflict.status_code == 409
            late = await send("E26", mock_chunk_ms=820)
            assert late.status_code == 504
            failure = await item(late)
            assert failure["end_reason"] == "generation_timeout"
            assert failure["attempts"][0]["result"] == "生成超时"
            assert failure["stages"]["等待名额"] > 0
            (await first).raise_for_status()
            (await send("E17", key, mock_chunk_ms=525)).raise_for_status()
            trace = await item(conflict)
            assert [r["status"] for r in trace["requests"]] == [200, 409, 200]
            assert len(trace["attempts"]) == 1 and trace["cost"] == 32
            rejected = await client.post(PATH, json={})
            assert (await item(rejected))["inbound"]["status"] == 422
            early = await send("slow", mock_ttft_ms=1400)
            assert (await item(early))["end_reason"] == "first_timeout"
            await db.command("ZADD", "slots:timeline", 9_999_999_999, "busy")
            queued = await send("wait")
            stalled = await item(queued)
            assert stalled["end_reason"] == "queue_timeout" and not stalled["attempts"]
            assert stalled["state"] == "released"
            await db.command("ZREM", "slots:timeline", "busy")
            for q in ["请先告诉我保修期有多久？", "客户想预约上门安装，怎么处理？"]:
                reply = await send(q, knowledge=True)
                assert not (await item(reply))["sources"]
            partial = await send("E17 和 E99 怎么处理", knowledge=True)
            text = partial.json()["choices"][0]["message"]["content"]
            assert "E17" in text and "E99" in text and "未查到" in text
            thread = uuid4().hex
            await send("old", thread=thread, mock_fault="audit")
            await send("new", thread=thread)
            await billing.deliver(db)
            await client.post("/lab/reconcile")
            reply = await client.get("/v1/threads/" + thread)
            assert [r["question"] for r in reply.json()] == ["new", "old"]

    asyncio.run(check())


def test_duplicate_worker_and_checkpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    async def fake(parts: list[str]) -> list[list[float]]:
        calls.append(len(parts))
        await asyncio.sleep(0.06)
        if len(calls) == 2:
            raise ValueError("第二批失败")
        return [[1.0, 0.0] for _ in parts]

    async def check() -> None:
        async with stores() as db:
            await db.setup()
            v = await knowledge.upload(db, "b/restart", "E17 手册条目\n" * 10)
            async with db.pg.begin() as c:
                await rows(
                    c,
                    """UPDATE document_versions SET encoder='embedding-3'
                    WHERE version=:v""",
                    v=v,
                )
            monkeypatch.setattr(knowledge, "vectors", fake)
            results = await asyncio.gather(
                knowledge.ingest(db, v, False),
                knowledge.ingest(db, v, False),
                return_exceptions=True,
            )
            assert sum(isinstance(e, ValueError) for e in results) == 1
            assert calls == [8, 2]
            await knowledge.ingest(db, v, False)
            assert calls == [8, 2, 2]
            async with db.pg.connect() as c:
                n = await one(
                    c, "SELECT count(*) AS n FROM document_chunks WHERE version=:v", v=v
                )
                assert n["n"] == 10

    asyncio.run(check())


def test_desk_integration(monkeypatch: pytest.MonkeyPatch) -> None:
    token = uuid4().hex
    monkeypatch.setenv("HUB_ADMIN_TOKEN", token)

    async def check() -> None:
        async with (
            platform_server() as url,
            httpx.AsyncClient(base_url=url, trust_env=False) as c,
        ):
            admin = {"X-Console": token}
            assert "demo-aftercare" not in (await c.get("/desk")).text
            case = (await c.get("/desk/cases")).json()[0]
            body = dict(key=str(uuid4()), question=case["question"])
            reply = await c.post("/desk/1028/draft", json=body)
            assert "[DONE]" in reply.raise_for_status().text and "型号" in reply.text
            rid = reply.headers["X-Operation-ID"]
            again = await c.post("/desk/1028/draft", json=body)
            assert rid == again.headers["X-Operation-ID"]
            info = await c.get("/desk/1028/reference/" + rid)
            assert "型号" in info.json()["sources"][0]["content"]
            assert (await c.get("/desk/1027/reference/" + rid)).status_code == 404
            assert (await c.get("/desk/1026/reference/" + rid)).status_code == 404
            trace = (await c.get("/lab/record/" + rid, headers=admin)).json()
            assert len(trace["requests"]) == 2 and trace["cost"] > 0
            assert trace["app"] == "aftercare-a" and trace["thread"] == "desk-1028"
            metrics = await c.get("/lab/diagnostics?app=aftercare-a", headers=admin)
            assert metrics.raise_for_status().json()["counts"]["replay"] >= 1
            assert (await c.post("/lab/reconcile", headers=admin)).is_success
            assert len((await c.get("/desk/1028/history")).json()) == 1
            for tenant in ("a", "b"):
                path = "/lab/documents/" + tenant + "?library=handbook"
                doc = (await c.get(path, headers=admin)).json()
                old = doc["versions"][-1]["version"]
                params = {"version": doc["active"], "baseline": old}
                answer = await c.get(
                    "/lab/quality/" + tenant, params=params, headers=admin
                )
                assert answer.json()["current"]["passed"] == 20
                assert answer.json()["baseline"]["passed"] == 14
                other = "b" if tenant == "a" else "a"
                invalid = await c.get(
                    "/lab/quality/" + other, params=params, headers=admin
                )
                assert invalid.status_code == 404

    asyncio.run(check())
