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


def write_report(name: str, report: Row) -> None:
    path = Path("samples") / name
    temp = path.with_suffix("." + uuid4().hex + ".tmp")
    temp.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf8"
    )
    temp.replace(path)


def compare(client: httpx.Client) -> None:
    page = client.get("/console").raise_for_status().text
    match = re.search(r"initial\s*=\s*'([^']+)'", page)
    if not match or "LLM_MODE=mock" not in page:
        raise RuntimeError("仅支持临时模拟环境")
    admin = {"X-Console": match[1]}
    total = 8
    repeats = 3
    report: Row = dict(
        mode="mock",
        created=datetime.now(UTC).isoformat(),
        concurrent=total,
        rounds=repeats,
        groups=[],
    )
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
        result = client.post("/lab/routes", headers=admin, json=config)
        version = result.raise_for_status().json()["version"]
        records: list[Row] = []
        for turn in range(repeats):
            # 每轮一个新问题，让八个请求竞争同一冷缓存。
            question = f"E17 工单 {turn}"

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

            with ThreadPoolExecutor(max_workers=total) as pool:
                group = list(pool.map(send, range(total)))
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
        assert summary["attempts"] == (repeats if cache else total * repeats)
        assert summary["attempts"] + summary["hits"] == len(records)
        print("comparison", summary, flush=True)
        report["groups"].append(summary | dict(records=records))
    write_report("comparison-mock.json", report)
