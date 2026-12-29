"""配置只含供应商标识和计价参数。地址与凭据由部署者在进程外提供。"""

import json
import os
from typing import Literal
from urllib.parse import urlsplit

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from hub.db import Row, Stores, one


def live() -> bool:
    return os.getenv("LLM_MODE", "mock") == "real"


# 允许部署者增加另一个兼容服务。网页不能把已有密钥转发到任意地址。
def hosts() -> dict[str, str]:
    urls: dict[str, str] = json.loads(os.getenv("HUB_ENDPOINTS", "{}"))
    urls.update(
        deepseek="https://api.deepseek.com", glm="https://open.bigmodel.cn/api/paas/v4"
    )
    return urls


def endpoint(provider: str) -> tuple[str, dict[str, str]]:
    base = hosts().get(provider, "").rstrip("/")
    parsed = urlsplit(base)
    token = os.getenv("HUB_LLM_" + provider.upper(), "").strip()
    if not token or parsed.scheme != "https" or not parsed.hostname or parsed.username:
        raise HTTPException(503, "供应商地址或密钥未配置")
    return base, {"Authorization": "Bearer " + token}


# 输入输出独立定价，采购成本单位是微元。两者不混用。
class Target(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: str = Field(pattern=r"^[a-z][a-z0-9_]{0,23}$")
    model: str = Field(pattern=r"^[a-zA-Z0-9_./:-]{1,80}$")
    input_rate: int = Field(default=1, ge=0, le=100)
    output_rate: int = Field(default=1, ge=0, le=100)
    input_cost: int = Field(default=0, ge=0, le=1000000)
    output_cost: int = Field(default=0, ge=0, le=1000000)


class Route(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern="^[a-z0-9_-]{1,32}$")
    enabled: bool = True
    strategy: Literal["order", "cost", "latency"] = "order"
    targets: list[Target] = Field(min_length=1, max_length=4)
    timeout: int = Field(default=25, ge=1, le=100)
    slots: int = Field(default=3, ge=1, le=50)
    threshold: int = Field(default=3, ge=1, le=50)
    cooldown: int = Field(default=8, ge=1, le=300)
    retries: int = Field(default=1, ge=0, le=3)


# 每次业务开始只读一次版本。配置变动时在途请求仍按原快照执行。
async def snapshot(db: Stores, name: str, slots: int = 3) -> Row:
    async with db.bill.connect() as c:
        row = await one(
            c,
            """SELECT version,config FROM route_versions
            WHERE name=:n ORDER BY version DESC LIMIT 1""",
            n=("live:" if live() else "mock:") + name,
        )
    if row:
        return dict(json.loads(row["config"]), version=row["version"])
    if name != "smart-chat":
        raise HTTPException(404, "逻辑模型未配置")
    targets = (
        [Target(provider="deepseek", model="deepseek-v4-flash")]
        if live()
        else [
            Target(provider="mock", model="primary"),
            Target(provider="mock", model="backup", input_rate=2, output_rate=2),
        ]
    )
    return dict(Route(name=name, targets=targets, slots=slots).model_dump(), version=0)


def check_route(route: Route) -> None:
    for t in route.targets:
        if live():
            if t.provider == "mock":
                raise HTTPException(422, "真实模式不接受模拟上游")
            endpoint(t.provider)
        elif t.provider != "mock" or t.model not in ("primary", "backup"):
            raise HTTPException(422, "本地模式只允许 primary 和 backup")
    if len({(t.provider, t.model) for t in route.targets}) != len(route.targets):
        raise HTTPException(422, "请勿重复配置同一个上游")
