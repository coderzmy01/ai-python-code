"""只在 verify.py 分配的三个独立服务上执行。普通 pytest 保留轻量入口。"""

import asyncio
import os
from uuid import uuid4

import httpx
import pytest

from hub import billing, knowledge, leases
from hub.db import Row, one, rows, stores
from showcase import platform_server

isolated = pytest.mark.skipif(
    not os.getenv("HUB_TEST", "").startswith("hub-test-"), reason="请运行 verify.py"
)
PATH = "/v1/chat/completions"


def headers(app: str = "support", key: str = "") -> dict[str, str]:
    return {
        "Authorization": "Bearer demo-" + app,
        "Idempotency-Key": key or uuid4().hex,
    }


def ask(**settings: object) -> Row:
    return dict(
        model="smart-chat",
        messages=[dict(role="user", content="E17")],
        mock_ttft_ms=2,
        mock_chunk_ms=settings.pop("mock_chunk_ms", 10),
        **settings,
    )


async def trace(
    user: httpx.AsyncClient, r: httpx.Response, app: str = "support"
) -> Row:
    r.raise_for_status()
    reply = await user.get(
        "/v1/requests/" + r.headers["X-Operation-ID"], headers=headers(app)
    )
    reply.raise_for_status()
    return reply.json()


# 两个独立连接池代表两个网关。手动推进冷却截止时间，不必等待八秒。
@isolated
def test_probe() -> None:
    async def check() -> None:
        async with stores() as first, stores() as second:
            key = "health:test:" + uuid4().hex
            for _ in range(3):
                await first.command(
                    "EVAL", leases.REPORT, 1, key, 0, "r", "fail", 3, 8, 23
                )
            assert await second.command("EVAL", leases.PROBE, 1, key, "other") == -1
            await first.command("HSET", key, "until", 1)
            assert await second.command("EVAL", leases.PROBE, 1, key, "owner") == 1
            assert await first.command("EVAL", leases.PROBE, 1, key, "r") == -1
            await first.command("EVAL", leases.REPORT, 1, key, 0, "r", "ok", 3, 8, 23)
            assert await first.command("GET", key + ":probe") == "owner"
            await second.command(
                "EVAL", leases.REPORT, 1, key, 1, "owner", "ok", 3, 8, 23
            )
            assert await first.command("HGET", key, "until") == "0"

    asyncio.run(check())


@isolated
def test_route_and_replay() -> None:
    async def check() -> None:
        async with (
            platform_server() as url,
            httpx.AsyncClient(base_url=url, trust_env=False) as user,
        ):
            h = headers()
            body = ask(stream=True, mock_fault="500")
            r = await user.post(PATH, json=body, headers=h)
            item = await trace(user, r)
            assert [a["model"] for a in item["attempts"]] == ["primary", "backup"]
            assert item["cost"] == 64 and item["state"] == "settled"
            replay = await user.post(PATH, json=body, headers=h)
            assert replay.headers["X-Operation-ID"] == item["rid"]
            assert replay.headers["X-Request-ID"] != r.headers["X-Request-ID"]
            assert (await user.post(PATH, json=ask(), headers=h)).status_code == 409
            assert (await user.post(PATH, json=body)).status_code == 401
            assert (await user.get("/lab/overview")).status_code == 403
            assert (
                await user.get("/v1/requests/" + item["rid"], headers=headers("sales"))
            ).status_code == 404
            # 两家企业可以独立使用相同业务键。
            other = headers("service", h["Idempotency-Key"])
            r2 = await user.post(PATH, json=ask(), headers=other)
            assert r2.status_code == 200 and r2.headers["X-Operation-ID"] != item["rid"]
            half = await user.post(
                PATH, headers=headers(), json=ask(stream=True, mock_fault="interrupt")
            )
            bad = await trace(user, half)
            assert "data: [DONE]" not in half.text and len(bad["attempts"]) == 1
            assert bad["state"] == "pending_reconcile" and bad["tokens"] is None
            async with stores() as db:
                await billing.reconcile_pending(db)
                await billing.reconcile_pending(db)
                final = await trace(user, half)
                assert final["cost"] == 18 and final["usage_source"] == "receipt"

    asyncio.run(check())


