"""从同一张工单验证发布、复合问题、任务和账本。"""

import asyncio
import os
from uuid import uuid4

import httpx
import pytest

from hub import corpus, knowledge
from hub.db import Row, stores
from showcase import platform_server

pytestmark = pytest.mark.skipif(
    not os.getenv("HUB_TEST", "").startswith("hub-test-"), reason="使用 verify.py"
)


def auth(app: str) -> dict[str, str]:
    return {"Authorization": "Bearer demo-" + app}


def test_targeted_release(monkeypatch: pytest.MonkeyPatch) -> None:
    token = uuid4().hex
    monkeypatch.setenv("HUB_ADMIN_TOKEN", token)

    async def check() -> None:
        async with (
            platform_server() as url,
            httpx.AsyncClient(base_url=url, trust_env=False) as c,
            stores() as db,
        ):

            async def read(app: str, query: str = "E17") -> Row:
                r = await c.post(
                    "/v1/retrieve",
                    headers=auth(app),
                    json=dict(query=query, library="handbook"),
                )
                return r.raise_for_status().json()

            staff = "aftercare-a"
            old = await read(staff)
            other = await read("aftercare-b")
            assert (await read("trainer"))["version"] == old["version"]
            assert (await read("trainer3"))["version"] == old["version"]
            book = corpus.editions("a")[1].replace("报错照片", "完整的报错照片")
            v = await knowledge.upload(db, "a/handbook", book)
            await knowledge.ingest(db, v, False)
            path = f"/lab/documents/a/{v}/"

            async def action(name: str, people: list[str]) -> httpx.Response:
                return await c.post(
                    path + name + "?library=handbook",
                    headers={"X-Console": token},
                    json={"readers": people},
                )

            assert (await action("preview", ["sales"])).status_code == 422
            assert (await action("preview", ["trainer", "trainer2"])).is_success
            assert (await read("trainer"))["version"] == v
            assert (await read("trainer2"))["version"] == v
            for app in [staff, "trainer3", "support"]:
                assert (await read(app))["version"] == old["version"]
            assert (await read("aftercare-b"))["version"] == other["version"]
            assert (await action("withdraw", [])).is_success
            assert (await read("trainer"))["version"] == old["version"]
            assert (await action("publish", [])).is_success
            assert (await read(staff))["version"] == v
            assert (await read("aftercare-b"))["version"] == other["version"]
            # 让其他测试继续使用内置两版，不依赖 pytest 执行顺序。
            async with db.pg.begin() as conn:
                from hub.db import rows

                await rows(
                    conn,
                    "UPDATE documents SET active=:v WHERE tenant='a/handbook'",
                    v=old["version"],
                )

    asyncio.run(check())


def test_unseen_queries() -> None:
    async def check() -> None:
        async with (
            platform_server() as url,
            httpx.AsyncClient(base_url=url, trust_env=False) as c,
        ):
            cases: list[tuple[str, list[str], list[str]]] = [
                ("退货要带什么，退款进度怎么看？", ["包装照片", "退款详情"], []),
                ("E17 怎么办？可以开票吗", ["报错照片", "申请发票"], []),
                ("机器坏了能免费修几年？", ["保修两年"], []),
                ("E17 和 E99 怎么处理，另外能延保吗", ["报错照片"], ["e99", "延保"]),
                ("退货运费谁承担", [], ["运费"]),
                ("用户想要清洗机器", [], ["清洗"]),
            ]
            for query, want, missing in cases:
                r = await c.post(
                    "/v1/retrieve",
                    headers=auth("aftercare-a"),
                    json=dict(query=query, library="handbook"),
                )
                d = r.raise_for_status().json()
                assert corpus.grade(query, want, d["data"])["correct"], query
                assert sorted(d["missing"]) == sorted(missing), query

    asyncio.run(check())


