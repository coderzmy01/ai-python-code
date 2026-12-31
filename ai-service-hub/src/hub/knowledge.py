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

# 默认 manual 库的种子手册：企业 A 和企业 B 各有两条错误码处理说明。
MANUALS = {
    "a": "E17 请先核对设备型号，再拍下报错照片。\nE26 请提供订单号。",
    "b": "E17 请先核对产品批次，再预约售后回访。\nE26 请确认购买日期。",
}


# 英文型号保持完整，汉字逐字分隔以便 simple 全文索引识别。
def terms(value: str) -> list[str]:
    return re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", value.lower()) or ["other"]


# 本地确定性向量：按词哈希到 32 维并累加词频，不调用外部模型。
def embedding(value: str) -> list[int]:
    vector = [0] * 32
    for term in terms(value):
        vector[sha256(term.encode()).digest()[0] % 32] += 1
    return vector


# 存储用的租户键：manual 库仍用企业字母，其他库拼成「企业/库名」。
def scope(tenant: str, library: str) -> str:
    return tenant if library == "manual" else tenant + "/" + library


# 编码器绑定到文档版本。查询和建库始终使用相同空间。
async def vectors(parts: list[str]) -> list[list[float]]:
    # 真实向量只在 real 模式启用，mock 不调用外部 embedding 服务。
    if not profiles.live():
        raise HTTPException(503, "真实向量仅在 real 环境启用")
    url, headers = profiles.endpoint("glm")
    collected: list[list[float]] = []
    async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
        # 每批最多 8 段，分批请求真实 embedding 接口。
        for i in range(0, len(parts), 8):
            chunk = parts[i : i + 8]
            response = await client.post(
                url + "/embeddings",
                headers=headers,
                json={"input": chunk, "model": "embedding-3"},
            )
            response.raise_for_status()
            # 按返回的 index 排序，保证向量顺序和输入片段一一对应。
            batch = sorted(response.json()["data"], key=lambda v: v["index"])
            # 条目数对不上说明响应异常，直接报错让任务重试。
            if len(batch) != len(chunk):
                raise ValueError("向量条目数有误")
            collected.extend(row["embedding"] for row in batch)
    return collected


# 上传后先取得版本号。此时用户仍然只能读到发布指针指向的版本。
async def upload(db: Stores, tenant: str, body: str, fault: bool = False) -> int:
    # 先确保 documents 行存在，再插入一条 building 版本；fault 供故障演练使用。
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
            # 只有 real 模式显式配置时才用 embedding-3，否则用本地确定性向量。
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
        # 锁住 documents 行，让试用和发布互斥。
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
        # 只有 ready 且版本号不小于当前生效或试用版本才允许切换，旧任务不能回退。
        if item.get("status") != "ready" or version < max(
            doc["active"], doc["preview"]
        ):
            raise HTTPException(409, "版本尚未就绪或已过期")
        # 试用只改 preview 指针和名单，线上 active 不变。
        if preview:
            await rows(
                c,
                "UPDATE documents SET preview=:v,readers=:ids WHERE tenant=:t",
                ids=readers,
                t=tenant,
                v=version,
            )
        # 全量发布把 active 指向新版本，并清掉试用指针和名单。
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
    # 进度写 Redis 带一小时过期，再发布一条消息通知正在看进度的页面。
    await db.cache.set(channel, str(percent), ex=3600)
    await db.command("PUBLISH", channel, str(percent))


# 同一版本只有当前租约持有者能写入向量检查点及最终结果。
# 续租：只有当前持有者且任务仍在 building 才能成功，返回是否续上。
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