@isolated
def test_shared_balance() -> None:
    async def check() -> None:
        async with (
            platform_server() as url,
            stores() as db,
            httpx.AsyncClient(base_url=url, trust_env=False) as user,
        ):
            async with db.bill.begin() as c:
                await rows(c, "UPDATE quota_accounts SET balance=256 WHERE tenant='a'")
            pair = await asyncio.gather(
                *(
                    user.post(PATH, headers=headers(name), json=ask(mock_chunk_ms=300))
                    for name in ("support", "sales")
                )
            )
            assert sorted(r.status_code for r in pair) == [200, 402]
            async with db.bill.begin() as c:
                wallet = await one(
                    c,
                    """SELECT balance,held FROM quota_accounts
                    WHERE tenant='a'""",
                )
                assert wallet == {"balance": 224, "held": 0}
                await rows(
                    c, "UPDATE quota_accounts SET balance=100000 WHERE tenant='a'"
                )

    asyncio.run(check())


@isolated
def test_abort_releases_only_slot() -> None:
    async def check() -> None:
        async with (
            platform_server(slots=1) as url,
            httpx.AsyncClient(base_url=url, trust_env=False) as user,
        ):
            async with user.stream(
                "POST",
                PATH,
                headers=headers(),
                json=ask(stream=True, mock_chunk_ms=6000),
            ) as r:
                # 保存迭代器，避免读完一行就被回收，提前关闭了 HTTP 响应。
                lines = r.aiter_lines()
                assert "您好" in await anext(lines)
                # 确认后一位确实排队，关闭第一条连接后无需等 6 秒。
                waiting = asyncio.create_task(
                    user.post(PATH, headers=headers("sales"), json=ask())
                )
                await asyncio.sleep(0.12)
                assert not waiting.done()
            assert (await asyncio.wait_for(waiting, 2)).status_code == 200
            for _ in range(20):
                detail = await trace(user, r)
                if detail["state"] != "processing":
                    break
                await asyncio.sleep(0.05)
            assert (await trace(user, r))["end_reason"] == "client_aborted"

    asyncio.run(check())


@isolated
def test_isolation_cache_and_publish() -> None:
    async def check() -> None:
        async with (
            platform_server() as url,
            stores() as db,
            httpx.AsyncClient(base_url=url, trust_env=False) as user,
        ):

            async def read(name: str) -> Row:
                r = await user.post(
                    PATH,
                    headers=headers(name),
                    json=ask(knowledge=True, use_cache=True),
                )
                return await trace(user, r, name)

            a, b = await read("support"), await read("service")
            assert "型号" in a["answer"] and "批次" in b["answer"]
            assert (await read("support"))["state"] == "free"
            assert (
                await user.post(
                    "/v1/retrieve", headers=headers("sales"), json={"query": "E17"}
                )
            ).status_code == 403
            new = await knowledge.upload(db, "a", "E17 新版操作")
            assert (await read("support"))["version"] == a["version"]
            await knowledge.ingest(db, new, False)
            await knowledge.ingest(db, new, False)
            await knowledge.publish(db, "a", new, True)
            assert (await read("trainer"))["version"] == new
            assert (await read("support"))["version"] == a["version"]
            await knowledge.publish(db, "a", new)
            revised = await read("support")
            assert not revised["cache_hit"] and "新版" in revised["answer"]
            assert (await read("service"))["version"] == b["version"]

    asyncio.run(check())