def test_run_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    token = uuid4().hex
    monkeypatch.setenv("HUB_ADMIN_TOKEN", token)

    async def check() -> None:
        async with (
            platform_server() as url,
            httpx.AsyncClient(base_url=url, trust_env=False, timeout=15) as c,
        ):
            admin = {"X-Console": token}
            agent = auth("agent-a")
            path = "/v1/chat/completions"

            async def new(**limits: int) -> str:
                r = await c.post(
                    "/v1/runs", json={"title": "试算", **limits}, headers=agent
                )
                return str(r.raise_for_status().json()["run_id"])

            def body(rid: str) -> Row:
                return dict(
                    model="smart-chat",
                    run_id=rid,
                    step="预算对照",
                    messages=[dict(role="user", content="E17")],
                    mock_ttft_ms=3,
                    mock_chunk_ms=50,
                )

            rid = await new(budget=256)
            pair = await asyncio.gather(
                *(c.post(path, headers=agent, json=body(rid)) for _ in range(2))
            )
            assert sorted(r.status_code for r in pair) == [200, 402]
            info = "/v1/runs/" + rid
            assert (await c.get(info, headers=auth("support"))).status_code == 404
            assert (
                await c.post(
                    info + "/finish", headers=agent, json=dict(status="cancelled")
                )
            ).is_success
            assert (
                await c.post(path, headers=agent, json=body(rid))
            ).status_code == 409
            assert (await c.get(info, headers=agent)).json()["cost"] == 32
            for limits in [dict(token_limit=128), dict(call_limit=1)]:
                task = await new(**limits)
                h = agent | {"Idempotency-Key": uuid4().hex}
                for _ in range(2):
                    assert (await c.post(path, headers=h, json=body(task))).is_success
                assert (
                    await c.post(path, headers=agent, json=body(task))
                ).status_code == 429
            settings = "/lab/limits/a"
            try:
                await c.post(settings, headers=admin, json=dict(service_floor=100000))
                plan = body("") | {"step": ""}
                assert (
                    await c.post(path, headers=auth("sales"), json=plan)
                ).status_code == 402
                assert (
                    await c.post(path, headers=auth("support"), json=plan)
                ).is_success
                await c.post(settings, headers=admin, json=dict(month_limit=1))
                assert (
                    await c.post(path, headers=auth("support"), json=plan)
                ).status_code == 402
            finally:
                await c.post(settings, headers=admin, json={})

    asyncio.run(check())


def test_agent_flow() -> None:
    async def check() -> None:
        async with (
            platform_server() as url,
            httpx.AsyncClient(base_url=url, trust_env=False, timeout=14) as c,
        ):
            for budget, n in [(512, 3), (256, 1)]:
                r = await c.post("/desk/agent/start", params=dict(budget=budget))
                rid = r.raise_for_status().json()["run_id"]
                result = await c.post(f"/desk/agent/{rid}/execute")
                detail = (
                    await c.get("/v1/runs/" + rid, headers=auth("agent-a"))
                ).json()
                assert len(detail["steps"]) == n and detail["cost"] == n * 32, detail
                if n == 3:
                    assert "签收 30 天" in result.json()["reply"]
                    assert detail["status"] == "completed"
                else:
                    assert detail["status"] == "failed"
                assert detail["held"] == 0

    asyncio.run(check())


def test_new_bills_while_paging(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = {"X-Console": uuid4().hex}
    monkeypatch.setenv("HUB_ADMIN_TOKEN", admin["X-Console"])

    async def check() -> None:
        async with (
            platform_server() as url,
            httpx.AsyncClient(base_url=url, trust_env=False, timeout=10) as c,
        ):

            async def insert() -> str:
                r = await c.post(
                    "/v1/chat/completions",
                    headers=auth("aftercare-b"),
                    json=dict(
                        model="smart-chat",
                        mock_ttft_ms=0,
                        mock_chunk_ms=0,
                        messages=[dict(role="user", content="E17")],
                    ),
                )
                return r.raise_for_status().headers["X-Operation-ID"]

            ids = [await insert() for _ in range(22)]
            first = (
                (await c.get("/lab/overview?app=aftercare-b", headers=admin))
                .raise_for_status()
                .json()
            )
            assert first["more"]
            await insert()
            second = (
                (
                    await c.get(
                        "/lab/overview",
                        headers=admin,
                        params=dict(
                            app="aftercare-b", page=2, before=first["next_cursor"]
                        ),
                    )
                )
                .raise_for_status()
                .json()
            )
            combined = [x["rid"] for x in first["records"] + second["records"]]
            assert combined[:22] == ids[::-1]

    asyncio.run(check())


def test_task_failure_settles_once() -> None:
    async def check() -> None:
        async with (
            platform_server() as url,
            httpx.AsyncClient(base_url=url, trust_env=False, timeout=12) as c,
        ):
            rid = (
                (await c.post("/desk/agent/start")).raise_for_status().json()["run_id"]
            )
            await c.post(f"/desk/agent/{rid}/execute?interrupt=true")

            async def lookup() -> Row:
                r = await c.get("/v1/runs/" + rid, headers=auth("agent-a"))
                return r.raise_for_status().json()

            d = await lookup()
            assert d["status"] == "failed" and d["held"] == 256 and d["cost"] == 64
            async with stores() as db:
                from hub import billing

                await billing.reconcile_pending(db)
                await billing.reconcile_pending(db)
            d = await lookup()
            assert d["held"] == 0 and d["cost"] == 82 and d["used"] == 82

    asyncio.run(check())
