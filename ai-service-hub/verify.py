"""用临时 Compose 项目执行集成测试，不修改课堂数据。

每次都新建一套临时容器和卷，结束后删除。
"""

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
    # 这些选项共用完整全栈环境；不选时只起中间件，在本机跑 pytest。
    full = (
        args.drills
        or args.load
        or args.compare
        or args.incidents
        or args.deploy
        or args.browser
    )
    env = os.environ.copy()
    # 每次运行生成独立项目名，避免碰到课堂正在用的容器和卷。
    project = "hub-test-" + uuid4().hex[:10]
    compose = ["docker", "compose", "-p", project, "-f", "docker-compose.yml"]
    if full:
        # 全栈选项再加上 stack.yml，补齐 Nginx、模拟模型等容器。
        compose.extend(["-f", "stack.yml"])
    # 让系统分配三个不同的测试端口。测试库由本次调用独占。
    with ExitStack() as leases:
        for name in ("PG_PORT", "MYSQL_PORT", "REDIS_PORT", "HUB_PORT"):
            sock = leases.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            env[name] = str(sock.getsockname()[1])
    # 统一用 mock 模式和临时库连接串，子进程与 Compose 都读这套变量。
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
            # 全栈环境要重新构建镜像；只跑 pytest 时直接复用现有镜像。
            subprocess.run([*compose, "build", "api"], env=env, check=True)
        # --wait 等所有容器健康后再开始验收。
        subprocess.run([*compose, "up", "-d", "--wait"], env=env, check=True)
        if args.browser:
            # 浏览器检查按需临时安装 Playwright，不进项目依赖。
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
            # 账单规模实验直接跑模块，数据由 hub.scale 自己生成。
            subprocess.run(
                [sys.executable, "-m", "hub.scale"],
                env=env | {"HUB_SCALE": args.scale},
                check=True,
            )
        if full:
            from hub.drills import exercise

            # 故障演练、压测、缓存对照和工单采集交给 hub.drills 编排。
            exercise(compose, env, args.drills, args.load, args.compare, args.incidents)
        elif not args.scale:
            # 默认只起中间件，测试进程跑在本机。
            subprocess.run([sys.executable, "-m", "pytest", "-q"], env=env, check=True)
    finally:
        # 无论成功失败都删掉本次临时容器和卷，避免残留占用内存。
        subprocess.run([*compose, "down", "-v"], env=env, check=True)
        if full:
            subprocess.run(["docker", "image", "rm", env["HUB_IMAGE"]], check=False)


if __name__ == "__main__":
    main()
