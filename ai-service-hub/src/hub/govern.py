"""用一个 Lua 脚本同时检查企业与应用。独立请求各用自己的 rid。"""

import asyncio
import json

from fastapi import HTTPException

from hub.db import Row, Stores, digest, encode

# 每份窗口用有序集合管时间、哈希管每笔 Token。例子保留最近一分钟。
# 先检查两层，再一起写入，避免应用被拒后仍占用企业额度。
WINDOW = """
local t=redis.call('TIME')
local now=t[1]*1000+math.floor(t[2]/1000)
for i=1,2 do
    local z=KEYS[i]
    local h=z..':tokens'
    for _,id in ipairs(redis.call('ZRANGEBYSCORE',z,0,now-60000)) do
        redis.call('HDEL',h,id)
        redis.call('ZREM',z,id)
    end
    local sum=0
    for _,n in ipairs(redis.call('HVALS',h)) do sum=sum+tonumber(n) end
    if redis.call('ZCARD',z)>=tonumber(ARGV[i*2+1]) or
       sum+tonumber(ARGV[2])>tonumber(ARGV[i*2+2]) then return i end
end
for _,z in ipairs(KEYS) do
    redis.call('ZADD',z,now,ARGV[1])
    redis.call('HSET',z..':tokens',ARGV[1],ARGV[2])
    redis.call('EXPIRE',z,61)
    redis.call('EXPIRE',z..':tokens',61)
end
return 0
"""
# 拿到真实用量后修正占位值，仅当该笔记录还在窗口里才更新。
ADJUST = """
for _,z in ipairs(KEYS) do
    if redis.call('HEXISTS',z..':tokens',ARGV[1])==1 then
        redis.call('HSET',z..':tokens',ARGV[1],ARGV[2])
    end
end
"""
# 比较后再删除，只释放自己持有的锁，避免误删别人的。
UNLOCK = """
if redis.call('GET',KEYS[1])==ARGV[1] then return redis.call('DEL',KEYS[1]) end
return 0
"""


# 一次 Lua 调用同时检查企业和应用两层窗口，任一超限就都拒绝，不写入任何一层。
async def limit(db: Stores, app: Row, rid: str, estimate: int) -> None:
    # 先传 2 个窗口键，再按「rid、预估 Token、每个维度 RPM/TPM」的顺序传参。
    blocked = await db.command(
        "EVAL",
        WINDOW,
        2,
        "team:" + app["tenant"],
        "app:" + app["app"],
        rid,
        estimate,
        app["team_rpm"],
        app["team_tpm"],
        app["rpm"],
        app["tpm"],
    )
    if blocked:
        raise HTTPException(429, "企业限流" if blocked == 1 else "应用限流")


# 用实际 Token 数替换预估占位，避免长期占着比真实用量更多的额度。
async def adjust(db: Stores, app: Row, rid: str, tokens: int) -> None:
    await db.command(
        "EVAL", ADJUST, 2, "team:" + app["tenant"], "app:" + app["app"], rid, tokens
    )


# 只有单轮、明确允许的公共问法能跨措辞复用。其他问题最多精确匹配。
# 同义组由业务维护。没有用演示向量去猜测否定、型号或权限含义。
FAQ = {"售后服务时间", "客服几点上班", "客服工作时间"}


# 缓存键带上企业、应用、读权限、手册版本和请求内容，任一项不同都不共用。
def cache_key(app: Row, version: int, payload: Row) -> str:
    value = payload["messages"][-1]["content"]
    # 单轮、不查知识库且问的是服务时间，归到同一个公共键，允许跨措辞复用。
    if len(payload["messages"]) == 1 and not payload["knowledge"] and value in FAQ:
        payload = {**payload, "messages": ["public:hours"]}
    scope = [app["tenant"], app["app"], app["can_read"], version, payload]
    return "reply:" + digest(encode(scope))


# 并发相同问题只让首个请求回源。退出等待或过期后仍由 MySQL 保护扣款。
async def acquire(db: Stores, key: str, rid: str) -> Row:
    for _ in range(120):
        # 先看有没有现成结果，命中直接复用。
        if hit := await db.cache.get(key):
            return json.loads(hit)
        if await db.cache.set(key + ":lock", rid, nx=True, ex=150):
            # 上一个持有者可能刚写完结果并释放了锁。
            if hit := await db.cache.get(key):
                return json.loads(hit)
            return {}
        # 没抢到锁说明别人正在生成，等 50ms 再查，最多等 6 秒左右。
        await asyncio.sleep(0.05)
    raise HTTPException(503, "同一问题仍在生成，请稍后再试")


# 只删除自己加的锁；key 为空说明这次是缓存命中，本来就没占锁。
async def release(db: Stores, key: str, rid: str) -> None:
    if key:
        await db.command("EVAL", UNLOCK, 1, key + ":lock", rid)
