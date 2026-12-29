"""用临时 Compose 项目执行集成测试，不修改课堂数据。"""

import argparse
import os
import socket
import subprocess
import sys
from contextlib import ExitStack
from uuid import uuid4


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--drills", action="store_true", help="在临时全栈环境注入故障")
    parser.add_argument(
        "--load", action="store_true", help="在临时全栈环境执行两轮 Locust"
    )
    parser.add_argument("--compare", action="store_true", help="对照排队与缓存策略")
    parser.add_argument("--incidents", action="store_true", help="采集隔离故障工单")
    parser.add_argument(
        "--deploy", action="store_true", help="验证双进程热重载与不同问题分布"
    )
    parser.add_argument(
        "--scale",
        choices=["10000", "100000", "1000000"],
        help="账单规模，切片为十分之一",
    )
    parser.add_argument(
        "--browser", action="store_true", help="在临时全栈环境检查桌面和手机操作"
    )
    args = parser.parse_args()
    full = (
        args.drills
        or args.load
        or args.compare
        or args.incidents
        or args.deploy
        or args.browser
    )
    env = os.environ.copy()
    project = "hub-test-" + uuid4().hex[:10]
    compose = ["docker", "compose", "-p", project, "-f", "docker-compose.yml"]
    if full:
        compose.extend(["-f", "stack.yml"])
    # 让系统分配三个不同的测试端口。测试库由本次调用独占。
    with ExitStack() as leases:
        for name in ("PG_PORT", "MYSQL_PORT", "REDIS_PORT", "HUB_PORT"):
            sock = leases.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            env[name] = str(sock.getsockname()[1])
    env.update(
        HUB_WORKERS="2" if args.deploy else "0",
        HUB_IMAGE=project + ":local",
        HUB_TEST=project,
        HUB_MOCK_ORIGIN="",
        LLM_MODE="mock",
        HUB_ADMIN_TOKEN="",
        HUB_IN_CONTAINER="0",
        HUB_PG=f"postgresql+asyncpg://hub:classroom@127.0.0.1:{env['PG_PORT']}/hub",
        HUB_MYSQL="mysql+aiomysql://hub:classroom@127.0.0.1:"
        + env["MYSQL_PORT"]
        + "/hub?charset=utf8mb4",
        HUB_REDIS="redis://127.0.0.1:" + env["REDIS_PORT"],
    )
    try:
        if full:
            subprocess.run([*compose, "build", "api"], env=env, check=True)
        subprocess.run([*compose, "up", "-d", "--wait"], env=env, check=True)
        if args.browser:
            subprocess.run(
                [
                    "uv",
                    "run",
                    "--locked",
                    "--with",
                    "playwright==1.66.1",
                    "python",
                    "checks/browser.py",
                ],
                env=env,
                check=True,
            )
        if args.scale:
            subprocess.run(
                [sys.executable, "-m", "hub.scale"],
                env=env | {"HUB_SCALE": args.scale},
                check=True,
            )
        if full:
            from hub.drills import exercise

            exercise(compose, env, args.drills, args.load, args.compare, args.incidents)
        elif not args.scale:
            subprocess.run([sys.executable, "-m", "pytest", "-q"], env=env, check=True)
    finally:
        subprocess.run([*compose, "down", "-v"], env=env, check=True)
        if full:
            subprocess.run(["docker", "image", "rm", env["HUB_IMAGE"]], check=False)


if __name__ == "__main__":
    main()
