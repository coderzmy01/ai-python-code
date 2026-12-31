"""测试默认走本机 HTTP。即使用户设置了真密钥，测试也不会使用。"""

import asyncio
import json
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from pydantic import SecretStr

from ai_hub.app import build_app
from ai_hub.chat import DONE, ChatRequest, text_event
from ai_hub.mock import FIRST, SECOND
from ai_hub.providers import DeepSeekProvider, MockProvider
from demo import run_hub, serve, upstream

PATH = "/v1/chat/completions"


# 每次创建新的参数。缩短等待，测试先后关系，不断言某个毫秒数。
def question(**options: object) -> dict[str, object]:
    return {
        "model": "smart-chat",
        "messages": [{"role": "user", "content": "客户反馈 E17，请帮我回复。"}],
        "stream": True,
        "mock_ttft_ms": 1,
        "mock_chunk_ms": 1,
        **options,
    }


# 先看验证台入口，再核对真实发回的两个片段和正常结束标记。
def test_console_and_chat() -> None:
    async def check() -> None:
        async with (
            run_hub("mock") as url,
            httpx.AsyncClient(base_url=url, trust_env=False) as user,
        ):
            # 控制台占位符应被替换成当前模式，聊天流就是两段正文加结束标记。
            page = await user.get("/console")
            assert page.status_code == 200
            assert "LLM_MODE=mock" in page.text
            assert "__MODE__" not in page.text
            response = await user.post(PATH, json=question())
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            assert response.text == text_event(FIRST) + text_event(SECOND) + DONE

    asyncio.run(check())


# 让上游无限期等通知。只有用户实际读到第一句，才允许它发第二句。
# 如果把网关改成先读完整份响应，这项测试会在等待第一句时超时。
def test_first_sentence_arrives_before_model_finishes() -> None:
    async def check() -> None:
        # release 控制第二句何时发出，用来证明第一句确实先到达用户。
        release = asyncio.Event()
        model = FastAPI()

        async def two_sentences() -> AsyncIterator[str]:
            yield text_event(FIRST)
            await release.wait()
            yield text_event(SECOND)
            yield DONE

        # 同时检查两个时间参数是不是发到了模型，而非页面自己延迟显示。
        @model.post("/generate")
        async def generate(body: ChatRequest) -> StreamingResponse:
            assert (body.mock_ttft_ms, body.mock_chunk_ms) == (3000, 4000)
            return StreamingResponse(two_sentences(), media_type="text/event-stream")

        async with (
            serve(model) as model_url,
            httpx.AsyncClient(trust_env=False) as client,
            serve(build_app(MockProvider(client, model_url))) as url,
            httpx.AsyncClient(base_url=url, trust_env=False) as user,
        ):
            data = question(mock_ttft_ms=3000, mock_chunk_ms=4000)
            async with user.stream("POST", PATH, json=data) as response:
                # 如果网关先缓冲完整响应，这里等第一句会超时，测试就会失败。
                lines = response.aiter_lines()
                try:
                    async with asyncio.timeout(3):
                        assert await anext(lines) == text_event(FIRST).strip()
                        assert await anext(lines) == ""
                finally:
                    release.set()
                assert await anext(lines) == text_event(SECOND).strip()
                assert [line async for line in lines] == ["", "data: [DONE]", ""]

    asyncio.run(check())


# 读完第一段就离开，下一位仍能完整提问。这里不推断模型端的计费状态。
def test_close_early_then_ask_again() -> None:
    async def check() -> None:
        async with (
            run_hub("mock") as url,
            httpx.AsyncClient(base_url=url, trust_env=False) as user,
        ):
            # 第一段到达后立刻退出 with 关闭响应，不读第二段。
            data = question(mock_chunk_ms=5000)
            async with user.stream("POST", PATH, json=data) as response:
                assert await anext(response.aiter_lines()) == text_event(FIRST).strip()
            assert response.is_closed
            next_reply = await user.post(PATH, json=question())
            assert next_reply.text.endswith(text_event(SECOND) + DONE)

    asyncio.run(check())


# 头部失败和半途缺少结束标记都不能在网关这里被改写成正常回答。
# 三档故障都必须带 error 事件且没有 [DONE]：429/500 不发首段，中断保留首段缺第二段。
@pytest.mark.parametrize("fault", ["429", "500", "interrupt"])
def test_mock_failure(fault: str) -> None:
    async def check() -> None:
        async with (
            run_hub("mock") as url,
            httpx.AsyncClient(base_url=url, trust_env=False) as user,
        ):
            response = await user.post(PATH, json=question(mock_fault=fault))
            assert DONE not in response.text
            assert '"error"' in response.text
            if fault == "interrupt":
                assert response.text.startswith(text_event(FIRST))
                assert SECOND.strip() not in response.text
            else:
                assert FIRST not in response.text
                assert f"HTTP {fault}" in response.text

    asyncio.run(check())


# 同时发来两笔，一笔故障不该改变另一笔的回答。
def test_per_request_settings() -> None:
    async def check() -> None:
        async with (
            run_hub("mock") as url,
            httpx.AsyncClient(base_url=url, trust_env=False) as user,
        ):
            # 一笔中断与一笔正常请求同时发出，互不影响；坏参数返回 422。
            failed, normal = await asyncio.gather(
                user.post(PATH, json=question(mock_fault="interrupt")),
                user.post(PATH, json=question()),
            )
            assert DONE not in failed.text
            assert normal.text.endswith(DONE)
            for invalid in (question(mock_chunk_ms=-1), question(messages=[])):
                assert (await user.post(PATH, json=invalid)).status_code == 422

    asyncio.run(check())


# 使用内存传输替身检查真实模式的请求格式，禁止外发，测试值不是密钥。
def test_real_adapter_offline() -> None:
    # 校验发往供应商的地址、鉴权头和请求体；空正文与仅用量事件都应被跳过。
    def inspect(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.deepseek.com/chat/completions"
        assert request.headers["authorization"] == "Bearer test-only"
        assert json.loads(request.content) == {
            "model": "deepseek-flash",
            "messages": question()["messages"],
            "stream": True,
        }
        # 先来的空正文和只有用量的事件都不该算一段回答。
        return httpx.Response(
            200,
            text=(
                'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
                'data: {"choices":[{"delta":{"content":"测试"}}]}\n\n'
                'data: {"choices":[],"usage":{}}\n\n'
                "data: [DONE]\n\n"
            ),
        )

    async def check() -> None:
        transport = httpx.MockTransport(inspect)
        async with httpx.AsyncClient(transport=transport) as client:
            provider = DeepSeekProvider(client, SecretStr("test-only"))
            body = ChatRequest.model_validate(question(mock_fault="500"))
            assert [part async for part in provider.stream(body)] == ["测试"]
            app = build_app(provider)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost"
            ) as user:
                page = await user.get("/console")
                assert "LLM_MODE=real" in page.text
                assert "test-only" not in page.text

    asyncio.run(check())


# 缺少密钥或误拼模式时，直接在启动阶段报错。
def test_invalid_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)

    async def check() -> None:
        async with httpx.AsyncClient() as client:
            # 没配密钥的 real 和拼错的模式都要在启动时抛错，而不是悄悄退回 mock。
            for mode in ["real", "typo"]:
                with pytest.raises(ValueError):
                    async with upstream(client, mode):
                        pytest.fail("不应启动服务")

    asyncio.run(check())
