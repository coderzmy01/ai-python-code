"""管理接口。先由上层依赖验证管理员身份，再用服务端的租户范围查库。"""

import asyncio
import os
import secrets
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field

from hub import billing, files, leases, profiles, reporting
from hub.db import Row, Stores, digest, encode, one, rows

Tenant = Annotated[str, Field(pattern=r"^[a-z0-9_-]{1,32}$")]
Library = Tenant
ScopeList = Annotated[str, Field(pattern=r"^[a-z0-9_-]{1,32}(,[a-z0-9_-]{1,32}){0,9}$")]


class Limits(BaseModel):
    month_limit: int | None = Field(default=None, ge=0, le=1000000000)
    service_floor: int = Field(default=0, ge=0, le=100000000)


class Policy(BaseModel):
    priority: bool = False
    enabled: bool = True
    budget: int | None = Field(default=None, ge=0, le=1_000_000_000)
    rpm: int = Field(default=60, ge=1, le=5000)
    tpm: int = Field(default=40000, ge=1, le=10000000)
    can_read: bool = False
    require_member: bool = False
    libraries: ScopeList = "manual"
    routes: ScopeList = "smart-chat"


class Member(BaseModel):
    title: str = Field(min_length=1, max_length=50)
    role: Literal["admin", "trainer", "staff"]
    libraries: ScopeList = "manual"


class Confirmation(BaseModel):
    note: str = Field(min_length=4, max_length=250)
    amount: int = Field(ge=0)


