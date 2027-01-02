"""直接验证排队、重试和补偿交叠的边界。"""

import asyncio
import os
from uuid import uuid4

import httpx
import pytest

from hub import billing, knowledge
from hub.db import Row, one, rows, stores
from showcase import platform_server

# 依赖 verify.py 的临时项目和容器服务，直接本地 pytest 会跳过。
pytestmark = pytest.mark.skipif(
    not os.getenv("HUB_TEST", "").startswith("hub-test-"), reason="通过 verify.py 运行"
)
PATH = "/v1/chat/completions"


# 综合验证排队、同键冲突、各种超时、知识库缺项和线程补投顺序。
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
            # 建一条总超时 1 秒、只给 1 个名额的测试路由，方便稳定触发排队和超时。
            target = dict(provider="mock", model="primary")
            route = dict(name="timeline", timeout=1, slots=1, targets=[target])
            (await client.post("/lab/routes", json=route)).raise_for_status()
            # 给企业 B 建一个只能用这条路由的应用，后续请求都用它的密钥。
            created = (await client.post("/lab/apps/b?title=recovery")).json()
            policy = "/lab/apps/b/" + created["app"] + "/policy"
            (
                await client.post(policy, json=dict(routes="timeline", can_read=True))
            ).raise_for_status()
            client.headers["Authorization"] = "Bearer " + created["key"]

            # 发一次请求，可带幂等键和额外字段。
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

            # 用入站请求编号查记录，这样被 409 等拒绝的请求也能查到追踪信息。
            async def item(r: httpx.Response) -> Row:
                return (
                    (await client.get("/lab/record/" + r.headers["x-request-id"]))
                    .raise_for_status()
                    .json()
                )

            # 先发一个慢请求占住唯一名额，等它真正拿到名额后再发同键重试。
            key = uuid4().hex
            first = asyncio.create_task(send("E17", key, mock_chunk_ms=525))
            for _ in range(80):
                if await db.command("ZCARD", "slots:timeline"):
                    break
                await asyncio.sleep(0.01)
            # 同键处理中重发返回 409。
            conflict = await send("E17", key, mock_chunk_ms=525)
            assert conflict.status_code == 409
            # 第二个请求等完名额后只剩一半截止时间，在生成阶段超时返回 504。
            late = await send("E26", mock_chunk_ms=820)
            assert late.status_code == 504
            failure = await item(late)
            assert failure["end_reason"] == "generation_timeout"
            assert failure["attempts"][0]["result"] == "生成超时"
            assert failure["stages"]["等待名额"] > 0
            (await first).raise_for_status()
            (await send("E17", key, mock_chunk_ms=525)).raise_for_status()
            # 这一串三次入站分别是 200、409、200，只产生一次模型尝试和一笔 32 积分。
            trace = await item(conflict)
            assert [r["status"] for r in trace["requests"]] == [200, 409, 200]
            assert len(trace["attempts"]) == 1 and trace["cost"] == 32
            # 空请求体参数校验失败，入站记录也会带上 422。
            rejected = await client.post(PATH, json={})
            assert (await item(rejected))["inbound"]["status"] == 422
            # 首段延迟 1400ms 超过 1 秒总超时，结束原因记首段超时。
            early = await send("slow", mock_ttft_ms=1400)
            assert (await item(early))["end_reason"] == "first_timeout"
            # 人为塞一个占位成员把名额占满，新请求等不到名额，以排队超时结束
            # 且没有发往上游，预留额度应被释放。
            await db.command("ZADD", "slots:timeline", 9_999_999_999, "busy")
            queued = await send("wait")
            stalled = await item(queued)
            assert stalled["end_reason"] == "queue_timeout" and not stalled["attempts"]
            assert stalled["state"] == "released"
            await db.command("ZREM", "slots:timeline", "busy")
            # 请求没指定 library，默认读 manual 库；这两个问题在 manual 里没有对应条目。
            for q in ["请先告诉我保修期有多久？", "客户想预约上门安装，怎么处理？"]:
                reply = await send(q, knowledge=True)
                assert not (await item(reply))["sources"]
            # 同时问 E17 和 E99：命中 E17 条款，E99 缺失并在回答里提示转人工。
            partial = await send("E17 和 E99 怎么处理", knowledge=True)
            text = partial.json()["choices"][0]["message"]["content"]
            assert "E17" in text and "E99" in text and "未查到" in text
            # 同线程先发一笔模拟审计延迟的旧消息，再发新消息；补投后按业务顺序倒序返回。
            thread = uuid4().hex
            await send("old", thread=thread, mock_fault="audit")
            await send("new", thread=thread)
            await billing.deliver(db)
            await client.post("/lab/reconcile")
            reply = await client.get("/v1/threads/" + thread)
            assert [r["question"] for r in reply.json()] == ["new", "old"]

    asyncio.run(check())


