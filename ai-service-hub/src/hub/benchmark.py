"""固定问题、上游延迟和并发数，对照排队与重复回源。只由隔离验收脚本调用。"""

import json
import math
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from time import perf_counter
from uuid import uuid4

import httpx

from hub.db import Row


# 写报告先写临时文件再原子替换，避免中途退出留下半截 JSON。
def write_report(name: str, report: Row) -> None:
    path = Path("samples") / name
    temp = path.with_suffix("." + uuid4().hex + ".tmp")
    temp.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf8"
    )
    temp.replace(path)


# 在隔离环境对比三组配置：单名额、三名额、三名额加缓存合并回源。
def compare(client: httpx.Client) -> None:
    # 从控制台拿管理员令牌，只允许在 mock 环境运行。
    page = client.get("/console").raise_for_status().text
    match = re.search(r"initial\s*=\s*'([^']+)'", page)
    if not match or "LLM_MODE=mock" not in page:
        raise RuntimeError("仅支持临时模拟环境")
    admin = {"X-Console": match[1]}
    # 每组 8 个并发请求、重复 3 轮；每轮换新问题，保证是冷缓存。
    total = 8
    repeats = 3
    report: Row = dict(
        mode="mock",
        created=datetime.now(UTC).isoformat(),
        concurrent=total,
        rounds=repeats,
        groups=[],
    )
    # 三组对照：名额数贡献并发容量，缓存开关贡献回源合并。
    for title, slots, cache in [
        ("单名额", 1, False),
        ("三个名额", 3, False),
        ("三个名额与合并回源", 3, True),
    ]:
        config = dict(
            name="smart-chat",
            slots=slots,
            targets=[dict(model="primary", provider="mock")],
        )
        # 每组先保存一个新路由版本，记录版本号方便回查每笔业务用的配置。
        result = client.post("/lab/routes", headers=admin, json=config)
        version = result.raise_for_status().json()["version"]
        records: list[Row] = []
        for turn in range(repeats):
            # 每轮一个新问题，让八个请求竞争同一冷缓存。
            question = f"E17 工单 {turn}"

            # 每个请求独立幂等键；记下耗时和业务编号，并断言流完整。
            def send(_: int, question: str = question, cache: bool = cache) -> Row:
                headers = {
                    "Authorization": "Bearer demo-support",
                    "Idempotency-Key": uuid4().hex,
                }
                body = dict(
                    model="smart-chat",
                    use_cache=cache,
                    stream=True,
                    mock_ttft_ms=130,
                    mock_chunk_ms=170,
                    messages=[dict(role="user", content=question)],
                )
                start = perf_counter()
                r = client.post("/v1/chat/completions", json=body, headers=headers)
                elapsed = round((perf_counter() - start) * 1000)
                r.raise_for_status()
                assert "[DONE]" in r.text and "照片" in r.text
                return dict(rid=r.headers["X-Operation-ID"], elapsed=elapsed)

            # 8 个线程同时发出，制造对同一冷缓存的竞争。
            with ThreadPoolExecutor(max_workers=total) as pool:
                group = list(pool.map(send, range(total)))
            # 逐笔查业务记录，收集尝试次数、是否命中缓存、费用和两个等待阶段。
            for record in group:
                trace = client.get("/lab/record/" + record["rid"], headers=admin)
                item = trace.raise_for_status().json()
                assert item["route_version"] == version
                record.update(
                    turn=turn + 1,
                    attempts=len(item["attempts"]),
                    cached=item["cache_hit"],
                    cost=item["cost"],
                    wait=item["stages"].get("等待名额"),
                    merge=item["stages"].get("等待缓存"),
                )
                records.append(record)
        # 汇总本组的尝试数、缓存命中、总费用和中位/P95 耗时。
        latency = sorted(r["elapsed"] for r in records)
        summary: Row = dict(
            title=title,
            slots=slots,
            cache=cache,
            n=len(records),
            attempts=sum(r["attempts"] for r in records),
            hits=sum(r["cached"] for r in records),
            cost=sum(r["cost"] for r in records),
            p50=median(latency),
            p95=latency[math.ceil(len(latency) * 0.95) - 1],
            max_queue=max(r["wait"] or 0 for r in records),
        )
        # 开缓存时每轮只回源一次，否则八个请求都回源；尝试数加命中数等于总数。
        assert summary["attempts"] == (repeats if cache else total * repeats)
        assert summary["attempts"] + summary["hits"] == len(records)
        print("comparison", summary, flush=True)
        # 明细和汇总一起写进对照报告。
        report["groups"].append(summary | dict(records=records))
    write_report("comparison-mock.json", report)
