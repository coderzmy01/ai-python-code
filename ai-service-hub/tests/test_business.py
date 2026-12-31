"""从同一张工单验证发布、复合问题、任务和账本。"""

import asyncio
import os
from uuid import uuid4

import httpx
import pytest

from hub import corpus, knowledge
from hub.db import Row, stores
from showcase import platform_server

# 只在 verify.py 创建的临时项目里运行，直接 pytest 会跳过，避免污染课堂库。
pytestmark = pytest.mark.skipif(
    not os.getenv("HUB_TEST", "").startswith("hub-test-"), reason="使用 verify.py"
)


# 演示应用的 Bearer 请求头。
def auth(app: str) -> dict[str, str]:
    return {"Authorization": "Bearer demo-" + app}


# 验收按名单试用：名单内主管看到试用版，撤回恢复旧版，全量后全员新版且不影响企业 B。
def test_targeted_release(monkeypatch: pytest.MonkeyPatch) -> None:
    # 给本次测试进程设一个随机管理员令牌，供管理接口使用。
    token = uuid4().hex
    monkeypatch.setenv("HUB_ADMIN_TOKEN", token)

    async def check() -> None:
        async with (
            platform_server() as url,
            httpx.AsyncClient(base_url=url, trust_env=False) as c,
            stores() as db,
        ):
            # 用不同应用身份检索同一问题，返回各自生效的版本和命中。
            async def read(app: str, query: str = "E17") -> Row:
                r = await c.post(
                    "/v1/retrieve",
                    headers=auth(app),
                    json=dict(query=query, library="handbook"),
                )
                return r.raise_for_status().json()

            # 记录发布前客服和企业 B 的版本作为基准；未在名单里的主管也读旧版。
            staff = "aftercare-a"
            old = await read(staff)
            other = await read("aftercare-b")
            assert (await read("trainer"))["version"] == old["version"]
            assert (await read("trainer3"))["version"] == old["version"]
            # 用完整版改出一个可区分的新版本，上传并同步切片完成。
            book = corpus.editions("a")[1].replace("报错照片", "完整的报错照片")
            v = await knowledge.upload(db, "a/handbook", book)
            await knowledge.ingest(db, v, False)
            path = f"/lab/documents/a/{v}/"

            # 统一调管理接口执行试用、撤回或发布，名单随请求提交。
            async def action(name: str, people: list[str]) -> httpx.Response:
                return await c.post(
                    path + name + "?library=handbook",
                    headers={"X-Console": token},
                    json={"readers": people},
                )

            # 销售没有手册读权限，放进试用名单应被 422 拒绝。
            assert (await action("preview", ["sales"])).status_code == 422
            assert (await action("preview", ["trainer", "trainer2"])).is_success
            # 只有名单内的两位主管读新版，其他应用和企业 B 保持原版本。
            assert (await read("trainer"))["version"] == v
            assert (await read("trainer2"))["version"] == v
            for app in [staff, "trainer3", "support"]:
                assert (await read(app))["version"] == old["version"]
            assert (await read("aftercare-b"))["version"] == other["version"]
            # 撤回后回到旧版；全量发布后企业 A 的客服读新版，企业 B 不受影响。
            assert (await action("withdraw", [])).is_success
            assert (await read("trainer"))["version"] == old["version"]
            assert (await action("publish", [])).is_success
            assert (await read(staff))["version"] == v
            assert (await read("aftercare-b"))["version"] == other["version"]
            # 恢复原生效版本，让其他测试继续使用内置两版，不依赖执行顺序。
            async with db.pg.begin() as conn:
                from hub.db import rows

                await rows(
                    conn,
                    "UPDATE documents SET active=:v WHERE tenant='a/handbook'",
                    v=old["version"],
                )

    asyncio.run(check())


# 用 6 条没进固定评测集的问法验证泛化：复合问题凑齐依据，越界项进缺失列表。
def test_unseen_queries() -> None:
    async def check() -> None:
        async with (
            platform_server() as url,
            httpx.AsyncClient(base_url=url, trust_env=False) as c,
        ):
            # 每条是（问题、期望命中的关键词、期望缺失的意图），覆盖口语、双条款和拒答。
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
                # 命中片段要不多不少，缺失意图列表也要完全一致。
                assert sorted(d["missing"]) == sorted(missing), query

    asyncio.run(check())


