"""只在 verify.py 的临时数据库内建会话临时表。保存执行计划和返回结果校验。"""

import asyncio
import os
from datetime import UTC, datetime
from statistics import median
from time import perf_counter

from sqlalchemy.ext.asyncio import AsyncConnection

from hub.benchmark import write_report
from hub.db import Row, one, rows, stores


async def measure(c: AsyncConnection, sql: str) -> tuple[list[Row], float]:
    times: list[float] = []
    result: list[Row] = []
    for _ in range(4):
        start = perf_counter()
        result = await rows(c, sql)
        times.append((perf_counter() - start) * 1000)
    return result, round(median(times[1:]), 3)


async def pages(c: AsyncConnection, n: int) -> Row:
    # 与账务列表相同的应用、顺序、费用三列。模型正文不参与排序。
    await rows(
        c,
        """CREATE TEMPORARY TABLE scale_ledger(
        seq BIGINT PRIMARY KEY,app VARCHAR(48),cost INT,
        INDEX app_page(app,seq,cost)) ENGINE=InnoDB""",
    )
    digits = (
        "(SELECT 0 d " + " ".join(f"UNION ALL SELECT {i}" for i in range(1, 10)) + ")"
    )
    source = " CROSS JOIN ".join(digits + " d" + str(i) for i in range(4))
    number = "+".join(f"d{i}.d*{10**i}" for i in range(4))
    for start in range(0, n, 10000):
        await rows(
            c,
            f"""INSERT INTO scale_ledger
            SELECT ({number})+:start,'aftercare-a',32 FROM {source}""",
            start=start,
        )
    query = "SELECT seq,cost FROM scale_ledger WHERE app='aftercare-a' "
    offset = query + f"ORDER BY seq DESC LIMIT 20 OFFSET {n - 20}"
    cursor = query + "AND seq<20 ORDER BY seq DESC LIMIT 20"
    a, t1 = await measure(c, offset)
    b, t2 = await measure(c, cursor)
    assert a == b and len(a) == 20 and a[-1]["seq"] == 0
    res: Row = dict(
        rows=n,
        offset_ms=t1,
        cursor_ms=t2,
        same_page=True,
        offset=await one(c, "EXPLAIN ANALYZE " + offset),
        cursor=await one(c, "EXPLAIN ANALYZE " + cursor),
    )
    await rows(c, "DROP TEMPORARY TABLE scale_ledger")
    return res


async def vectors(c: AsyncConnection, n: int) -> Row:
    # 固定种子生成 32 维向量。对照精确前十与近似索引的租户后过滤结果。
    await rows(c, "SELECT setseed(0.31)")
    await rows(
        c,
        """CREATE TEMP TABLE scale_chunks(
        id int,tenant int,embedding vector(32),words tsvector)""",
    )
    vec = "ARRAY[" + ",".join(["random()"] * 32) + "]::vector"
    await rows(
        c,
        f"""INSERT INTO scale_chunks
       SELECT i,i%10,{vec},to_tsvector('simple',
       CASE WHEN i%13=0 THEN 'e17' ELSE 'invoice' END)
       FROM generate_series(1,{n}) i""",
    )
    await rows(c, "ANALYZE scale_chunks")
    probe = "'[" + ",".join(["0.5"] * 32) + "]'::vector"
    search = f"""SELECT id FROM scale_chunks WHERE tenant=3
                 ORDER BY embedding <=> {probe} LIMIT 10"""
    exact, t = await measure(c, search)
    await rows(c, "SET LOCAL maintenance_work_mem='32MB'")
    await rows(
        c, "CREATE INDEX ON scale_chunks USING hnsw(embedding vector_cosine_ops)"
    )
    await rows(c, "CREATE INDEX ON scale_chunks USING gin(words)")
    await rows(c, "ANALYZE scale_chunks")
    result: Row = dict(
        chunks=n, tenants=10, exact_ms=t, exact_ids=[x["id"] for x in exact]
    )
    for ef in (40, 300):
        await rows(c, f"SET LOCAL hnsw.ef_search={ef}")
        near, t2 = await measure(c, search)
        assert all(x["id"] % 10 == 3 for x in near)
        result[str(ef)] = dict(
            ms=t2,
            found=len(near),
            correct=sum(x in exact for x in near),
            plan=await rows(c, "EXPLAIN (ANALYZE, BUFFERS) " + search),
        )
    full = (
        "SELECT id FROM scale_chunks WHERE tenant=3 "
        "AND words @@ to_tsquery('simple','e17')"
    )
    found, t3 = await measure(c, full)
    assert found and all(x["id"] % 10 == 3 and x["id"] % 13 == 0 for x in found)
    result["lexical"] = dict(
        found=len(found), ms=t3, plan=await rows(c, "EXPLAIN (ANALYZE,BUFFERS) " + full)
    )
    await rows(c, "DROP TABLE pg_temp.scale_chunks")
    return result


async def run() -> None:
    if (
        not os.getenv("HUB_TEST", "").startswith("hub-test-")
        or os.getenv("LLM_MODE") != "mock"
    ):
        raise ValueError("请用 verify.py --scale 指定规模")
    report: Row = dict(mode="mock", created=datetime.now(UTC).isoformat(), groups=[])
    async with stores() as db:
        await db.setup()
        for n in [10000, 100000, 1000000]:
            async with db.bill.begin() as my, db.pg.begin() as pg:
                a = await pages(my, n)
                b = await vectors(pg, n // 10)
                report["groups"].append(dict(mysql=a, pg=b))
                print(
                    "scale",
                    n,
                    a["offset_ms"],
                    a["cursor_ms"],
                    b["40"]["found"],
                    b["300"]["found"],
                    flush=True,
                )
            if n >= int(os.environ["HUB_SCALE"]):
                break
    write_report("scale-mock.json", report)


if __name__ == "__main__":
    asyncio.run(run())
