"""账本是统计依据。先按身份、时间与应用过滤，再聚合、分页。"""

from decimal import Decimal

from fastapi import APIRouter, HTTPException, Query, Request

from hub import billing, profiles
from hub.db import Row, Stores, one, rows

# 时间按 UTC 统一分组，未知用量单独显示。account 分开汇总余额。
# 从流水 detail 里取模型、排队、耗时、结束原因、缓存、用量和采购成本，
# 并按运行模式、企业、应用和统计天数过滤。
BASE = """
 SELECT l.app,l.tenant,l.rid,l.state,l.created,l.cost,l.reserved,
   l.detail->>'$.model' AS model,
   CAST(l.detail->>'$.stages."等待名额"' AS DECIMAL(10,1)) AS queued,
   CAST(l.detail->>'$.elapsed_ms' AS UNSIGNED) AS elapsed,
   l.detail->>'$.end_reason' AS reason,
   l.detail->>'$.cache_hit' AS cached,
   CAST(NULLIF(l.detail->>'$.tokens','null') AS UNSIGNED) AS tokens,
   CAST(NULLIF(l.detail->>'$.ttft_ms','null') AS UNSIGNED) AS ttft,
   CAST(l.detail->>'$.supplier_micro' AS UNSIGNED) AS procurement
 FROM billing_ledgers l JOIN api_keys k USING(app)
 WHERE k.live=:live AND (:t='' OR l.tenant=:t) AND (:a='' OR l.app=:a)
   AND l.created>=TIMESTAMPADD(DAY,1-:days,UTC_DATE())
"""

# 一次查询算总览需要的全部聚合：数量、积分、成本、Token、完成数、缓存命中、
# 待核对数、处理中数量和平均首段耗时。
STATS = """
 count(*) AS total,COALESCE(sum(cost),0) AS cost,
 COALESCE(sum(procurement),0) AS procurement,COALESCE(sum(tokens),0) AS tokens,
 COALESCE(sum(reason='completed'),0) AS complete,
 COALESCE(sum(cached='true'),0) AS hits,
 COALESCE(sum(state='pending_reconcile'),0) AS pending,
 COALESCE(sum(state='processing'),0) AS processing,ROUND(avg(ttft)) AS first_ms
"""


# 把 MySQL 聚合返回的 Decimal 转成 int 或 float，控制台 JSON 里才是数值。
def numbers(row: Row) -> Row:
    # MySQL 的 SUM / AVG 可返回 Decimal。控制台 JSON 中的计数仍应是数值。
    return {
        k: (int(v) if v == int(v) else float(v)) if isinstance(v, Decimal) else v
        for k, v in row.items()
    }