# 验证任务级积分、Token、调用次数上限，以及企业月预算和保底额度对任务的约束。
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

            # 创建任务并返回 run_id，可覆盖默认限额。
            async def new(**limits: int) -> str:
                r = await c.post(
                    "/v1/runs", json={"title": "试算", **limits}, headers=agent
                )
                return str(r.raise_for_status().json()["run_id"])

            # 构造同一任务下的单步请求；两次并发都不带幂等键，各算一笔新业务。
            def body(rid: str) -> Row:
                return dict(
                    model="smart-chat",
                    run_id=rid,
                    step="预算对照",
                    messages=[dict(role="user", content="E17")],
                    mock_ttft_ms=3,
                    mock_chunk_ms=50,
                )

            # 预算 256 刚好够一笔预留，两笔并发只能成功一笔，另一笔 402。
            rid = await new(budget=256)
            pair = await asyncio.gather(
                *(c.post(path, headers=agent, json=body(rid)) for _ in range(2))
            )
            assert sorted(r.status_code for r in pair) == [200, 402]
            # 其他应用查这个任务的汇总返回 404，不暴露别的租户任务。
            info = "/v1/runs/" + rid
            assert (await c.get(info, headers=auth("support"))).status_code == 404
            # 取消任务后再发新步骤被 409 拒绝；先前完成的 32 积分保留。
            assert (
                await c.post(
                    info + "/finish", headers=agent, json=dict(status="cancelled")
                )
            ).is_success
            assert (
                await c.post(path, headers=agent, json=body(rid))
            ).status_code == 409
            assert (await c.get(info, headers=agent)).json()["cost"] == 32
            # Token 上限 128 和调用次数上限 1 都在第二次调用触发 429。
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
                # 保底 10 万：普通应用 sales 余额不足被拦，优先应用 support 仍可用。
                await c.post(settings, headers=admin, json=dict(service_floor=100000))
                plan = body("") | {"step": ""}
                assert (
                    await c.post(path, headers=auth("sales"), json=plan)
                ).status_code == 402
                assert (
                    await c.post(path, headers=auth("support"), json=plan)
                ).is_success
                # 再把企业月预算设成 1，优先应用也会被本月预算拦下。
                await c.post(settings, headers=admin, json=dict(month_limit=1))
                assert (
                    await c.post(path, headers=auth("support"), json=plan)
                ).status_code == 402
            finally:
                # 恢复默认限额，避免影响其他测试。
                await c.post(settings, headers=admin, json={})

    asyncio.run(check())


# 预算 512 时三步全部完成并给出回复；预算 256 时只够第一步，第二步失败且无残留冻结。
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
                # 每一步独立结算 32 积分，结束之后不应再有冻结额。
                assert len(detail["steps"]) == n and detail["cost"] == n * 32, detail
                if n == 3:
                    assert "签收 30 天" in result.json()["reply"]
                    assert detail["status"] == "completed"
                else:
                    assert detail["status"] == "failed"
                assert detail["held"] == 0

    asyncio.run(check())


# 列表翻页期间插入新流水，第二页不能重复上一页的记录。
def test_new_bills_while_paging(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = {"X-Console": uuid4().hex}
    monkeypatch.setenv("HUB_ADMIN_TOKEN", admin["X-Console"])

    async def check() -> None:
        async with (
            platform_server() as url,
            httpx.AsyncClient(base_url=url, trust_env=False, timeout=10) as c,
        ):
            # 发一笔零延迟请求，返回业务编号。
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

            # 先插 22 条，让第一页满 20 条并且还有更多。
            ids = [await insert() for _ in range(22)]
            first = (
                (await c.get("/lab/overview?app=aftercare-b", headers=admin))
                .raise_for_status()
                .json()
            )
            assert first["more"]
            # 在翻页途中再插一条新流水，第二页继续用第一页游标查询。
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
            # 合并两页前 22 条应与插入顺序倒序一致，没有重复或漏行。
            combined = [x["rid"] for x in first["records"] + second["records"]]
            assert combined[:22] == ids[::-1]

    asyncio.run(check())


# 最后一步中断的任务：前两笔已结算 64，第三笔缺用量冻结 256 等待核对。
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
            # 连续核对两次，第三笔按回执 18 分结算，总额 82 且不会重复扣费。
            async with stores() as db:
                from hub import billing

                await billing.reconcile_pending(db)
                await billing.reconcile_pending(db)
            d = await lookup()
            assert d["held"] == 0 and d["cost"] == 82 and d["used"] == 82

    asyncio.run(check())