@isolated
def test_outbox_repeated_delivery() -> None:
    async def check() -> None:
        async with (
            platform_server() as url,
            stores() as db,
            httpx.AsyncClient(base_url=url, trust_env=False) as user,
        ):
            r = await user.post(
                PATH, json=ask(thread="case", mock_fault="audit"), headers=headers()
            )
            item = await trace(user, r)
            assert item["state"] == "settled" and not item["audit"][0]["delivered"]
            for _ in range(2):
                async with db.bill.begin() as c:
                    await rows(
                        c,
                        """UPDATE outbox_events SET delivered=0,available=NOW()
                        WHERE rid=:r""",
                        r=item["rid"],
                    )
                await billing.deliver(db)
            async with db.pg.connect() as c:
                found = await rows(
                    c, "SELECT * FROM audit_logs WHERE rid=:r", r=item["rid"]
                )
                assert len(found) == 1
            assert (
                len((await user.get("/v1/threads/case", headers=headers())).json()) == 1
            )

    asyncio.run(check())


@isolated
def test_singleflight_and_usage() -> None:
    async def check() -> None:
        async with (
            platform_server() as url,
            httpx.AsyncClient(base_url=url, trust_env=False) as user,
        ):
            # 三个业务键，只允许完整回答在同一应用内复用。
            replies = await asyncio.gather(
                *(
                    user.post(PATH, json=ask(use_cache=True), headers=headers())
                    for _ in range(3)
                )
            )
            results = [await trace(user, r) for r in replies]
            assert sum(r["cache_hit"] for r in results) == 2
            assert sum(r["settlements"] for r in results) == 1
            assert sum(len(r["attempts"]) for r in results) == 1
            # 文本完整与用量可信是两项独立判断。
            r = await user.post(
                PATH, json=ask(mock_fault="no_usage"), headers=headers()
            )
            missing = await trace(user, r)
            assert missing["end_reason"] == "completed"
            assert missing["tokens"] is None and missing["state"] == "pending_reconcile"

    asyncio.run(check())


@isolated
def test_quota_and_validation() -> None:
    async def check() -> None:
        async with (
            platform_server() as url,
            stores() as db,
            httpx.AsyncClient(base_url=url, trust_env=False) as user,
        ):
            # 验证拦截发生在申请额度之前。无效请求不能耗掉最后一次调用。
            async with db.bill.begin() as c:
                await rows(c, "UPDATE api_keys SET rpm=1 WHERE app='trainer2'")
            h = headers("trainer2")
            for invalid in (ask(temperature="0.7"), ask(tenant="b")):
                assert (
                    await user.post(PATH, json=invalid, headers=h)
                ).status_code == 422
            assert (await user.post(PATH, json=ask(), headers=h)).status_code == 200
            second = await user.post(PATH, json=ask(), headers=headers("trainer2"))
            assert second.status_code == 429

    asyncio.run(check())