def install(admin: APIRouter, db: Stores) -> None:
    # 总览接口：一次返回企业、应用、成员、统计、趋势、模型汇总、P95 和明细分页。
    # days 是统计最近几天（1 到 366），state 按账务状态过滤，page 从 1 开始。
    @admin.get("/overview")
    async def overview(
        request: Request,
        app: str = "",
        days: int = Query(30, ge=1, le=366),
        page: int = Query(1, ge=1, le=100000),
        before: int = Query(0, ge=0, le=2**63 - 1),
        state: str = "",
    ) -> Row:
        # 企业管理员只能看本企业（team 非空）；全局管理员 team 为空，可看全部。
        team = request.state.team
        mode = profiles.live()
        args = dict(t=team, a=app, days=days, live=mode)
        async with db.bill.connect() as c:
            # 企业账户列表，按 team 过滤。
            companies = await rows(
                c,
                """SELECT * FROM quota_accounts
                WHERE :t='' OR tenant=:t ORDER BY tenant""",
                t=team,
            )
            # 应用列表带上所属企业标题、余额和冻结额，供企业与应用页使用。
            apps = await rows(
                c,
                """SELECT k.app,k.title,k.tenant,k.can_read,
                k.rpm,k.tpm,k.enabled,k.budget,k.expires,k.routes,k.libraries,
                k.priority,k.require_member,q.title AS company,q.balance,q.held
                FROM api_keys k JOIN quota_accounts q USING(tenant)
                WHERE k.live=:l AND (:t='' OR tenant=:t)
                ORDER BY tenant,app""",
                l=mode,
                t=team,
            )
            # 成员列表，同样按 team 过滤。
            members = await rows(
                c,
                """SELECT id,tenant,title,role,libraries,enabled
                FROM members WHERE :t='' OR tenant=:t ORDER BY tenant,title""",
                t=team,
            )
            # 指定了不存在的应用直接 404。
            if app and app not in {a["app"] for a in apps}:
                raise HTTPException(404, "未找到应用")
            # 当前筛选条件下的总体统计。
            stats = await one(c, f"SELECT {STATS} FROM ({BASE}) q", **args)
            # 按应用汇总；清空 app 过滤，用于应用排名。
            totals = await rows(
                c,
                f"""SELECT app,{STATS} FROM ({BASE}) q
                GROUP BY app ORDER BY cost DESC""",
                **{**args, "a": ""},
            )
            # 一天以内按小时分组，其他按天分组，得到趋势。
            unit = "%H:00" if days == 1 else "%Y-%m-%d"
            trend = await rows(
                c,
                f"""SELECT DATE_FORMAT(created,:unit) AS period,
                {STATS} FROM ({BASE}) q GROUP BY period ORDER BY period""",
                unit=unit,
                **args,
            )
            # 按逻辑模型汇总。
            models = await rows(
                c,
                f"""SELECT model,{STATS} FROM ({BASE}) q
                GROUP BY model ORDER BY cost DESC""",
                **args,
            )
            # 用 CUME_DIST 取首段耗时的第 95 百分位。
            p95 = await one(
                c,
                f"""SELECT MIN(ttft) AS p95 FROM (
                SELECT ttft,CUME_DIST() OVER(ORDER BY ttft) AS pct FROM ({BASE}) q
                WHERE ttft IS NOT NULL) w WHERE pct>=0.95""",
                **args,
            )
            # 明细分页：带 before 游标时按 seq 向前取；不带游标才用页码跳过前几页。
            records = await rows(
                c,
                """SELECT l.* FROM billing_ledgers l
                JOIN api_keys k USING(app) WHERE k.live=:live
                AND (:t='' OR l.tenant=:t) AND (:a='' OR l.app=:a)
                AND (:s='' OR l.state=:s)
                AND l.created>=TIMESTAMPADD(DAY,1-:days,UTC_DATE())
                AND (:before=0 OR l.seq<:before)
                ORDER BY l.seq DESC LIMIT 21 OFFSET :skip""",
                **args,
                s=state,
                before=before,
                skip=0 if before else (page - 1) * 20,
            )
        items: list[Row] = []
        # 列表不返回问题、回答和引用正文，只保留统计字段。
        for r in records[:20]:
            item = billing.unpack(r)
            for field in ("question", "answer", "sources"):
                item.pop(field, None)
            items.append(item)
        return dict(
            apps=apps,
            teams=companies,
            members=members,
            stats=numbers(stats | p95),
            totals=[numbers(r) for r in totals],
            trend=[numbers(r) for r in trend],
            models=[numbers(r) for r in models],
            records=items,
            # 多查的那一条用来判断还有没有下一页；下一页游标取本页第 20 条的 seq。
            more=len(records) > 20,
            next_cursor=str(records[19]["seq"]) if len(records) > 20 else "",
            team=team,
        )

    # 单条业务详情：业务编号或入站请求编号都能查，附入站、审计和调整记录。
    @admin.get("/record/{rid}")
    async def record(request: Request, rid: str) -> Row:
        async with db.bill.connect() as c:
            # 先按业务编号查流水；也接受入站请求编号，换成对应的业务编号。
            row = await one(
                c,
                """SELECT l.* FROM billing_ledgers l JOIN api_keys k USING(app)
                WHERE (l.rid=:r OR l.rid IN (SELECT rid FROM inbound
                WHERE request_id=:r)) AND k.live=:live AND (:t='' OR l.tenant=:t)""",
                r=rid,
                live=profiles.live(),
                t=request.state.team,
            )
            # 没有业务记录就回退查未被受理的入站请求，只返回入站信息。
            if not row:
                event = await one(
                    c,
                    """SELECT i.* FROM inbound i
                    LEFT JOIN api_keys k ON k.app=i.app
                    WHERE i.request_id=:r AND i.rid='' AND
                    (:t='' OR k.tenant=:t)""",
                    r=rid,
                    t=request.state.team,
                )
                if event:
                    return dict(inbound=event)
                raise HTTPException(404, "未找到业务记录")
            item = billing.unpack(row)
            rid = row["rid"]
            # 附上同一业务编号下的入站请求、审计投递和人工调整记录。
            item["requests"] = await rows(
                c,
                """SELECT request_id,outcome,status,reason,created
                FROM inbound WHERE rid=:r ORDER BY created LIMIT 100""",
                r=rid,
            )
            item["audit"] = await rows(
                c,
                """SELECT eid,occurred,delivered,delivered_at FROM outbox_events
                WHERE rid=:r ORDER BY occurred""",
                r=rid,
            )
            item["adjustment"] = await one(
                c, "SELECT * FROM adjustments WHERE rid=:r", r=rid
            )
            return item

    # 诊断页：某应用的被拒请求、结束原因分布、最慢首段、排队统计和入站计数。
    @admin.get("/diagnostics")
    async def diagnostics(
        request: Request, app: str, days: int = Query(7, ge=1, le=366)
    ) -> Row:
        team = request.state.team
        args = dict(t=team, a=app, days=days, live=profiles.live())
        async with db.bill.connect() as c:
            # app 必填，且要属于当前可见企业。
            if not app or not await one(
                c,
                """SELECT app FROM api_keys
                WHERE app=:a AND live=:live AND (:t='' OR tenant=:t)""",
                **args,
            ):
                raise HTTPException(404, "未找到应用")
            # 最近被拒的入站请求，例如参数校验失败、限流或额度不足。
            rejected = await rows(
                c,
                """SELECT request_id,status,reason,created
                FROM inbound WHERE app=:a AND outcome='rejected'
                AND created>=TIMESTAMPADD(DAY,1-:days,UTC_DATE())
                ORDER BY created DESC LIMIT 10""",
                **args,
            )
            # 全局管理员还能看到未识别应用就被拒的请求；企业管理员看不到。
            unassigned = (
                []
                if team
                else await rows(
                    c,
                    """SELECT request_id,status,
                reason,created FROM inbound WHERE app='' AND outcome='rejected'
                AND created>=TIMESTAMPADD(DAY,1-:days,UTC_DATE())
                ORDER BY created DESC LIMIT 5""",
                    **args,
                )
            )
            # 按结束原因聚合，不含仍在处理中的流水。
            groups = await rows(
                c,
                f"""SELECT reason,count(*) AS n FROM ({BASE}) q
                WHERE state!='processing' GROUP BY reason ORDER BY n DESC""",
                **args,
            )
            # 首段最慢的非缓存请求，附排队和总耗时。
            slow = await rows(
                c,
                f"""SELECT rid,model,ttft,queued,reason,elapsed
                FROM ({BASE}) q WHERE cached='false' AND state!='processing'
                ORDER BY ttft DESC,elapsed DESC LIMIT 8""",
                **args,
            )
            # 排队时长统计：平均值、最大值和等待超过 250ms 的数量。
            queue = await one(
                c,
                f"""SELECT COUNT(*) AS timed,
                ROUND(AVG(queued)) AS avg_queue, MAX(queued) AS max_queue,
                SUM(queued>=250) AS waiting FROM ({BASE}) q WHERE queued IS NOT NULL
                AND state!='processing'""",
                **args,
            )
            # 入站计数：总请求数、被拒数和回放数。
            counts = await one(
                c,
                """SELECT COUNT(*) AS arrivals,
                COALESCE(SUM(outcome='rejected'),0) AS rejected,
                COALESCE(SUM(outcome='replay'),0) AS replay FROM inbound
                WHERE app=:a AND created>=TIMESTAMPADD(DAY,1-:days,UTC_DATE())""",
                **args,
            )
        return dict(
            groups=groups,
            slow=[numbers(r) for r in slow],
            counts=numbers(counts),
            queue=numbers(queue),
            rejected=rejected,
            unassigned=unassigned,
        )
