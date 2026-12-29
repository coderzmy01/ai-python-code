"""按发布版本检索。默认使用确定性向量，真实模式可选语义向量。"""

import asyncio
import json
import os
import re
from contextlib import suppress
from hashlib import sha256
from uuid import uuid4

import httpx
from fastapi import HTTPException

from hub import corpus, profiles
from hub.db import Row, Stores, encode, one, rows
from hub.files import split

MANUALS = {
    "a": "E17 请先核对设备型号，再拍下报错照片。\nE26 请提供订单号。",
    "b": "E17 请先核对产品批次，再预约售后回访。\nE26 请确认购买日期。",
}


# 英文型号保持完整，汉字逐字分隔以便 simple 全文索引识别。
def terms(value: str) -> list[str]:
    return re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", value.lower()) or ["other"]


def embedding(value: str) -> list[int]:
    vector = [0] * 32
    for term in terms(value):
        vector[sha256(term.encode()).digest()[0] % 32] += 1
    return vector


# 上传后先取得版本号。此时用户仍然只能读到发布指针指向的版本。
def scope(tenant: str, library: str) -> str:
    return tenant if library == "manual" else tenant + "/" + library


# 编码器绑定到文档版本。查询和建库始终使用相同空间。
async def vectors(parts: list[str]) -> list[list[float]]:
    if not profiles.live():
        raise HTTPException(503, "真实向量仅在 real 环境启用")
    url, headers = profiles.endpoint("glm")
    collected: list[list[float]] = []
    async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
        for i in range(0, len(parts), 8):
            chunk = parts[i : i + 8]
            response = await client.post(
                url + "/embeddings",
                headers=headers,
                json={"input": chunk, "model": "embedding-3"},
            )
            response.raise_for_status()
            batch = sorted(response.json()["data"], key=lambda v: v["index"])
            if len(batch) != len(chunk):
                raise ValueError("向量条目数有误")
            collected.extend(row["embedding"] for row in batch)
    return collected


async def upload(db: Stores, tenant: str, body: str, fault: bool = False) -> int:
    async with db.pg.begin() as c:
        await rows(
            c,
            """INSERT INTO documents(tenant) VALUES(:t)
            ON CONFLICT DO NOTHING""",
            t=tenant,
        )
        data = await one(
            c,
            """INSERT INTO document_versions
            (tenant,body,status,fault,encoder) VALUES (:t,:b,'building',:f,:enc)
            RETURNING version""",
            t=tenant,
            b=body,
            f=fault,
            enc="embedding-3"
            if profiles.live() and os.getenv("HUB_EMBEDDING") == "embedding-3"
            else "local",
        )
        return int(data["version"])


# 灰度和全量发布都在行锁内检查，晚到的旧任务不能回滚版本。
async def publish(
    db: Stores,
    tenant: str,
    version: int,
    preview: bool = False,
    readers: list[str] | None = None,
) -> None:
    async with db.pg.begin() as c:
        doc = await one(
            c, "SELECT * FROM documents WHERE tenant=:t FOR UPDATE", t=tenant
        )
        item = await one(
            c,
            """SELECT status FROM document_versions
            WHERE tenant=:t AND version=:v""",
            t=tenant,
            v=version,
        )
        if item.get("status") != "ready" or version < max(
            doc["active"], doc["preview"]
        ):
            raise HTTPException(409, "版本尚未就绪或已过期")
        if preview:
            await rows(
                c,
                "UPDATE documents SET preview=:v,readers=:ids WHERE tenant=:t",
                ids=readers,
                t=tenant,
                v=version,
            )
        else:
            await rows(
                c,
                "UPDATE documents SET active=:v,preview=0,readers=NULL WHERE tenant=:t",
                t=tenant,
                v=version,
            )


# 进度保存在数据库，同时发布快照。重连后仍可通过版本接口查询。
async def push(db: Stores, version: int, percent: int) -> None:
    channel = f"progress:{version}"
    await db.cache.set(channel, str(percent), ex=3600)
    await db.command("PUBLISH", channel, str(percent))


# 同一版本只有当前租约持有者能写入向量检查点及最终结果。
async def renew(db: Stores, version: int, owner: str) -> bool:
    async with db.pg.begin() as c:
        doc = await one(
            c,
            """UPDATE document_versions
            SET lease_until=now()+interval '90 seconds'
            WHERE version=:v AND owner=:o AND status='building'
            AND lease_until>now() RETURNING version""",
            v=version,
            o=owner,
        )
        return bool(doc)


