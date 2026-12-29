"""显式使用真实供应商做一次最小连通性探测。只输出状态和用量。"""

import argparse
import asyncio
import json
from time import perf_counter

import httpx
from fastapi import HTTPException

from hub import profiles
from hub.db import Row


async def inspect(c: httpx.AsyncClient, provider: str, model: str = "") -> Row:
    if not profiles.live():
        raise ValueError("只在显式设置 LLM_MODE=real 后进行探测")
    url, headers = profiles.endpoint(provider)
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
        stream_options={"include_usage": True},
    )
    outcome: Row = dict(
        mode="real", provider=provider, first_ms=None, reported_tokens=None
    )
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
            if data.get("usage"):
                outcome["reported_tokens"] = data["usage"].get("total_tokens")
            if (
                outcome["first_ms"] is None
                and data.get("choices")
                and data["choices"][0].get("delta", {}).get("content")
            ):
                outcome["first_ms"] = round((perf_counter() - start) * 1000)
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