# 创建时返回明文一次，后续查询只显示状态。轮换后旧凭据立即失效。
def install(admin: APIRouter, db: Stores) -> None:
    reporting.install(admin, db)

    @admin.post("/limits/{tenant}")
    async def limits(tenant: Tenant, body: Limits) -> Row:
        async with db.bill.begin() as c:
            await rows(
                c,
                """UPDATE quota_accounts SET month_limit=:month_limit,
              service_floor=:service_floor WHERE tenant=:t""",
                t=tenant,
                **body.model_dump(),
            )
        return {"tenant": tenant}

    @admin.post("/tenants/{tenant}")
    async def tenant_create(
        tenant: Tenant, title: str, credits: int = Query(ge=1, le=10**8)
    ) -> Row:
        if not 1 <= len(title.strip()) <= 40:
            raise HTTPException(422, "企业名称长度应在 1 至 40 之间")
        async with db.bill.begin() as c:
            if await one(
                c, "SELECT tenant FROM quota_accounts WHERE tenant=:t", t=tenant
            ):
                raise HTTPException(409, "此企业已存在")
            await rows(
                c,
                """INSERT INTO quota_accounts(tenant,title,balance)
                VALUES(:t,:n,:b)""",
                t=tenant,
                n=title,
                b=credits,
            )
        return dict(tenant=tenant)

    @admin.post("/apps/{tenant}")
    async def create(
        tenant: Tenant, title: str = Query(min_length=1, max_length=32)
    ) -> Row:
        app = "app-" + secrets.token_hex(6)
        key = "hub-" + secrets.token_urlsafe(32)
        async with db.bill.begin() as c:
            if not await one(
                c, "SELECT tenant FROM quota_accounts WHERE tenant=:t", t=tenant
            ):
                raise HTTPException(404, "找不到企业")
            await rows(
                c,
                """INSERT INTO api_keys(app,title,tenant,digest,can_read,live)
                VALUES(:a,:n,:t,:d,FALSE,:live)""",
                a=app,
                n=title,
                t=tenant,
                d=digest(key),
                live=profiles.live(),
            )
        return dict(app=app, key=key)

    @admin.post("/apps/{tenant}/{app}/policy")
    async def policy(tenant: Tenant, app: str, body: Policy) -> Row:
        async with db.bill.begin() as c:
            if not await one(
                c,
                """SELECT app FROM api_keys WHERE tenant=:t
                AND app=:a AND live=:l""",
                a=app,
                t=tenant,
                l=profiles.live(),
            ):
                raise HTTPException(404, "未找到应用")
            await rows(
                c,
                """UPDATE api_keys SET priority=:priority,budget=:budget,rpm=:rpm,
                tpm=:tpm,enabled=:enabled,can_read=:can_read,routes=:routes,
                libraries=:libraries,require_member=:require_member
                WHERE app=:a AND tenant=:t""",
                **body.model_dump(),
                a=app,
                t=tenant,
            )
        return dict(app=app)

    @admin.post("/apps/{tenant}/{app}/rotate")
    async def rotate(
        tenant: Tenant, app: str, days: int = Query(90, ge=1, le=365)
    ) -> Row:
        key = "hub-" + secrets.token_urlsafe(32)
        async with db.bill.begin() as c:
            if not await one(
                c,
                """SELECT app FROM api_keys WHERE app=:a
                AND tenant=:t AND live=:l""",
                a=app,
                t=tenant,
                l=profiles.live(),
            ):
                raise HTTPException(404, "未找到应用")
            await rows(
                c,
                """UPDATE api_keys SET digest=:d,
                expires=TIMESTAMPADD(DAY,:n,UTC_TIMESTAMP()) WHERE app=:a""",
                a=app,
                d=digest(key),
                n=days,
            )
        return dict(app=app, key=key)

    @admin.post("/members/{tenant}")
    async def create_member(tenant: Tenant, body: Member) -> Row:
        key = "member-" + secrets.token_urlsafe(32)
        uid = secrets.token_hex(8)
        async with db.bill.begin() as c:
            if not await one(
                c, "SELECT tenant FROM quota_accounts WHERE tenant=:t", t=tenant
            ):
                raise HTTPException(404, "找不到企业")
            await rows(
                c,
                """INSERT INTO members
                (id,tenant,title,role,digest,libraries)
                VALUES(:i,:t,:title,:role,:d,:libraries)""",
                i=uid,
                t=tenant,
                d=digest(key),
                **body.model_dump(),
            )
        return dict(id=uid, key=key)

    @admin.post("/members/{tenant}/{uid}/disable")
    async def disable(tenant: Tenant, uid: str) -> Row:
        async with db.bill.begin() as c:
            await rows(
                c,
                "UPDATE members SET enabled=FALSE WHERE tenant=:t AND id=:i",
                i=uid,
                t=tenant,
            )
        return dict(id=uid)

    @admin.post("/routes")
    async def save(route: profiles.Route) -> Row:
        profiles.check_route(route)
        name = ("live:" if profiles.live() else "mock:") + route.name
        async with db.bill.begin() as c:
            await rows(
                c,
                """INSERT INTO route_versions(name,config)
                VALUES(:n,:j)""",
                n=name,
                j=encode(route.model_dump()),
            )
            return await one(c, "SELECT LAST_INSERT_ID() AS version")

    @admin.get("/routes")
    async def routes() -> Row:
        prefix = "live:" if profiles.live() else "mock:"
        async with db.bill.connect() as c:
            names = await rows(
                c,
                "SELECT DISTINCT name FROM route_versions WHERE name LIKE :p",
                p=prefix + "%",
            )
        result: list[Row] = []
        for name in sorted({"smart-chat", *(r["name"][len(prefix) :] for r in names)}):
            route = await profiles.snapshot(db, name)
            route["health"] = [
                await leases.health(db, route, t) for t in route["targets"]
            ]
            pool = "slots:" + name
            now = int((await db.command("TIME"))[0])
            route["running"] = await db.command("ZCOUNT", pool, now + 1, "+inf")
            route["waiting"] = await db.command(
                "ZCOUNT", pool + ":alive", now + 1, "+inf"
            )
            result.append(route)
        return dict(
            routes=result,
            providers=[
                dict(name=p, configured=bool(os.getenv("HUB_LLM_" + p.upper())))
                for p in profiles.hosts()
            ],
        )

    @admin.post("/providers/{name}/check")
    async def probe(name: Tenant) -> Row:
        if not profiles.live():
            raise HTTPException(409, "本机演练不请求外部服务")
        url, headers = profiles.endpoint(name)
        try:
            async with httpx.AsyncClient(timeout=6, trust_env=False) as client:
                response = await client.get(url + "/models", headers=headers)
                return dict(status=response.status_code, ok=response.is_success)
        except httpx.HTTPError as exc:
            raise HTTPException(502, "连接供应商失败") from exc

    @admin.post("/adjust/{rid}")
    async def confirm(rid: str, body: Confirmation) -> Row:
        async with db.bill.connect() as c:
            row = await one(c, "SELECT * FROM billing_ledgers WHERE rid=:r", r=rid)
        if row.get("state") != "pending_reconcile" or not body.note.strip():
            raise HTTPException(409, "必须是待核对账单，且需注明凭证")
        data = billing.unpack(row)
        data.update(confirmed=body.amount, usage_source="manual")
        await billing.settle(db, data, reconcile=True, manual=body.note)
        if data["state"] == "pending_reconcile":
            raise HTTPException(409, "该笔记录已被其他人处理")
        return dict(state=data["state"], cost=data["cost"])

    @admin.post("/preview")
    async def parse(file: Annotated[UploadFile, File()]) -> Row:
        data = await file.read(4_000_001)
        if len(data) > 4_000_000:
            raise HTTPException(413, "文件上限 4 MB")
        body = await asyncio.to_thread(files.parse, file.filename or "", data)
        chunks = files.split(body)
        return dict(text=body, chunks=chunks[:10], total=len(chunks))