async def heartbeat(db: Stores, version: int, owner: str) -> None:
    while True:
        await asyncio.sleep(20)
        if not await renew(db, version, owner):
            return


# 每八片保存一次。上游已经执行但本地尚未落盘的批次，仍有重复风险。
async def build_vectors(
    db: Stores, version: int, owner: str, chunks: list[str]
) -> list[list[float]]:
    output: list[list[float]] = []
    async with db.pg.connect() as c:
        saved = await rows(
            c,
            """SELECT start_pos,vectors FROM vector_batches
            WHERE version=:v""",
            v=version,
        )
    batches = {r["start_pos"]: r["vectors"] for r in saved}
    for i in range(0, len(chunks), 8):
        if i in batches:
            output.extend(batches[i])
            continue
        if not await renew(db, version, owner):
            return []
        batch = await vectors(chunks[i : i + 8])
        percent = 25 + min(70, (i + len(batch)) * 70 // len(chunks))
        async with db.pg.begin() as c:
            if not await one(
                c,
                """UPDATE document_versions SET progress=:p
                WHERE version=:v AND owner=:o AND lease_until>now()
                AND status='building' RETURNING version""",
                v=version,
                o=owner,
                p=percent,
            ):
                return []
            await rows(
                c,
                """INSERT INTO vector_batches VALUES
                (:v,:pos,CAST(:data AS jsonb))""",
                v=version,
                pos=i,
                data=encode(batch),
            )
        output.extend(batch)
        await push(db, version, percent)
    return output


async def ingest(
    db: Stores, version: int, slow: bool = True, delivery: int = 0
) -> None:
    owner = uuid4().hex
    async with db.pg.begin() as c:
        doc = await one(
            c,
            """UPDATE document_versions
            SET owner=:o,lease_until=now()+interval '90 seconds',
                progress=greatest(25,progress)
            WHERE version=:v AND status='building' AND (:n=0 OR deliveries=:n)
            AND (lease_until IS NULL OR lease_until<=now()) RETURNING *""",
            v=version,
            o=owner,
            n=delivery,
        )
    if not doc:
        return
    pulse = asyncio.create_task(heartbeat(db, version, owner))
    try:
        await push(db, version, doc["progress"])
        if slow:
            await asyncio.sleep(1)
        if doc["fault"]:
            raise ValueError("模拟向量化失败")
        chunks = split(doc["body"])
        semantic: list[list[float]] = []
        if doc["encoder"] == "embedding-3":
            semantic = await build_vectors(db, version, owner, chunks)
            if len(semantic) != len(chunks):
                return
        async with db.pg.begin() as c:
            if not await one(
                c,
                """SELECT version FROM document_versions
                WHERE version=:v AND owner=:o AND status='building'
                AND lease_until>now() FOR UPDATE""",
                v=version,
                o=owner,
            ):
                return
            for i, part in enumerate(chunks):
                await rows(
                    c,
                    """INSERT INTO document_chunks VALUES
                    (:v,:p,:s,CAST(:j AS jsonb),to_tsvector('simple',:words),
                     CAST(:embedding AS vector),CAST(:sem AS vector))""",
                    v=version,
                    p=i,
                    s=part,
                    j=encode({"tenant": doc["tenant"]}),
                    words=" ".join(terms(part)),
                    embedding=encode(embedding(part)),
                    sem=encode(semantic[i]) if semantic else None,
                )
            await rows(
                c,
                """UPDATE document_versions SET progress=100,status='ready',
                error='',owner=NULL,lease_until=NULL WHERE version=:v""",
                v=version,
            )
            await rows(c, "DELETE FROM dead_letter_tasks WHERE version=:v", v=version)
            await rows(c, "DELETE FROM vector_batches WHERE version=:v", v=version)
        await push(db, version, 100)
    finally:
        pulse.cancel()
        with suppress(asyncio.CancelledError):
            await pulse
        async with db.pg.begin() as c:
            await rows(
                c,
                """UPDATE document_versions SET owner=NULL,lease_until=NULL
                WHERE version=:v AND owner=:o""",
                v=version,
                o=owner,
            )


async def seed(db: Stores) -> None:
    for tenant, manual in MANUALS.items():
        async with db.pg.connect() as c:
            doc = await one(c, "SELECT active FROM documents WHERE tenant=:t", t=tenant)
        if not doc.get("active"):
            version = await upload(db, tenant, manual)
            await ingest(db, version, False)
            await publish(db, tenant, version)

    for company in corpus.BOOKS:
        name = scope(company, "handbook")
        async with db.pg.connect() as c:
            existing = await one(
                c, "SELECT active FROM documents WHERE tenant=:t", t=name
            )
        if existing:
            continue
        for text in corpus.editions(company):
            v = await upload(db, name, text)
            await ingest(db, v, False)
            await publish(db, name, v)


DEMO_TRAINERS = ("trainer", "trainer2", "trainer3")


async def reviewers(db: Stores, tenant: str, library: str) -> list[Row]:
    async with db.bill.connect() as c:
        people = await rows(
            c,
            """SELECT id,title FROM members
           WHERE tenant=:t AND enabled AND role='trainer'
           AND FIND_IN_SET(:lib,libraries)""",
            t=tenant,
            lib=library,
        )
        if not profiles.live():
            people += await rows(
                c,
                """SELECT app AS id,title FROM api_keys
             WHERE tenant=:t AND app IN ('trainer','trainer2','trainer3')
             AND enabled AND can_read AND NOT require_member AND NOT live
             AND (expires IS NULL OR expires>UTC_TIMESTAMP())
             AND FIND_IN_SET(:lib,libraries)
             ORDER BY app""",
                t=tenant,
                lib=library,
            )
        return people


# 凭据代表已授权的应用，培训账号由平台预置。用户不能传 tenant 或 preview。
async def effective(db: Stores, app: Row, library: str = "manual") -> int:
    if not app["can_read"] or library not in app["libraries"].split(","):
        raise HTTPException(403, "当前凭据无权读取该知识库")
    async with db.pg.connect() as c:
        doc = await one(
            c,
            "SELECT * FROM documents WHERE tenant=:t",
            t=scope(app["tenant"], library),
        )
    if doc and doc["preview"]:
        who = app.get("actor") or app["app"]
        allowed = app.get("role") == "trainer" or (
            not app.get("actor") and not profiles.live() and who in DEMO_TRAINERS
        )
        if allowed and (doc["readers"] is None or who in doc["readers"]):
            return int(doc["preview"])
    if not doc or not doc["active"]:
        raise HTTPException(404, "尚未发布文档")
    return int(doc["active"])


# 先在企业和版本内排名，再用明确的错误码或文本证据筛选。向量近邻
# 只能作为候选，不能单独证明模拟向量和用户问题相关。
SQL = """
WITH candidates AS (
  SELECT content,pos,ts_rank(words,to_tsquery('simple',:query)) AS ft,
      CASE WHEN semantic IS NOT NULL THEN 1-(semantic <=> CAST(:real AS vector))
      ELSE 1-(embedding <=> CAST(:vec AS vector)) END AS similarity
  FROM document_chunks
  WHERE version=:version AND labels @> CAST(:label AS jsonb)
), ranked AS (
  SELECT *,row_number() OVER(ORDER BY ft DESC,pos) AS lexical_rank,
    row_number() OVER(ORDER BY similarity DESC,pos) AS vector_rank
  FROM candidates
)
SELECT *, (CASE WHEN ft>0 THEN 1.0/(60+lexical_rank) ELSE 0 END
    + 1.0/(60+vector_rank))::double precision AS score FROM ranked
ORDER BY score DESC,pos
"""


def phrases(text: str) -> set[str]:
    tokens = terms(text)
    return {a + b for a, b in zip(tokens, tokens[1:], strict=False)} | {
        w for w in tokens if len(w) > 1 and w != "other"
    }


async def inspect(db: Stores, tenant: str, version: int, query: str) -> Row:
    async with db.pg.connect() as c:
        doc = await one(
            c,
            """SELECT encoder FROM document_versions
            WHERE tenant=:t AND version=:v""",
            t=tenant,
            v=version,
        )
    if not doc:
        raise HTTPException(404, "找不到版本")
    semantic = doc["encoder"] == "embedding-3"
    real = encode((await vectors([query]))[0]) if semantic else None
    # 演示词典只用于售后手册，不把业务短语套在自建知识库上。
    handbook = tenant.endswith("/handbook")
    if handbook:
        for phrase, canonical in {
            "免费修": "保修",
            "质保": "保修",
            "开票": "发票",
            "寄回费用": "运费",
            "钱什么时候到": "退款",
            "退钱": "退款",
            "快递": "物流",
        }.items():
            query = query.replace(phrase, canonical)
    words = terms(query)
    codes = list(dict.fromkeys(w for w in words if re.fullmatch(r"e[0-9]+", w)))
    async with db.pg.connect() as c:
        matches = await rows(
            c,
            SQL,
            version=version,
            label=encode({"tenant": tenant}),
            query=" | ".join(sorted(set(words))[:256]),
            real=real,
            vec=json.dumps(embedding(query)),
        )
    source, _, library = tenant.partition("/")
    label = source.upper() + "-" + (library or "售后手册") + f" · v{version}"
    if library == "handbook" and source in ("a", "b"):
        label = ("甲" if source == "a" else "乙") + f"企业 · 售后手册 v{version}"
    chosen: list[Row] = []
    selected: set[str] = set()
    anchors = phrases(
        re.sub(
            r"请先|请问|可以|怎么|如何|告诉我|请提供|帮我|客户|需要|我想", " ", query
        )
    )
    intents = [
        "保修",
        "延保",
        "清洗",
        "退货",
        "换货",
        "退款",
        "安装",
        "发票",
        "工资",
        "报销",
        "维修",
        "物流",
        "运费",
        "改地址",
        "配送",
        "配件",
    ]
    needed = {intent for intent in intents if intent in query}
    if "运费" in needed and re.search("退货的?运费", query):
        needed.discard("退货")
    if "延保" in needed and "延长保修" in query:
        needed.discard("保修")
    targets = set(codes) | needed
    for candidate in matches:
        text = candidate["content"]
        covered = set(codes) & set(terms(text))
        # 一次提问可由多个段落共同覆盖。只接受明确对应的条款。
        title = text.split("】", 1)[0] if handbook and text.startswith("【") else text
        for topic in needed:
            if topic in title or (topic == "物流" and "配送查询" in title):
                covered.add(topic)
        common = anchors & phrases(text)
        relevant = bool(common) or (semantic and candidate["similarity"] >= 0.65)
        reason = "无直接依据"
        if targets:
            relevant = bool(covered - selected)
            reason = (
                "命中 " + "、".join(sorted(covered - selected))
                if relevant
                else "没有新增条款"
            )
        elif relevant:
            reason = "短语重叠" if common else "语义相似"
        candidate.update(source=label, reason=reason, accepted=False)
        if relevant and len(chosen) < 4:
            candidate["accepted"] = True
            chosen.append(candidate)
            selected.update(covered)
    return dict(
        version=version,
        encoder=doc["encoder"],
        data=chosen,
        missing=sorted(targets - selected),
        candidates=matches[:12],
    )


async def retrieve(db: Stores, tenant: str, version: int, query: str) -> list[Row]:
    result = await inspect(db, tenant, version, query)
    return result["data"]


async def evaluate(db: Stores, company: str, version: int) -> Row:
    tenant = scope(company, "handbook")
    async with db.pg.connect() as c:
        ready = await one(
            c,
            """SELECT version FROM document_versions WHERE
            tenant=:t AND status='ready' AND encoder='local' AND version=:v""",
            t=tenant,
            v=version,
        )
    if not ready:
        raise HTTPException(404, "只能评测当前企业已就绪的本地手册")
    grades: list[Row] = []
    for query, expected in corpus.questions(company):
        grades.append(
            corpus.grade(query, expected, await retrieve(db, tenant, version, query))
        )
    returned = sum(len(g["actual"]) for g in grades)
    expected_count = sum(len(g["expected"]) for g in grades)
    negative = [g for g in grades if not g["expected"]]
    return dict(
        version=version,
        cases=grades,
        total=len(grades),
        passed=sum(g["correct"] for g in grades),
        precision=round(sum(g["matched"] for g in grades) / returned, 4)
        if returned
        else None,
        recall=round(sum(g["covered"] for g in grades) / expected_count, 4),
        refusals=sum(g["correct"] for g in negative),
        negatives=len(negative),
    )