# 并发执行两次 ingest 只有一个能拿到租约；向量化失败后重跑只补未保存批次。
def test_duplicate_worker_and_checkpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    # 假向量函数：记录每次请求的段数，第二次调用故意失败。
    async def fake(parts: list[str]) -> list[list[float]]:
        calls.append(len(parts))
        await asyncio.sleep(0.06)
        if len(calls) == 2:
            raise ValueError("第二批失败")
        return [[1.0, 0.0] for _ in parts]

    async def check() -> None:
        async with stores() as db:
            await db.setup()
            # 造 10 行手册并强制用真实向量编码器，走 build_vectors 检查点路径。
            v = await knowledge.upload(db, "b/restart", "E17 手册条目\n" * 10)
            async with db.pg.begin() as c:
                await rows(
                    c,
                    """UPDATE document_versions SET encoder='embedding-3'
                    WHERE version=:v""",
                    v=v,
                )
            monkeypatch.setattr(knowledge, "vectors", fake)
            # 两个并发 ingest 只有一个拿到租约；第一批 8 段成功后第二批 2 段失败。
            results = await asyncio.gather(
                knowledge.ingest(db, v, False),
                knowledge.ingest(db, v, False),
                return_exceptions=True,
            )
            assert sum(isinstance(e, ValueError) for e in results) == 1
            assert calls == [8, 2]
            # 重跑从检查点继续，只补算失败的 2 段；最终应写入 10 条切片。
            await knowledge.ingest(db, v, False)
            assert calls == [8, 2, 2]
            async with db.pg.connect() as c:
                n = await one(
                    c, "SELECT count(*) AS n FROM document_chunks WHERE version=:v", v=v
                )
                assert n["n"] == 10

    asyncio.run(check())


# 工作台端到端：同 UUID 重复生成回放同一业务编号，引用只限本工单可查，审计补投出历史。
def test_desk_integration(monkeypatch: pytest.MonkeyPatch) -> None:
    token = uuid4().hex
    monkeypatch.setenv("HUB_ADMIN_TOKEN", token)

    async def check() -> None:
        async with (
            platform_server() as url,
            httpx.AsyncClient(base_url=url, trust_env=False) as c,
        ):
            admin = {"X-Console": token}
            # 页面里不能泄露演示应用的密钥。
            assert "demo-aftercare" not in (await c.get("/desk")).text
            # 用第一条工单和前端生成的 UUID 生成草稿，应返回完整流式回答。
            case = (await c.get("/desk/cases")).json()[0]
            body = dict(key=str(uuid4()), question=case["question"])
            reply = await c.post("/desk/1028/draft", json=body)
            assert "[DONE]" in reply.raise_for_status().text and "型号" in reply.text
            rid = reply.headers["X-Operation-ID"]
            # 用同一个 UUID 再请求一次，业务编号不变，说明幂等回放生效。
            again = await c.post("/desk/1028/draft", json=body)
            assert rid == again.headers["X-Operation-ID"]
            # 本工单能查引用；把同一业务编号换成别的工单号查就返回 404。
            info = await c.get("/desk/1028/reference/" + rid)
            assert "型号" in info.json()["sources"][0]["content"]
            assert (await c.get("/desk/1027/reference/" + rid)).status_code == 404
            assert (await c.get("/desk/1026/reference/" + rid)).status_code == 404
            # 管理记录里应看到两次入站但只结算一笔，应用和 thread 都对得上。
            trace = (await c.get("/lab/record/" + rid, headers=admin)).json()
            assert len(trace["requests"]) == 2 and trace["cost"] > 0
            assert trace["app"] == "aftercare-a" and trace["thread"] == "desk-1028"
            # 诊断页的重放计数至少为 1。
            metrics = await c.get("/lab/diagnostics?app=aftercare-a", headers=admin)
            assert metrics.raise_for_status().json()["counts"]["replay"] >= 1
            # 补投审计后，这张工单的历史能查到一条回答。
            assert (await c.post("/lab/reconcile", headers=admin)).is_success
            assert len((await c.get("/desk/1028/history")).json()) == 1
            # 企业 A 和企业 B 均为新版通过 20 题、旧版 14 题。跨企业查询返回 404。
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