# 切片期间每 20 秒续租一次；续不上说明租约被接管或任务已结束，停止心跳。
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
    # 先读已保存的批次检查点，重跑时跳过已经算过的段。
    async with db.pg.connect() as c:
        saved = await rows(
            c,
            """SELECT start_pos,vectors FROM vector_batches
            WHERE version=:v""",
            v=version,
        )
    batches = {r["start_pos"]: r["vectors"] for r in saved}
    for i in range(0, len(chunks), 8):
        # 命中检查点直接复用向量，不再调用上游。
        if i in batches:
            output.extend(batches[i])
            continue
        # 每批开始前确认租约还在；丢了租约就返回空列表让上层放弃。
        if not await renew(db, version, owner):
            return []
        batch = await vectors(chunks[i : i + 8])
        # 进度按已算段数映射到 25 到 95 之间。
        percent = 25 + min(70, (i + len(batch)) * 70 // len(chunks))
        # 写进度前再校验一次持有者和租约，防止被接管的旧任务改状态。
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
            # 同时保存这一批的向量检查点，进程退出后重跑不用重算。
            await rows(
                c,
                """INSERT INTO vector_batches VALUES
                (:v,:pos,CAST(:data AS jsonb))""",
                v=version,
                pos=i,
                data=encode(batch),
            )
        output.extend(batch)
        # 每算完一批就推一次进度给页面。
        await push(db, version, percent)
    return output


# 切片与向量化主流程：先抢租约，再切片、算向量、写库并核销检查点。
async def ingest(
    db: Stores, version: int, slow: bool = True, delivery: int = 0
) -> None:
    owner = uuid4().hex
    # 领取 building 版本：写 owner 和 90 秒租约；已有他人租约或投递次数不符则放弃。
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
    # 后台心跳协程定期续租，任务结束时取消。
    pulse = asyncio.create_task(heartbeat(db, version, owner))
    try:
        # 先把初始进度推给页面。
        await push(db, version, doc["progress"])
        # slow=True 等 1 秒让页面看清进度变化，启动播种时传 False 加速。
        if slow:
            await asyncio.sleep(1)
        # 模拟故障：带 fault 的版本在这里抛错，触发重试和死信流程。
        if doc["fault"]:
            raise ValueError("模拟向量化失败")
        # 按非空行切片，每片不超过 800 字。
        chunks = split(doc["body"])
        semantic: list[list[float]] = []
        # 版本要求真实向量时先算完所有段；丢租约或结果数量不符就放弃。
        if doc["encoder"] == "embedding-3":
            semantic = await build_vectors(db, version, owner, chunks)
            if len(semantic) != len(chunks):
                return
        # 写切片前锁行确认自己仍是持有者且租约有效，旧执行不会覆盖结果。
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
            # 每片写入正文、租户标签、全文索引词、哈希向量和可选的真实向量。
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
            # 同一事务里把版本改成 ready、清空租约，并清掉死信记录和向量检查点。
            await rows(
                c,
                """UPDATE document_versions SET progress=100,status='ready',
                error='',owner=NULL,lease_until=NULL WHERE version=:v""",
                v=version,
            )
            await rows(c, "DELETE FROM dead_letter_tasks WHERE version=:v", v=version)
            await rows(c, "DELETE FROM vector_batches WHERE version=:v", v=version)
        # 推送 100 完成进度。
        await push(db, version, 100)
    finally:
        # 不管成功失败都停掉心跳；如果自己还持有 owner 就释放租约。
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


# 启动时补齐种子数据：manual 库各一份，handbook 库为企业 A 和企业 B 各写入新旧两版。
async def seed(db: Stores) -> None:
    # manual 库只在没有 active 版本时上传并发布。
    for tenant, manual in MANUALS.items():
        async with db.pg.connect() as c:
            doc = await one(c, "SELECT active FROM documents WHERE tenant=:t", t=tenant)
        if not doc.get("active"):
            version = await upload(db, tenant, manual)
            await ingest(db, version, False)
            await publish(db, tenant, version)

    # handbook 库没有 active 版本时，依次灌入旧版和完整版两版，供对比评测。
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


# mock 模式预置的三个培训主管应用，可作为试用读者或名单里的成员。
DEMO_TRAINERS = ("trainer", "trainer2", "trainer3")


# 列出可参与试用的主管：成员表里的培训主管，mock 模式再加三个预置主管应用。
async def reviewers(db: Stores, tenant: str, library: str) -> list[Row]:
    async with db.bill.connect() as c:
        # 成员表中的启用培训主管，且对该库有读权限。
        people = await rows(
            c,
            """SELECT id,title FROM members
           WHERE tenant=:t AND enabled AND role='trainer'
           AND FIND_IN_SET(:lib,libraries)""",
            t=tenant,
            lib=library,
        )
        # 本地 mock 模式还允许三个预置主管应用充当读者。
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
    # 先看凭据有没有读库权限，没有就 403，不暴露这个库是否存在。
    if not app["can_read"] or library not in app["libraries"].split(","):
        raise HTTPException(403, "当前凭据无权读取该知识库")
    async with db.pg.connect() as c:
        doc = await one(
            c,
            "SELECT * FROM documents WHERE tenant=:t",
            t=scope(app["tenant"], library),
        )
    # 有试用版时：培训角色且在名单内（readers 为空表示不限）读试用版。
    if doc and doc["preview"]:
        who = app.get("actor") or app["app"]
        allowed = app.get("role") == "trainer" or (
            not app.get("actor") and not profiles.live() and who in DEMO_TRAINERS
        )
        if allowed and (doc["readers"] is None or who in doc["readers"]):
            return int(doc["preview"])
    # 没有试用资格就回到正式版；从未发布过返回 404。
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

# 排名融合：全文排名和向量排名各自取倒数相加；全文没命中（ft=0）时不计全文路。


# 把相邻词拼成两字词并保留英文长词，用来判断问题和条款有没有共同短语。
def phrases(text: str) -> set[str]:
    tokens = terms(text)
    return {a + b for a, b in zip(tokens, tokens[1:], strict=False)} | {
        w for w in tokens if len(w) > 1 and w != "other"
    }


# 混合检索入口：先取候选排名，再按错误码、意图和短语证据筛选出最多 4 段。
async def inspect(db: Stores, tenant: str, version: int, query: str) -> Row:
    # 先看版本用的编码器：embedding-3 要现场算查询向量，本地版本用哈希向量。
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
    # 真实向量模式现场调用一次 embedding 得到查询向量。
    real = encode((await vectors([query]))[0]) if semantic else None
    # 演示词典只用于售后手册，不把业务短语套在自建知识库上。
    handbook = tenant.endswith("/handbook")
    # 口语说法先替换成手册里的标准词，再做切词和检索。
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
    # 切词并取出问题里的错误码（如 e17），去重保序。
    words = terms(query)
    codes = list(dict.fromkeys(w for w in words if re.fullmatch(r"e[0-9]+", w)))
    # 在指定版本和租户标签内做混合检索，词项用 | 连接避免超长。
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
    # 给来源起可读标签：售后手册显示成「企业 A · 售后手册 v几」，其他库用库名。
    source, _, library = tenant.partition("/")
    label = source.upper() + "-" + (library or "售后手册") + f" · v{version}"
    if library == "handbook" and source in ("a", "b"):
        label = f"企业 {source.upper()} · 售后手册 v{version}"
    chosen: list[Row] = []
    selected: set[str] = set()
    # 去掉客套词后提取问题短语，作为有没有直接依据的锚点。
    anchors = phrases(
        re.sub(
            r"请先|请问|可以|怎么|如何|告诉我|请提供|帮我|客户|需要|我想", " ", query
        )
    )
    # 业务意图词表：问题里出现哪个词，就要求有对应条款被选中。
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
    # 「退货的运费」只算运费，「延长保修」只算延保，避免误扣别的意图。
    if "运费" in needed and re.search("退货的?运费", query):
        needed.discard("退货")
    if "延保" in needed and "延长保修" in query:
        needed.discard("保修")
    # 需要覆盖的目标 = 错误码 + 意图，缺的任何一项最后都进 missing。
    targets = set(codes) | needed
    for candidate in matches:
        text = candidate["content"]
        # 候选文本里出现的错误码算覆盖。
        covered = set(codes) & set(terms(text))
        # 一次提问可由多个段落共同覆盖。只接受明确对应的条款。
        title = text.split("】", 1)[0] if handbook and text.startswith("【") else text
        # 条款标题里出现意图词算覆盖；物流意图也认「配送查询」这种标题。
        for topic in needed:
            if topic in title or (topic == "物流" and "配送查询" in title):
                covered.add(topic)
        # 有共同短语，或真实向量相似度达到 0.65 才算初步相关。
        common = anchors & phrases(text)
        relevant = bool(common) or (semantic and candidate["similarity"] >= 0.65)
        reason = "无直接依据"
        # 带了错误码或意图时，只有能新增未覆盖目标的候选才算相关。
        if targets:
            relevant = bool(covered - selected)
            reason = (
                "命中 " + "、".join(sorted(covered - selected))
                if relevant
                else "没有新增条款"
            )
        # 没有明确目标时，短语重叠或语义相似就采纳。
        elif relevant:
            reason = "短语重叠" if common else "语义相似"
        candidate.update(source=label, reason=reason, accepted=False)
        # 最多采纳 4 段；同时把本条覆盖的目标记入 selected，防止重复计数。
        if relevant and len(chosen) < 4:
            candidate["accepted"] = True
            chosen.append(candidate)
            selected.update(covered)
    # 返回命中片段、缺失目标（转人工提示用）和候选明细（debug 用）。
    return dict(
        version=version,
        encoder=doc["encoder"],
        data=chosen,
        missing=sorted(targets - selected),
        candidates=matches[:12],
    )


# 只要命中片段时用这个轻量入口，Agent 和评测都走它。
async def retrieve(db: Stores, tenant: str, version: int, query: str) -> list[Row]:
    result = await inspect(db, tenant, version, query)
    return result["data"]


# 按固定 20 题评估一个本地手册版本：通过数、精确率、召回率和拒答正确数。
async def evaluate(db: Stores, company: str, version: int) -> Row:
    tenant = scope(company, "handbook")
    # 只能评测已就绪且编码器为 local 的版本。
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
    # 逐题检索并按关键词判分。
    grades: list[Row] = []
    for query, expected in corpus.questions(company):
        grades.append(
            corpus.grade(query, expected, await retrieve(db, tenant, version, query))
        )
    # 精确率是命中片段数除以返回片段数，召回率是覆盖词数除以预期词总数。
    returned = sum(len(g["actual"]) for g in grades)
    expected_count = sum(len(g["expected"]) for g in grades)
    # 预期为空的题应该拒答，单独统计答对数量。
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
