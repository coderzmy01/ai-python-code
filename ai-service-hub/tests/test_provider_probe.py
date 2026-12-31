"""真实供应商探测的离线测试：用内存传输替身，禁止真实外发。"""

import asyncio

import httpx
import pytest

from hub.probe import inspect


def test_probe_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    async def check() -> None:
        sent: list[str] = []

        # GET 返回模型清单；POST 返回一段正文、一个带用量的末尾事件和 [DONE]。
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
            # 未开 real 模式时直接拒绝，而且一个请求都没有发出。
            monkeypatch.setenv("LLM_MODE", "mock")
            with pytest.raises(ValueError):
                await inspect(c, "glm")
            assert not sent
            # 开了 real 并配置密钥后，先列清单，再发一次小请求读回上报用量。
            monkeypatch.setenv("LLM_MODE", "real")
            monkeypatch.setenv("HUB_LLM_GLM", "offline")
            assert (await inspect(c, "glm"))["models"] == 1
            assert (await inspect(c, "glm", "test"))["reported_tokens"] == 9
            # 两次调用合计只应发出先 GET 后 POST 两个请求。
            assert sent == ["GET", "POST"]

    asyncio.run(check())
