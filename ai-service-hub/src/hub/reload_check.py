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


# 验证 gunicorn 滚动重载：长流不中断，进程全部换新，指标计数不丢。
def rolling(
    c: httpx.Client,
    docker: Callable[..., str],
    wait: Callable[[Callable[[], bool]], None],
) -> None:
    # 读 master 进程的 children 文件，得到当前所有 worker 的进程号。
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

    # 汇总 /metrics 里所有已完成请求计数，验证多进程指标累加。
    def count() -> int:
        raw = c.get("/metrics").raise_for_status().text
        return int(
            sum(
                float(n)
                for n in re.findall(r"^hub_requests_total\{[^}]+\} (\S+)", raw, re.M)
            )
        )

    # 启动时应该正好两个 worker。
    old = processes()
    assert len(old) == 2, old
    before = count()
    # 发一笔首段很快、段间 3.5 秒的流，保证重载信号到达时请求还在进行中。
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
        # 读到第一段后给 master 发 HUP 触发滚动重载，再把剩余流读完应仍收到 [DONE]。
        docker("exec", "-T", "api", "sh", "-c", "kill -HUP $(cat /tmp/hub-master.pid)")
        assert "[DONE]" in "".join(lines)
    # 等两个旧进程都被替换成新进程。
    wait(lambda: len(processes()) == 2 and not old.intersection(processes()))
    # 指标计数只增加 1，说明跨进程统计没丢。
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


# 验证多个网关进程共同计量：8 并发在四种问题分布下的回源次数。
def distribution(c: httpx.Client) -> None:
    overview: list[Row] = []
    for mode in ["完全相同", "四种问题", "全部不同", "同问跨企业"]:
        seed = uuid4().hex[:8]

        # 每轮用随机前缀保证问题不撞历史缓存；n 是本组不同问题的数量。
        def ask(i: int, mode: str = mode, seed: str = seed) -> Row:
            n = {"完全相同": 1, "四种问题": 4, "全部不同": 8, "同问跨企业": 1}[mode]
            # 跨企业组把请求平分给企业 A 和企业 B，验证缓存不跨企业复用。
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
            # 回答里要含本企业手册的关键词，证明没串到别家企业。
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
        # 统计尝试数、命中数、费用和中位耗时。
        summary: Row = dict(
            title=mode,
            n=len(batch),
            attempts=sum(x["attempts"] for x in batch),
            hits=sum(x["cached"] for x in batch),
            cost=sum(x["cost"] for x in batch),
            p50=median(x["ms"] for x in batch),
        )
        # 期望回源次数依次为 1、4、8、2（跨企业同问要各回源一次）。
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
    # 从控制台取管理员令牌。
    m = re.search(r"initial\s*=\s*'([^']+)'", c.get("/console").text)
    assert m
    header = {"X-Console": m[1]}
    path = "/lab/documents/a?library=timing"
    # 连续提交 900、700、1 行三个文档任务，记录各自的提交耗时。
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

    # 轮询版本状态，记下首次看到进度和完成的时间；出现失败直接断言。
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

    # 等三个任务都完成后再写报告。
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
