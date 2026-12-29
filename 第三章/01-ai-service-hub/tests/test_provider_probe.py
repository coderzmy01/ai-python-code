import asyncio

import httpx
import pytest

from hub.probe import inspect


def test_probe_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    async def check() -> None:
        sent: list[str] = []

        def handle(request: httpx.Request) -> httpx.Response:
            sent.append(request.method)
            if request.method == "GET":
                return httpx.Response(200, json={"data": [{"id": "test"}]})
            return httpx.Response(
                200,
                text='data: {"choices":[{"delta":{"content":"OK"}}]}\n\n'
                'data: {"usage":{"total_tokens":9},"choices":[]}\n\n'
                "data: [DONE]\n\n",
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as c:
            monkeypatch.setenv("LLM_MODE", "mock")
            with pytest.raises(ValueError):
                await inspect(c, "glm")
            assert not sent
            monkeypatch.setenv("LLM_MODE", "real")
            monkeypatch.setenv("HUB_LLM_GLM", "offline")
            assert (await inspect(c, "glm"))["models"] == 1
            assert (await inspect(c, "glm", "test"))["reported_tokens"] == 9
            assert sent == ["GET", "POST"]

    asyncio.run(check())
