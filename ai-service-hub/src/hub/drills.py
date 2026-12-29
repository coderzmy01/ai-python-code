"""由 verify.py 在独立的 Compose 项目中运行，报告不含密钥或回答。"""

import csv
import json
import re
import subprocess
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from hub.benchmark import compare, write_report

type Row = dict[str, Any]
PATH = "/v1/chat/completions"
AUTH = {"Authorization": "Bearer demo-support"}


def wait_for(test: Callable[[], bool], timeout: int = 45) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if test():
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    raise RuntimeError("恢复条件未满足，请查看本轮日志")


def exercise(
    compose: list[str],
    env: dict[str, str],
    drills: bool,
    load: bool,
    comparison: bool = False,
    incidents: bool = False,
) -> None:
    name = env["HUB_TEST"]
    if (
        not re.fullmatch(r"hub-test-[a-f0-9]{10}", name)
        or compose
        != [
            "docker",
            "compose",
            "-p",
            name,
            "-f",
            "docker-compose.yml",
            "-f",
            "stack.yml",
        ]
        or env["LLM_MODE"] != "mock"
    ):
        raise ValueError("只允许在 verify.py 新建的隔离项目中演练")

    def docker(*args: str) -> str:
        result = subprocess.run(
            [*compose, *args],
            env=env,
            check=True,
            stdout=subprocess.PIPE,
            text=True,
            timeout=75,
        )
        return result.stdout.strip()

    def sql(statement: str) -> str:
        return docker(
            "exec",
            "-T",
            "mysql",
            "mysql",
            "-uhub",
            "-pclassroom",
            "-N",
            "hub",
            "-e",
            statement,
        )

    url = "http://127.0.0.1:" + env["HUB_PORT"]
    with httpx.Client(base_url=url, timeout=15, trust_env=False) as client:
        if env["HUB_WORKERS"] == "2":
            from hub.reload_check import distribution, documents, rolling

            rolling(client, docker, wait_for)
            distribution(client)
            documents(client, wait_for)
        if drills:
            failures(client, docker, sql)
        if load or comparison:
            sql(
                "UPDATE api_keys SET rpm=5000,tpm=500000 WHERE app='support';"
                "UPDATE quota_accounts SET rpm=5000,tpm=500000,balance=1000000 "
                "WHERE tenant='a'"
            )
        if load:
            for profile, users, ramp, duration in (
                ("steady", 3, 1, 60),
                ("burst", 15, 15, 15),
            ):
                prefix = "samples/locust-" + profile + "-current-mock"
                subprocess.run(
                    [
                        "uv",
                        "run",
                        "--locked",
                        "--with",
                        "locust==2.48.0",
                        "locust",
                        "-f",
                        "locustfile.py",
                        "--headless",
                        "--host",
                        url,
                        "-u",
                        str(users),
                        "-r",
                        str(ramp),
                        "-t",
                        str(duration) + "s",
                        "--stop-timeout",
                        "15",
                        "--csv",
                        prefix,
                        "--only-summary",
                    ],
                    env=env | {"FAULT": "none"},
                    check=True,
                )
                stats_path = Path(prefix + "_stats.csv")
                stats_path.write_text(stats_path.read_text())
                with stats_path.open() as f:
                    result = list(csv.DictReader(f))[-1]
                assert int(result["Request Count"]) > 0
                assert int(result["Failure Count"]) == 0
                print(profile, result, flush=True)
                for suffix in ("_exceptions", "_failures", "_stats_history"):
                    Path(prefix + suffix + ".csv").unlink(missing_ok=True)

        if comparison:
            compare(client)
        if incidents:
            from hub.incidents import collect

            collect(client, wait_for)


