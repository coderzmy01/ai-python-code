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
# 验收统一用演示客服应用和固定聊天路径。
PATH = "/v1/chat/completions"
AUTH = {"Authorization": "Bearer demo-support"}


# 轮询直到条件成立；期间网络错误忽略，超时抛错提示看日志。
def wait_for(test: Callable[[], bool], timeout: int = 45) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if test():
                return
        except httpx.HTTPError:
            pass
        # 每 0.25 秒重试一次。
        time.sleep(0.25)
    raise RuntimeError("恢复条件未满足，请查看本轮日志")


# 按 verify.py 选项执行隔离演练；先校验项目名、compose 参数和 mock 模式。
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

    # 在本次临时 Compose 项目里执行 docker compose 子命令，统一返回去掉首尾空白的输出。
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

    # 直接进 MySQL 容器查库改数，用于推进定时任务和核对账本。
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

    # 所有请求打本机临时端口，不走系统代理。
    url = "http://127.0.0.1:" + env["HUB_PORT"]
    with httpx.Client(base_url=url, timeout=15, trust_env=False) as client:
        # --deploy 时额外验证滚动重载、多进程分布和文档任务。
        if env["HUB_WORKERS"] == "2":
            from hub.reload_check import distribution, documents, rolling

            rolling(client, docker, wait_for)
            distribution(client)
            documents(client, wait_for)
        # 故障演练：强杀网关、Worker、停 PG 和停 Redis 四个场景。
        if drills:
            failures(client, docker, sql)
        # 压测和缓存对照前先放宽客服应用与企业 A 的限流和余额，免得被 429 干扰。
        if load or comparison:
            sql(
                "UPDATE api_keys SET rpm=5000,tpm=500000 WHERE app='support';"
                "UPDATE quota_accounts SET rpm=5000,tpm=500000,balance=1000000 "
                "WHERE tenant='a'"
            )
        # 两轮压测：稳定 3 个用户跑 60 秒，突发 15 个用户跑 15 秒。
        if load:
            for profile, users, ramp, duration in (
                ("steady", 3, 1, 60),
                ("burst", 15, 15, 15),
            ):
                # 结果 CSV 按轮次写进 samples/，方便之后核对。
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
                # 汇总轮次必须有请求且零失败。
                assert int(result["Request Count"]) > 0
                assert int(result["Failure Count"]) == 0
                print(profile, result, flush=True)
                # 删除 Locust 的明细文件，只留汇总 stats。
                for suffix in ("_exceptions", "_failures", "_stats_history"):
                    Path(prefix + suffix + ".csv").unlink(missing_ok=True)

        # 缓存与排队对照：固定问题、三组配置各跑三轮。
        if comparison:
            compare(client)
        # 现场采集故障工单并写入 samples。
        if incidents:
            from hub.incidents import collect

            collect(client, wait_for)


# 故障演练脚本：模拟四种故障，核对最终账务状态和恢复结果。
def failures(
    c: httpx.Client, docker: Callable[..., str], sql: Callable[[str], str]
) -> None:
    report: Row = {"LLM_MODE": "mock", "clock": "主动推进派发及冻结截止时间"}

    # 从控制台页面拿管理员令牌，顺便确认连的是模拟环境。
    def login() -> dict[str, str]:
        html = c.get("/console").raise_for_status().text
        m = re.search(r"initial\s*=\s*'([^']+)'", html)
        if not m or "LLM_MODE=mock" not in html:
            raise RuntimeError("未连接到独立模拟平台")
        return {"X-Console": m[1]}

    # 发一笔固定提问；slow=True 用缺用量的慢响应，首段后等 8 秒。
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

    # 按业务编号查详情。
    def detail(rid: str) -> Row:
        return c.get("/v1/requests/" + rid, headers=AUTH).raise_for_status().json()

    # 就绪接口返回成功说明 API 已恢复。
    def ready() -> bool:
        return c.get("/ready").is_success

    admin = login()
    print("01 / 强制退出网关，分别观察未派发与结果不明的两笔操作", flush=True)
    # 用两个假成员占住主模型的三个名额中的两个，只留一个给后面的第一笔请求。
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

    # 第一笔发出并被标记 started，第二笔还在等名额时直接强杀 api 容器。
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
    # 把处理期限拨到现在后手动触发核对：没发出的第二笔应释放，已发出的第一笔转待核对。
    sql("UPDATE billing_ledgers SET deadline=UTC_TIMESTAMP() WHERE state='processing'")
    c.post("/lab/reconcile", headers=admin).raise_for_status()
    states = [detail(ident)["state"] for ident in [waiting, sent]]
    assert states == ["released", "pending_reconcile"], states
    # 人工核对填 0 积分，冻结额随之归零。
    receipt = {"amount": 0, "note": "模拟供应商确认免单"}
    c.post("/lab/adjust/" + sent, headers=admin, json=receipt).raise_for_status()
    assert sql("SELECT held FROM quota_accounts WHERE tenant='a'") == "0"
    report["gateway"] = {
        "before_send": states[0],
        "after_send": states[1],
        "held_after_confirmation": 0,
    }

    print("02 / 索引过程中杀死 Worker，等待定时任务补派", flush=True)
    # 场景 2：上传新手册，进度到 25 时杀掉 Worker，制造重新派发。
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
    # 手工把重试时间和租约拨到过去，再重启 Worker 让它重新领取任务。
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
    # 至少派发两次，说明中断的任务被补派并完成。
    assert info["deliveries"] >= 2
    report["worker"] = {"deliveries": info["deliveries"], "status": info["status"]}

    print("03 / PostgreSQL 离线，核实账务与审计补投", flush=True)
    # 场景 3：停掉 PostgreSQL，此时业务仍能结算，但审计事件留在待投递。
    docker("stop", "-t", "2", "pg")
    assert not ready()
    rid = chat().raise_for_status().headers["X-Operation-ID"]
    before = detail(rid)
    assert before["state"] == "settled" and not before["audit"][0]["delivered"]
    docker("start", "pg")
    wait_for(ready)
    # PG 恢复后定时任务会把审计补投到位，结算数和费用不变。
    wait_for(lambda: bool(detail(rid)["audit"][0]["delivered"]))
    after = detail(rid)
    assert after["settlements"] == 1 and after["cost"] == before["cost"]
    report["postgres"] = {
        "cost": before["cost"],
        "audit_recovered": True,
        "settlements": after["settlements"],
    }

    print("04 / 停止 Redis，检查能否在预留前拒绝请求", flush=True)
    # 场景 4：停掉 Redis，请求应在限流或预留前被拒绝，不产生新账单。
    count = "SELECT count(*) FROM billing_ledgers"
    n = sql(count)
    docker("stop", "-t", "2", "redis")
    response = chat()
    assert response.status_code == 503 and sql(count) == n, response.status_code
    docker("start", "redis")
    wait_for(ready)
    # Redis 恢复后请求重新可用。
    assert chat().is_success
    report["redis"] = {"http": response.status_code, "new_bills": 0, "resumed": True}
    # 汇总四个场景的观察结果写入样例文件。
    result = json.dumps(report, ensure_ascii=False, indent=2)
    write_report("drills-mock.json", report)
    print(result, flush=True)
