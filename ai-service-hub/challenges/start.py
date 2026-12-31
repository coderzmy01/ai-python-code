"""在用户指定的新目录里生成一份可独立修改、可验收的项目。"""

import argparse
import shutil
from pathlib import Path

# 以本文件位置反推项目根目录，复制时从这里取文件。
ROOT = Path(__file__).resolve().parents[1]

# 旧客户版本的行为。只在新建的副本里替换对应位置。
CASES = {
    # preview：试用版对全部演示主管可见，还没有按名单限制。
    "preview": (
        "knowledge.py",
        '    if doc and doc["preview"]:',
        '    if not doc or not doc["active"]:',
        """
    if doc and doc["preview"] and app["app"] in DEMO_TRAINERS:
        return int(doc["preview"])
""",
    ),
    # budget：预留只和总预算比较、不扣已用，并发请求会一起把额度花超。
    "budget": (
        "runs.py",
        "    usage = await summary(c, run)",
        "\n\nasync def overview(",
        """
    if amount > run["budget"]:
        raise HTTPException(402, "单次调用积分不足")
""",
    ),
    # retrieval：口语词不归一，免费修、质保这类说法匹配不到手册条文。
    "retrieval": (
        "knowledge.py",
        "    # 演示词典",
        "    words = terms(query)",
        """
    handbook = tenant.endswith("/handbook")
""",
    ),
    # paging：沿用 OFFSET 翻页，中途新增流水会让下一页重复上一页的行。
    "paging": (
        "reporting.py",
        "                AND (:before=0 OR l.seq<:before)",
        "            )\n        items:",
        '''
                ORDER BY l.seq DESC LIMIT 21 OFFSET :skip""",
                **args,
                s=state,
                skip=(page-1)*20,
''',
    ),
}


# 生成带旧行为的练习副本；目标必须是项目外一个还不存在的目录。
def prepare(case: str, destination: Path) -> None:
    # 拒绝写回参考工程，免得把练习改动混进原仓库。
    if destination.is_relative_to(ROOT):
        raise ValueError("为避免混入参考工程，请选择项目外的新目录")
    # 每项是（模块名、替换起点、替换终点、旧实现），按标记截掉中间一段。
    module, start, end, old = CASES[case]
    path = Path("src/hub") / module
    code = (ROOT / path).read_text()
    i = code.index(start)
    j = code.index(end, i + 1)
    # 用原文标记定位，不依赖行号，源码改动后也能找到位置。
    changed = code[:i] + old.strip("\n") + "\n" + code[j:]
    # 先编译一遍替换后的文本，语法有问题就在写盘前退出。
    compile(changed, str(path), "exec")
    destination.mkdir(parents=True, exist_ok=False)
    for folder in (
        "src",
        "tests",
        "alembic_ai",
        "alembic_billing",
        "samples",
        "checks",
    ):
        # 只收文本类文件，跳过缓存和符号链接。
        for source in (ROOT / folder).rglob("*"):
            if source.suffix not in {".py", ".html", ".json", ".csv", ".txt"}:
                continue
            if not source.is_file() or source.is_symlink():
                continue
            target = destination / source.relative_to(ROOT)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
    # 这些入口和部署文件按原样复制，副本可以独立启动和验收。
    for name in (
        "pyproject.toml",
        "uv.lock",
        ".python-version",
        "showcase.py",
        "customer.py",
        "verify.py",
        "locustfile.py",
        "demo.py",
        "docker-compose.yml",
        "stack.yml",
        "nginx.conf",
        "Dockerfile",
        ".dockerignore",
    ):
        shutil.copyfile(ROOT / name, destination / name)
    # 复制完再写替换过的模块，避免被原文件覆盖。
    (destination / path).write_text(changed)
    # 独立副本不能通过默认 Compose 名称复用原平台的卷和镜像。
    compose = destination / "docker-compose.yml"
    compose.write_text(compose.read_text().replace("name: sunday-hub31", ""))
    stack = destination / "stack.yml"
    stack.write_text(
        stack.read_text().replace(
            "sunday-hub31:local", "${COMPOSE_PROJECT_NAME}-practice:local"
        )
    )
    # 用对应练习说明当副本的 README，写清任务和验收条件。
    shutil.copyfile(ROOT / "challenges" / (case + ".md"), destination / "README.md")
    print("练习已经生成", destination)
    print("进入新目录，运行 uv run --locked python verify.py。首次验收应出现失败。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    # 可选值就是已登记的四个练习；目录参数会展开 ~ 并转成绝对路径。
    parser.add_argument("case", choices=list(CASES))
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    prepare(args.case, args.destination.expanduser().resolve())
