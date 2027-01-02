"""验证台提交的提问，以及网关向验证台发送的事件。"""

import json
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints


# 轻量实验只发一条用户消息，平台的会话记录见 src/hub/。
class Message(BaseModel):
    role: Literal["user"]
    content: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
    ]


# 由 FastAPI 把请求体读成 ChatRequest。每次提问都有自己的等待参数。
class ChatRequest(BaseModel):
    # 页面只认网关提供的模型名。真正请求哪个服务由网关决定。
    model: Literal["smart-chat", "service-chat"]
    messages: list[Message] = Field(min_length=1, max_length=1)
    stream: Literal[True]

    # 只有本地模拟服务会用到这三个参数。两个等待时间的单位都是毫秒。
    mock_ttft_ms: int = Field(default=600, ge=0, le=10000)
    mock_chunk_ms: int = Field(default=1200, ge=0, le=10000)
    mock_fault: Literal["none", "429", "500", "interrupt"] = "none"


# 本项目每条 SSE 事件只有一行 data，空行把相邻事件分开。
# JSON 编码会转义回答里的换行符，避免把一句话拆成多条事件。
def event(payload: dict[str, object]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


# delta.content 只放本次新增的文字。第二段不用重发第一段。
def text_event(text: str) -> str:
    return event({"choices": [{"delta": {"content": text}}]})


# 只有收到这个标记，才把本次传输当作正常结束。
DONE = "data: [DONE]\n\n"