@isolated
def test_control(monkeypatch: pytest.MonkeyPatch) -> None:
    token = uuid4().hex
    monkeypatch.setenv("HUB_ADMIN_TOKEN", token)

    async def check() -> None:
        async with (
            platform_server() as url,
            stores() as db,
            httpx.AsyncClient(
                base_url=url, trust_env=False, headers={"X-Console": token}
            ) as client,
        ):
            assert token not in (await client.get("/console")).text
            status = await client.get("/lab/health")
            assert "reconcile" in status.raise_for_status().json()["queues"]
            assert (await client.get("/lab/overview")).raise_for_status().json()["apps"]
            assert (await client.get("/lab/routes")).raise_for_status().json()["routes"]
            team = "/lab/tenants/store"
            (await client.post(team + "?title=store&credits=90000")).raise_for_status()
            base = "/lab/apps/store"
            created = (
                (await client.post(base + "?title=portal")).raise_for_status().json()
            )
            aid = created["app"]
            base += "/" + aid
            cred = {"Authorization": "Bearer " + created["key"]}
            policy = dict(
                can_read=True,
                libraries="manual,tech",
                require_member=True,
                routes="quick",
                budget=4000,
            )
            (await client.post(base + "/policy", json=policy)).raise_for_status()
            (
                await client.post(
                    "/lab/routes",
                    json=dict(
                        name="quick",
                        targets=[
                            dict(
                                provider="mock",
                                model="primary",
                                input_rate=2,
                                output_rate=4,
                                input_cost=10,
                                output_cost=15,
                            )
                        ],
                    ),
                )
            ).raise_for_status()
            assert (
                await client.post(PATH, headers=cred, json=ask())
            ).status_code == 403
            for role in ("admin", "trainer"):
                result = (
                    (
                        await client.post(
                            "/lab/members/store",
                            json=dict(title=role, role=role, libraries="tech"),
                        )
                    )
                    .raise_for_status()
                    .json()
                )
                if role == "admin":
                    scoped = {"X-Console": result["key"]}
                    forbidden = await client.post("/lab/apps/a?title=x", headers=scoped)
                    assert forbidden.status_code == 403
                    overview = await client.get("/lab/overview", headers=scoped)
                    assert len(overview.json()["apps"]) == 1
                else:
                    cred["X-Member-Key"] = result["key"]
            body = ask() | dict(model="quick", knowledge=True, library="tech")
            forbidden = await client.post(
                PATH, headers=cred, json=body | dict(library="manual")
            )
            assert forbidden.status_code == 403
            sample = knowledge.MANUALS["a"]
            preview = await client.post(
                "/lab/preview", files={"file": ("x.md", sample)}
            )
            assert preview.json()["total"] == 2
            version = await knowledge.upload(db, "store/tech", sample)
            await knowledge.ingest(db, version, False)
            await knowledge.publish(db, "store/tech", version, True)
            for q, n in [
                ("E17 和 E26 各怎么处理", 2),
                ("这台洗衣机的保修期是多久？", 0),
                ("出差的住宿费怎么报销？", 0),
                ("E99", 0),
                ("设备型号", 1),
            ]:
                result = await client.post(
                    "/v1/retrieve",
                    headers=cred,
                    json=dict(query=q, library="tech", debug=True),
                )
                assert len(result.raise_for_status().json()["data"]) == n
            h = cred | {"Idempotency-Key": uuid4().hex}
            item: Row = {}
            for _ in range(2):
                response = await client.post(PATH, headers=h, json=body)
                response.raise_for_status()
                rid = response.headers["X-Request-ID"]
                detail = await client.get("/lab/record/" + rid)
                item = detail.raise_for_status().json()
                assert item["cost"] == 104 and item["supplier_micro"] == 420
            assert len(item["requests"]) == 2 and len(item["attempts"]) == 1
            stats = (await client.get("/lab/overview?days=1&app=" + aid)).json()[
                "stats"
            ]
            assert int(stats["cost"]) == 104 and stats["total"] == 1
            (await client.post(base + "/rotate")).raise_for_status()
            assert (await client.post(PATH, headers=h, json=body)).status_code == 401
            for started in (False, True):
                ident = uuid4().hex
                held = dict(rid=ident, app=aid, tenant="store", cache_hit=False, rate=1)
                await billing.reserve(db, held, ident, ident, 200)
                if started:
                    await billing.mark_sent(db, held)
                async with db.bill.begin() as c:
                    await rows(
                        c,
                        "UPDATE billing_ledgers SET deadline=UTC_TIMESTAMP() "
                        "WHERE rid=:r",
                        r=ident,
                    )
                await billing.recover(db)
                state = (await client.get("/lab/record/" + ident)).json()["state"]
                assert state == ("pending_reconcile" if started else "released")
                if started:
                    adjust = "/lab/adjust/" + ident
                    note = dict(amount=7, note="供应商核对凭证")
                    (await client.post(adjust, json=note)).raise_for_status()
                    assert (await client.post(adjust, json=note)).status_code == 409
            async with db.bill.connect() as c:
                balance = await one(
                    c, "SELECT balance,held FROM quota_accounts WHERE tenant='store'"
                )
                assert balance == dict(balance=89889, held=0)

    asyncio.run(check())


