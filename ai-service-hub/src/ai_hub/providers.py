"""切换上游。网关只需知道怎样一段一段地读出正文。"""

from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Literal, Protocol

import httpx
from pydantic import BaseModel, SecretStr

from ai_hub.chat import ChatRequest


# 沿用 1.2 的 Protocol。stream() 返回异步生成器，调用方用 async for 读。
class LLMProvider(Protocol):
    # 页面和日志据此显示当前接的是模拟模型还是真实供应商。
    mode: Literal["mock", "real"]

    def stream(self, question: ChatRequest) -> AsyncGenerator[str]: ...


# 本地模式使用脚本分配的模型地址。页面不能指定上游网址。
@dataclass
class MockProvider:
    client: httpx.AsyncClient
    model_url: str
    mode: Literal["mock", "real"] = "mock"

    # 连同本次提问的两个延迟值和故障选项一起发给本地模型。
    def stream(self, question: ChatRequest) -> AsyncGenerator[str]:
        return read_stream(
            self.client, self.model_url + "/generate", question.model_dump()
        )


# 只有显式开启 real 时才会创建这个适配器。密钥只留在服务端。
@dataclass
class DeepSeekProvider:
    client: httpx.AsyncClient
    key: SecretStr
    mode: Literal["mock", "real"] = "real"

    # 只传供应商需要的字段。模拟参数和页面使用的模型别名都不外发。
    def stream(self, question: ChatRequest) -> AsyncGenerator[str]:
        # 真实模式固定请求官方地址，页面不能把它改成任意站点。
        return read_stream(
            self.client,
            "https://api.deepseek.com/chat/completions",
            {
                "model": "deepseek-flash",
                "messages": [message.model_dump() for message in question.messages],
                "stream": True,
            },
            headers={"Authorization": f"Bearer {self.key.get_secret_value()}"},
        )


# 上游响应只取流式实验需要的字段。只有角色或用量的事件没有新增正文。
class Delta(BaseModel):
    content: str | None = None


class Choice(BaseModel):
    delta: Delta
    # 正常结束时供应商可能给出 stop。达到长度限制等情况要单独处理。
    finish_reason: str | None = None


# 每条 data 反序列化成一个 Chunk，再取 choices[0] 读增量。
class Chunk(BaseModel):
    choices: list[Choice]


# 没收到约定的结束标记，不能因为连接关了就说传输完成。
class IncompleteStream(Exception):
    pass


# 两个适配器共用相同的单行 data 格式，每次请求只取一个回答。
async def read_stream(
    client: httpx.AsyncClient,
    url: str,
    payload: dict[str, object],
    headers: dict[str, str] | None = None,
) -> AsyncGenerator[str]:
    # 这次响应的使用范围要覆盖整个读取过程。退出时只关闭这份响应。
    async with client.stream("POST", url, json=payload, headers=headers) as response:
        response.raise_for_status()
        # 记下是否真的交出过正文：只有 [DONE] 没有正文也算中途失败。
        has_text = False
        async for line in response.aiter_lines():
            # 保活注释和空行都不包含回答。实验中两种上游每条数据各占一行。
            if not line.startswith("data:"):
                continue
            data = line.removeprefix("data:").strip()
            if data == "[DONE]":
                if not has_text:
                    raise IncompleteStream
                return

            chunk = Chunk.model_validate_json(data)
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            if choice.delta.content:
                has_text = True
                yield choice.delta.content
            # length 等其他结束原因说明回答被截断，不能当正常完成。
            if choice.finish_reason not in (None, "stop"):
                raise IncompleteStream

        # 正文也许已经有了句号，协议里的 [DONE] 却还没到。
        raise IncompleteStream