def failures(
    c: httpx.Client, docker: Callable[..., str], sql: Callable[[str], str]
) -> None:
    report: Row = {"LLM_MODE": "mock", "clock": "主动推进派发及冻结截止时间"}

    def login() -> dict[str, str]:
        html = c.get("/console").raise_for_status().text
        m = re.search(r"initial\s*=\s*'([^']+)'", html)
        if not m or "LLM_MODE=mock" not in html:
            raise RuntimeError("未连接到独立模拟平台")
        return {"X-Console": m[1]}

    def chat(key: str = "", slow: bool = False) -> httpx.Response:
        return c.post(
            PATH,
            headers=AUTH | {"Idempotency-Key": key or uuid4().hex},
            json=dict(
                model="smart-chat",
                messages=[dict(role="user", content="E17")],
                mock_fault="no_usage" if slow else "none",
                mock_ttft_ms=20,
                mock_chunk_ms=8000 if slow else 20,
            ),
        )

    def detail(rid: str) -> Row:
        return c.get("/v1/requests/" + rid, headers=AUTH).raise_for_status().json()

    def ready() -> bool:
        return c.get("/ready").is_success

    admin = login()
    print("01 / 强制退出网关，分别观察未派发与结果不明的两笔操作", flush=True)
    expires = str(int(time.time()) + 130)
    docker(
        "exec",
        "-T",
        "redis",
        "redis-cli",
        "ZADD",
        "slots:smart-chat",
        expires,
        "busy1",
        expires,
        "busy2",
    )
    a, b = uuid4().hex, uuid4().hex

    def operation(k: str, phase: str) -> str:
        return sql(
            f"SELECT rid FROM billing_ledgers WHERE idem='{k}' AND dispatch='{phase}'"
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        pool.submit(chat, a, True)
        wait_for(lambda: bool(operation(a, "started")), 6)
        pool.submit(chat, b, True)
        wait_for(lambda: bool(operation(b, "reserved")), 5)
        sent = operation(a, "started")
        waiting = operation(b, "reserved")
        docker("kill", "-s", "SIGKILL", "api")
    docker(
        "exec",
        "-T",
        "redis",
        "redis-cli",
        "DEL",
        "slots:smart-chat",
        "slots:smart-chat:waiting",
        "slots:smart-chat:alive",
    )
    docker("start", "api")
    wait_for(ready)
    admin = login()
    sql("UPDATE billing_ledgers SET deadline=UTC_TIMESTAMP() WHERE state='processing'")
    c.post("/lab/reconcile", headers=admin).raise_for_status()
    states = [detail(ident)["state"] for ident in [waiting, sent]]
    assert states == ["released", "pending_reconcile"], states
    receipt = {"amount": 0, "note": "模拟供应商确认免单"}
    c.post("/lab/adjust/" + sent, headers=admin, json=receipt).raise_for_status()
    assert sql("SELECT held FROM quota_accounts WHERE tenant='a'") == "0"
    report["gateway"] = {
        "before_send": states[0],
        "after_send": states[1],
        "held_after_confirmation": 0,
    }

    print("02 / 索引过程中杀死 Worker，等待定时任务补派", flush=True)
    doc = "/lab/documents/a?library=recovery"
    version = (
        c.post(doc, headers=admin, json={"text": "E17 重建索引"})
        .raise_for_status()
        .json()["version"]
    )

    def snapshot() -> Row:
        return c.get(doc, headers=admin).raise_for_status().json()["versions"][0]

    wait_for(lambda: snapshot()["progress"] == 25)
    docker("kill", "-s", "SIGKILL", "worker")
    assert snapshot()["status"] == "building"
    docker(
        "exec",
        "-T",
        "pg",
        "psql",
        "-U",
        "hub",
        "-c",
        "UPDATE document_versions SET retry_at=now(),lease_until=now() "
        f"WHERE version={version}",
    )
    docker("start", "worker")
    wait_for(lambda: snapshot()["status"] == "ready")
    info = snapshot()
    assert info["deliveries"] >= 2
    report["worker"] = {"deliveries": info["deliveries"], "status": info["status"]}

    print("03 / PostgreSQL 离线，核实账务与审计补投", flush=True)
    docker("stop", "-t", "2", "pg")
    assert not ready()
    rid = chat().raise_for_status().headers["X-Operation-ID"]
    before = detail(rid)
    assert before["state"] == "settled" and not before["audit"][0]["delivered"]
    docker("start", "pg")
    wait_for(ready)
    wait_for(lambda: bool(detail(rid)["audit"][0]["delivered"]))
    after = detail(rid)
    assert after["settlements"] == 1 and after["cost"] == before["cost"]
    report["postgres"] = {
        "cost": before["cost"],
        "audit_recovered": True,
        "settlements": after["settlements"],
    }

    print("04 / 停止 Redis，检查能否在预留前拒绝请求", flush=True)
    count = "SELECT count(*) FROM billing_ledgers"
    n = sql(count)
    docker("stop", "-t", "2", "redis")
    response = chat()
    assert response.status_code == 503 and sql(count) == n, response.status_code
    docker("start", "redis")
    wait_for(ready)
    assert chat().is_success
    report["redis"] = {"http": response.status_code, "new_bills": 0, "resumed": True}
    result = json.dumps(report, ensure_ascii=False, indent=2)
    write_report("drills-mock.json", report)
    print(result, flush=True)
