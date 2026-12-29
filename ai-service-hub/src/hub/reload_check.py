"""独立环境内验证滚动重载和多个网关进程共同计量。"""

import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from statistics import median
from time import perf_counter
from uuid import uuid4

import httpx

from hub.benchmark import write_report
from hub.db import Row


def rolling(
    c: httpx.Client,
    docker: Callable[..., str],
    wait: Callable[[Callable[[], bool]], None],
) -> None:
    def processes() -> set[str]:
        return set(
            docker(
                "exec",
                "-T",
                "api",
                "sh",
                "-c",
                "p=$(cat /tmp/hub-master.pid); cat /proc/$p/task/$p/children",
            ).split()
        )

    def count() -> int:
        raw = c.get("/metrics").raise_for_status().text
        return int(
            sum(
                float(n)
                for n in re.findall(r"^hub_requests_total\{[^}]+\} (\S+)", raw, re.M)
            )
        )

    old = processes()
    assert len(old) == 2, old
    before = count()
    msg = dict(
        model="smart-chat",
        messages=[dict(role="user", content="E17")],
        stream=True,
        mock_ttft_ms=40,
        mock_chunk_ms=3500,
    )
    with c.stream(
        "POST",
        "/v1/chat/completions",
        json=msg,
        headers={"Authorization": "Bearer demo-support"},
    ) as r:
        lines = r.raise_for_status().iter_lines()
        assert "content" in next(lines)
        docker("exec", "-T", "api", "sh", "-c", "kill -HUP $(cat /tmp/hub-master.pid)")
        assert "[DONE]" in "".join(lines)
    wait(lambda: len(processes()) == 2 and not old.intersection(processes()))
    assert count() == before + 1
    report: Row = dict(
        mode="mock",
        created=datetime.now(UTC).isoformat(),
        workers=2,
        old=sorted(old),
        new=sorted(processes()),
        stream_done=True,
        finished_delta=1,
        pool_per_db_per_process=3,
    )
    write_report("reload-mock.json", report)
    print("重载通过", report, flush=True)


def distribution(c: httpx.Client) -> None:
    overview: list[Row] = []
    for mode in ["完全相同", "四种问题", "全部不同", "同问跨企业"]:
        seed = uuid4().hex[:8]

        def ask(i: int, mode: str = mode, seed: str = seed) -> Row:
            n = {"完全相同": 1, "四种问题": 4, "全部不同": 8, "同问跨企业": 1}[mode]
            company = "b" if mode == "同问跨企业" and i % 2 else "a"
            headers = {
                "Authorization": f"Bearer demo-aftercare-{company}",
                "Idempotency-Key": uuid4().hex,
            }
            start = perf_counter()
            body = dict(
                model="smart-chat",
                knowledge=True,
                library="handbook",
                use_cache=True,
                mock_ttft_ms=140,
                mock_chunk_ms=200,
                messages=[dict(role="user", content=f"E17 {seed} 问题 {i % n}")],
            )
            r = c.post(
                "/v1/chat/completions", json=body, headers=headers
            ).raise_for_status()
            elapsed = round((perf_counter() - start) * 1000)
            rid = r.headers["X-Operation-ID"]
            d = c.get("/v1/requests/" + rid, headers=headers).raise_for_status().json()
            assert ("生产批次" if company == "b" else "报错照片") in d["answer"]
            return dict(
                rid=rid,
                company=company,
                version=d["version"],
                ms=elapsed,
                cost=d["cost"],
                attempts=len(d["attempts"]),
                cached=d["cache_hit"],
            )

        with ThreadPoolExecutor(8) as pool:
            batch = list(pool.map(ask, range(8)))
        summary: Row = dict(
            title=mode,
            n=len(batch),
            attempts=sum(x["attempts"] for x in batch),
            hits=sum(x["cached"] for x in batch),
            cost=sum(x["cost"] for x in batch),
            p50=median(x["ms"] for x in batch),
        )
        assert summary["attempts"] == [1, 4, 8, 2][len(overview)], summary
        overview.append(summary | dict(records=batch))
    write_report(
        "mix-mock.json",
        dict(
            mode="mock",
            created=datetime.now(UTC).isoformat(),
            concurrent=8,
            groups=overview,
        ),
    )


def documents(c: httpx.Client, wait: Callable[[Callable[[], bool]], None]) -> None:
    """三个任务共享两个 Celery 执行进程。只记录观察到的状态，不假设完成顺序。"""
    m = re.search(r"initial\s*=\s*'([^']+)'", c.get("/console").text)
    assert m
    header = {"X-Console": m[1]}
    path = "/lab/documents/a?library=timing"
    start = perf_counter()
    results: dict[int, Row] = {}
    for count in [900, 700, 1]:
        text = "\n".join(f"E17 第 {i} 条售后记录" for i in range(count))
        submitted = perf_counter()
        r = c.post(path, headers=header, json={"text": text}).raise_for_status()
        results[r.json()["version"]] = dict(
            lines=count,
            submit_ms=round((perf_counter() - submitted) * 1000),
            sent_ms=round((submitted - start) * 1000),
        )

    def check() -> bool:
        status = c.get(path, headers=header).raise_for_status().json()
        for doc in status["versions"]:
            if doc["version"] not in results:
                continue
            row = results[doc["version"]]
            elapsed = round((perf_counter() - start) * 1000) - row["sent_ms"]
            if doc["progress"] > 0:
                row.setdefault("first_progress_ms", elapsed)
            if doc["status"] == "ready":
                row.setdefault("ready_ms", elapsed)
                row["deliveries"] = doc["deliveries"]
            assert doc["status"] != "failed"
        return all("ready_ms" in r for r in results.values())

    wait(check)
    write_report(
        "documents-mock.json",
        dict(
            mode="mock",
            created=datetime.now(UTC).isoformat(),
            workers=2,
            queue="doc_ingest",
            results=results,
        ),
    )