@isolated
def test_real_wire_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """从 FastAPI 发到本地 HTTPX 替身。禁止对真实模型发请求。"""
    from demo import serve
    from hub.api import application
    from hub.routing import Router

    token = uuid4().hex
    seen: list[str] = []

    def provider(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer " + token
        assert request.url.path.endswith("/chat/completions")
        assert b"mock_" not in request.content and b"include_usage" in request.content
        seen.append(request.url.host)
        if request.url.host == "api.deepseek.com":
            if len(seen) == 1:
                raise httpx.ConnectError("离线模拟未建立连接", request=request)
            if len(seen) > 3:
                raise httpx.ConnectTimeout("模拟建连超时", request=request)
            return httpx.Response(500)
        assert request.url.host == "open.bigmodel.cn"
        return httpx.Response(
            200,
            text=(
                'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
                'data: {"choices":[],"usage":{"prompt_tokens":7,'
                '"completion_tokens":3,"total_tokens":10}}\n\n'
                "data: [DONE]\n\n"
            ),
        )

    async def check() -> None:
        async with stores() as db:
            await db.setup()
            monkeypatch.setenv("LLM_MODE", "real")
            monkeypatch.setenv("HUB_ADMIN_TOKEN", token)
            monkeypatch.setenv("HUB_LLM_DEEPSEEK", token)
            monkeypatch.setenv("HUB_LLM_GLM", token)
            with pytest.raises(ValueError):
                await db.setup()
            async with (
                httpx.AsyncClient(transport=httpx.MockTransport(provider)) as transport,
                serve(application(db, Router(transport))) as url,
                httpx.AsyncClient(
                    base_url=url, trust_env=False, headers={"X-Console": token}
                ) as client,
            ):
                created = await client.post("/lab/apps/b?title=offline")
                cred = {
                    "Authorization": "Bearer "
                    + created.raise_for_status().json()["key"]
                }
                route = dict(
                    name="smart-chat",
                    targets=[
                        dict(provider="deepseek", model="model1"),
                        dict(
                            provider="glm", model="model2", input_rate=1, output_rate=2
                        ),
                    ],
                )
                (await client.post("/lab/routes", json=route)).raise_for_status()
                assert (
                    await client.post(PATH, headers=headers(), json=ask())
                ).status_code == 403
                good = await client.post(PATH, headers=cred, json=ask())
                assert good.raise_for_status().json()["usage"]["total_tokens"] == 10
                detail = await client.get(
                    "/v1/requests/" + good.headers["X-Operation-ID"], headers=cred
                )
                result = detail.json()
                assert len(result["attempts"]) == 2 and result["cost"] == 13
                assert token not in detail.text
                bad = await client.post(PATH, headers=cred, json=ask())
                assert bad.status_code == 502
                lookup = await client.get(
                    "/v1/requests/" + bad.headers["X-Operation-ID"], headers=cred
                )
                assert lookup.json()["state"] == "pending_reconcile"
                assert seen == [
                    "api.deepseek.com",
                    "open.bigmodel.cn",
                    "api.deepseek.com",
                ]
                primary_only = route | dict(retries=0)
                (await client.post("/lab/routes", json=primary_only)).raise_for_status()
                timed = await client.post(PATH, headers=cred, json=ask())
                assert timed.status_code == 504
                assert timed.json()["error"]["code"] == "connect_timeout"
                audit = await client.get(
                    "/v1/requests/" + timed.headers["X-Operation-ID"], headers=cred
                )
                assert audit.json()["state"] == "released"
                assert len(seen) == 4

    asyncio.run(check())


@isolated
def test_deferred_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    from hub import jobs

    async def check() -> None:
        async with stores() as db:
            await db.setup()
            v = await knowledge.upload(db, "a/dispatch", "E17 补发")

            def unavailable(**kwargs: object) -> None:
                raise ConnectionError

            monkeypatch.setattr(jobs.build, "apply_async", unavailable)
            assert await jobs.dispatch(db, v) == 1
            sent: list[object] = []

            def capture(**kwargs: object) -> None:
                sent.append(kwargs["args"])

            monkeypatch.setattr(jobs.build, "apply_async", capture)
            assert await jobs.dispatch(db, v) == 1
            assert await jobs.dispatch(db, v) == 0
            assert sent == [(v, 0, 2)]
            await jobs.archive(db, v, 1)
            await knowledge.ingest(db, v, False)
            async with db.pg.connect() as c:
                doc = await one(
                    c, "SELECT status FROM document_versions WHERE version=:v", v=v
                )
            assert doc["status"] == "ready"

    asyncio.run(check())


@isolated
def test_fifo_queue() -> None:
    async def check() -> None:
        async with stores() as db:
            k = "slots:" + uuid4().hex
            keys = (k, k + ":waiting", k + ":alive")

            async def take(rid: str) -> bool:
                return bool(await db.command("EVAL", leases.CLAIM, 3, *keys, rid, 1))

            assert await take("owner")
            assert not await take("z")
            assert not await take("a")
            await db.command("EVAL", leases.RELEASE, 3, *keys, "owner")
            assert not await take("a")
            assert await take("z")
            await db.command("EVAL", leases.RELEASE, 3, *keys, "z")
            # 心跳过期的等待者不阻塞其他网关。
            await db.command("ZADD", k + ":alive", 0, "a")
            assert await take("new")

    asyncio.run(check())


@isolated
def test_price_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    token = uuid4().hex
    monkeypatch.setenv("HUB_ADMIN_TOKEN", token)

    async def check() -> None:
        async with (
            platform_server() as url,
            httpx.AsyncClient(
                base_url=url, trust_env=False, headers={"X-Console": token}
            ) as c,
        ):

            async def price(rate: int) -> int:
                target = dict(
                    provider="mock", model="primary", input_rate=rate, output_rate=rate
                )
                response = await c.post(
                    "/lab/routes", json=dict(name="smart-chat", targets=[target])
                )
                return int(response.raise_for_status().json()["version"])

            first = await price(1)
            key = headers()
            body = ask(stream=True, mock_chunk_ms=350)
            async with c.stream("POST", PATH, headers=key, json=body) as response:
                response.raise_for_status()
                second = await price(3)
                await response.aread()
                old = await trace(c, response)
            repeated = await trace(c, await c.post(PATH, headers=key, json=body))
            current = await trace(c, await c.post(PATH, headers=headers(), json=ask()))
            assert old["cost"] == repeated["cost"] == 32
            assert old["route_version"] == repeated["route_version"] == first
            assert current["cost"] == 96 and current["route_version"] == second

    asyncio.run(check())


@isolated
def test_semantic_storage_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_vectors(parts: list[str]) -> list[list[float]]:
        return [[0.0, 1.0] if "订单" in x else [1.0, 0.0] for x in parts]

    async def check() -> None:
        async with stores() as db:
            await db.setup()
            monkeypatch.setenv("LLM_MODE", "real")
            monkeypatch.setenv("HUB_EMBEDDING", "embedding-3")
            monkeypatch.setattr(knowledge, "vectors", fake_vectors)
            v = await knowledge.upload(db, "a/offline", "订单信息\n拍照取证")
            await knowledge.ingest(db, v, False)
            result = await knowledge.inspect(db, "a/offline", v, "如何留存凭证")
            assert result["encoder"] == "embedding-3"
            assert [x["content"] for x in result["data"]] == ["拍照取证"]

    asyncio.run(check())
