"""多个网关在 Redis 里共享路由名额和熔断状态。"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from time import monotonic

import anyio
from redis.exceptions import RedisError

from hub.db import Row, Stores, digest

# 在途最长 100 秒，租期更长。进程退出时未主动归还的名额自动过期。
# 到达顺序只写一次，短租约随着排队轮询续期，网关退出后不会长期堵住队首。
CLAIM = """
local t=redis.call('TIME')
local now=tonumber(t[1])
local arrival=now*1000000+tonumber(t[2])
local running,waiting,alive=KEYS[1],KEYS[2],KEYS[3]
local id=ARGV[1]
redis.call('ZREMRANGEBYSCORE',running,0,now)
for _,gone in ipairs(redis.call('ZRANGEBYSCORE',alive,0,now)) do
    redis.call('ZREM',waiting,gone)
    redis.call('ZREM',alive,gone)
end
redis.call('ZADD',waiting,'NX',arrival,id)
redis.call('ZADD',alive,now+4,id)
redis.call('EXPIRE',waiting,6)
redis.call('EXPIRE',alive,6)
local available=tonumber(ARGV[2])-redis.call('ZCARD',running)
if redis.call('ZRANK',waiting,id)>=available then return 0 end
redis.call('ZREM',waiting,id)
redis.call('ZREM',alive,id)
redis.call('ZADD',running,now+130,id)
redis.call('EXPIRE',running,135)
return 1
"""
RELEASE = """
for _,k in ipairs(KEYS) do redis.call('ZREM',k,ARGV[1]) end
return 1
"""
# 返回代次。冷却时跳过，冷却结束只允许一个持有者探测。
PROBE = """
local k=KEYS[1]
local now=tonumber(redis.call('TIME')[1])
local deadline=tonumber(redis.call('HGET',k,'until') or 0)
if deadline>now then return -1 end
if deadline>0 then
  if not redis.call('SET',k..':probe',ARGV[1],'EX',125,'NX') then return -1 end
end
return tonumber(redis.call('HGET',k,'epoch') or 0)
"""
REPORT = """
local k=KEYS[1]
local owner=redis.call('GET',k..':probe')
if tonumber(redis.call('HGET',k,'epoch') or 0)~=tonumber(ARGV[1]) then return 0 end
if owner and owner~=ARGV[2] then return 0 end
if owner then redis.call('DEL',k..':probe') end
if ARGV[3]=='ok' then
  redis.call('HSET',k,'until',0,'errors',0,'ms',ARGV[6])
elseif ARGV[3]=='fail' then
  local fails=redis.call('HINCRBY',k,'errors',1)
  if owner or fails>=tonumber(ARGV[4]) then
    redis.call('HINCRBY',k,'epoch',1)
    redis.call('HSET',k,'until',tonumber(redis.call('TIME')[1])+tonumber(ARGV[5]))
  end
end
redis.call('EXPIRE',k,3600)
return 1
"""


def key(route: Row, target: Row) -> str:
    return "health:" + digest(
        str(route["version"])
        + ":"
        + route["name"]
        + ":"
        + target["provider"]
        + ":"
        + target["model"]
    )


async def health(db: Stores, route: Row, target: Row) -> Row:
    k = key(route, target)
    result = await db.command("HMGET", k, "until", "errors", "ms")
    now = int((await db.command("TIME"))[0])
    until = int(result[0] or 0)
    return dict(
        state="Open" if until > now else "Half-Open" if until else "Closed",
        remaining=max(0, until - now),
        errors=int(result[1] or 0),
        ms=int(result[2] or 0),
    )


@asynccontextmanager
async def slot(db: Stores, route: Row, item: Row) -> AsyncGenerator[None]:
    pool = "slots:" + route["name"]
    rid = item["rid"]
    started = monotonic()
    keys = (pool, pool + ":waiting", pool + ":alive")
    try:
        while not await db.command("EVAL", CLAIM, 3, *keys, rid, route["slots"]):
            await asyncio.sleep(0.04)
        item["stages"]["等待名额"] = round((monotonic() - started) * 1000, 1)
        yield
    finally:
        item["stages"].setdefault("等待名额", round((monotonic() - started) * 1000, 1))
        with anyio.CancelScope(shield=True), suppress(RedisError):
            await db.command("EVAL", RELEASE, 3, *keys, rid)
