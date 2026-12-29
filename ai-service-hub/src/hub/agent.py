"""独立接入方。只依赖 HTTPX 和平台公开接口，不读平台数据库。"""

import argparse
import asyncio
import json
import os
from typing import Any

import httpx

QUESTION = "我上个月买的洗衣机出现 E17，还在保修期吗？如何登记维修？"
type Record = dict[str, Any]


def client(origin: str) -> httpx.AsyncClient:
    key = os.getenv("HUB_AGENT_KEY", "demo-agent-a")
    return httpx.AsyncClient(
        base_url=origin + "/v1/",
        headers={"Authorization": "Bearer " + key, "Host": "127.0.0.1"},
        timeout=130,
        trust_env=False,
    )


async def start(c: httpx.AsyncClient, budget: int) -> str:
    who = (await c.get("identity")).raise_for_status().json()
    if who["app"] != "agent-a" or who["mode"] != "mock":
        raise ValueError("示例仅使用本地甲企业售后 Agent")
    plan = dict(
        title="周女士 · 工单 1028 · 保修与报修",
        budget=budget,
        token_limit=512,
        call_limit=3,
    )
    result = await c.post("runs", json=plan)
    return str(result.raise_for_status().json()["run_id"])


def order(ticket: str) -> Record:
    # 订单系统的本地替身。只有已核对过的工单才允许查订单。
    return {"1028": {"model": "X8", "received_days": 30, "proof": True}}[ticket]


async def stop(
    c: httpx.AsyncClient, rid: str, state: str, reason: str = ""
) -> httpx.Response:
    return await c.post(f"runs/{rid}/finish", json={"status": state, "reason": reason})


async def execute(c: httpx.AsyncClient, rid: str, fail: bool = False) -> Record:
    async def step(name: str, text: str, knowledge: bool = False) -> str:
        data = dict(
            run_id=rid,
            step=name,
            model="smart-chat",
            knowledge=knowledge,
            library="handbook",
            messages=[dict(role="user", content=text)],
            mock_ttft_ms=450,
            mock_chunk_ms=650,
            mock_fault="interrupt" if fail and knowledge else "none",
        )
        r = await c.post(
            "chat/completions",
            json=data,
            headers={"Idempotency-Key": rid + "-" + str(names.index(name))},
        )
        if not r.is_success:
            raise ValueError(r.json().get("detail") or "模型未完成本步，查看该笔调用")
        return str(r.json()["choices"][0]["message"]["content"])

    names = ["识别诉求", "核对订单与保修", "起草回复"]
    try:
        plan = json.loads(await step(names[0], QUESTION))
        if plan != {"order": True, "query": "E17 保修"}:
            raise ValueError("诉求不明，请转人工核对")
        receipt = order("1028")
        result = await c.post(
            "retrieve", json={"query": plan["query"], "library": "handbook"}
        )
        book = result.raise_for_status().json()
        if book["missing"] or not book["data"]:
            raise ValueError("手册缺少条款，需人工确认")
        check = await step(
            names[1],
            json.dumps(
                dict(
                    order=receipt,
                    version=book["version"],
                    rules=[s["content"] for s in book["data"]],
                ),
                ensure_ascii=False,
            ),
        )
        reply = await step(names[2], check + "。请依据手册回复 E17 和保修问题。", True)
        # 取回最后一步的真实引用，防止核对与生成之间刚好切版。
        run = (await c.get("runs/" + rid)).raise_for_status().json()
        if run["steps"][-1]["version"] != book["version"]:
            raise ValueError("执行中手册已切版，请重新核对")
        (await stop(c, rid, "completed")).raise_for_status()
        return dict(reply=reply, version=book["version"], order=receipt)
    except (ValueError, httpx.HTTPError) as exc:
        reason = str(exc)[:120] if isinstance(exc, ValueError) else "平台调用未完成"
        await stop(c, rid, "failed", reason)
        return dict(reason=reason)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--budget", type=int, default=512)
    parser.add_argument("--interrupt", action="store_true")
    parser.add_argument("--port", type=int, default=8310)
    args = parser.parse_args()
    async with client(f"http://127.0.0.1:{args.port}") as c:
        rid = await start(c, args.budget)
        print("LLM_MODE=mock", rid, flush=True)
        try:
            print(await execute(c, rid, args.interrupt))
        except asyncio.CancelledError:
            await stop(c, rid, "cancelled")
            raise
        print(
            json.dumps(
                (await c.get("runs/" + rid)).json(), ensure_ascii=False, indent=2
            )
        )


if __name__ == "__main__":
    asyncio.run(main())
