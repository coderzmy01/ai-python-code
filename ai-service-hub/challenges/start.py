"""在用户指定的新目录里生成一份可独立修改、可验收的项目。"""

import argparse
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 旧客户版本的行为。只在新建的副本里替换对应位置。
CASES = {
    "preview": (
        "knowledge.py",
        '    if doc and doc["preview"]:',
        '    if not doc or not doc["active"]:',
        """
    if doc and doc["preview"] and app["app"] in DEMO_TRAINERS:
        return int(doc["preview"])
""",
    ),
    "budget": (
        "runs.py",
        "    usage = await summary(c, run)",
        "\n\nasync def overview(",
        """
    if amount > run["budget"]:
        raise HTTPException(402, "单次调用积分不足")
""",
    ),
    "retrieval": (
        "knowledge.py",
        "    # 演示词典",
        "    words = terms(query)",
        """
    handbook = tenant.endswith("/handbook")
""",
    ),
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


def prepare(case: str, destination: Path) -> None:
    if destination.is_relative_to(ROOT):
        raise ValueError("为避免混入参考工程，请选择项目外的新目录")
    module, start, end, old = CASES[case]
    path = Path("src/hub") / module
    code = (ROOT / path).read_text()
    i = code.index(start)
    j = code.index(end, i + 1)
    changed = code[:i] + old.strip("\n") + "\n" + code[j:]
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
        for source in (ROOT / folder).rglob("*"):
            if source.suffix not in {".py", ".html", ".json", ".csv", ".txt"}:
                continue
            if not source.is_file() or source.is_symlink():
                continue
            target = destination / source.relative_to(ROOT)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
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
    shutil.copyfile(ROOT / "challenges" / (case + ".md"), destination / "README.md")
    print("练习已经生成", destination)
    print("进入新目录，运行 uv run --locked python verify.py。首次验收应出现失败。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=list(CASES))
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    prepare(args.case, args.destination.expanduser().resolve())
