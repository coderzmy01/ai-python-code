"""显式使用真实供应商做一次最小连通性探测。只输出状态和用量。"""

import argparse
import asyncio
import json
from time import perf_counter

import httpx
from fastapi import HTTPException

from hub import profiles
from hub.db import Row


# 真实模式下的最小探测：不指定模型只列清单，指定模型才发一次小请求。
async def inspect(c: httpx.AsyncClient, provider: str, model: str = "") -> Row:
    # 没显式开 real 模式就不探测，免得 mock 环境误发外部请求。
    if not profiles.live():
        raise ValueError("只在显式设置 LLM_MODE=real 后进行探测")
    url, headers = profiles.endpoint(provider)
    # 不指定模型时只查 /models 列表，不产生推理费用。
    if not model:
        answer = await c.get(url + "/models", headers=headers)
        answer.raise_for_status()
        return dict(mode="real", provider=provider, models=len(answer.json()["data"]))
    start = perf_counter()
    body = dict(
        model=model,
        messages=[dict(role="user", content="请仅回答 OK")],
        stream=True,
        max_tokens=32,
        # 要求供应商在流末尾附带 usage，用来核对上报的 Token。
        stream_options={"include_usage": True},
    )
    outcome: Row = dict(
        mode="real", provider=provider, first_ms=None, reported_tokens=None
    )
    # 只记录首段耗时和用量，不保存回答正文。
    async with c.stream(
        "POST", url + "/chat/completions", headers=headers, json=body
    ) as r:
        r.raise_for_status()
        async for line in r.aiter_lines():
            if not line.startswith("data:"):
                continue
            raw = line[5:].strip()
            if raw == "[DONE]":
                if outcome["first_ms"] is None:
                    raise ValueError("未收到正文")
                return outcome
            data = json.loads(raw)
            # usage 可能只在最后一条事件出现，也可能完全没有。
            if data.get("usage"):
                outcome["reported_tokens"] = data["usage"].get("total_tokens")
            # 第一次看到非空增量时记下首段耗时。
            if (
                outcome["first_ms"] is None
                and data.get("choices")
                and data["choices"][0].get("delta", {}).get("content")
            ):
                outcome["first_ms"] = round((perf_counter() - start) * 1000)
    # 连接关了还没等到 [DONE]，按未正常结束处理。
    raise ValueError("流未正常结束")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=["deepseek", "glm"])
    parser.add_argument(
        "--send",
        metavar="MODEL",
        default="",
        help="发送一次可能收费的 32 Token 上限请求，仅用于指定模型",
    )
    args = parser.parse_args()
    # 出错只打印简短原因并以非零码退出，不把整段堆栈甩给使用者。
    async with httpx.AsyncClient(timeout=30, trust_env=False) as c:
        try:
            print(await inspect(c, args.provider, args.send))
        except HTTPException as exc:
            raise SystemExit(exc.detail) from None
        except httpx.HTTPStatusError as exc:
            raise SystemExit(f"供应商返回 HTTP {exc.response.status_code}") from None
        except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
            raise SystemExit(
                "检查运行模式、网络和响应格式 · " + type(exc).__name__
            ) from None


if __name__ == "__main__":
    asyncio.run(main())
