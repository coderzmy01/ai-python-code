"""给每次对话分配入站编号，不读取正文与密钥，也不缓冲 SSE。"""

from uuid import uuid4

import structlog
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from hub.db import Row, Stores, rows


# ASGI 中间件：只处理 POST /v1/chat/completions，进入业务前先记一笔入站请求。
class Arrival:
    def __init__(self, app: ASGIApp, db: Stores):
        self.app, self.db = app, db

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # 其他路径和方法的请求原样放行，不记入站。
        if (
            scope["type"] != "http"
            or scope["path"] != "/v1/chat/completions"
            or scope["method"] != "POST"
        ):
            await self.app(scope, receive, send)
            return
        # 每次入站请求生成独立编号；trace 挂在 scope 上，供后续处理补充字段。
        rid = uuid4().hex
        trace: Row = dict(q=rid, r="", a="", who="", outcome="received", reason="")
        scope.setdefault("state", {})["arrival"] = trace
        # 先写入站记录；账务库不可用时直接 503，不放行这笔请求。
        try:
            async with self.db.bill.begin() as c:
                await rows(
                    c,
                    """INSERT INTO inbound(request_id,rid,app,actor,outcome)
                    VALUES(:q,'','','','received')""",
                    q=rid,
                )
        except (SQLAlchemyError, OSError):
            await JSONResponse(
                {"detail": "记录服务暂不可用"}, 503, {"X-Request-ID": rid}
            )(scope, receive, send)
            return

        # 包装 send：响应头发出前拿到状态码和 X-Operation-ID，再补全记录。
        async def start(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                # 入站编号随响应头返回，日志和调用方可以按它对上同一次请求。
                headers["X-Request-ID"] = rid
                trace["status"] = message["status"]
                trace["r"] = headers.get("X-Operation-ID", "")
                # 业务还没接手就返回的（如 422），记成被拒绝并补上原因。
                if trace["outcome"] == "received":
                    trace["outcome"] = "rejected"
                    trace["reason"] = trace["reason"] or {
                        422: "参数校验未通过",
                        503: "依赖服务不可用",
                    }.get(message["status"], "未受理")
                try:
                    async with self.db.bill.begin() as c:
                        await rows(
                            c,
                            """UPDATE inbound SET app=:a,actor=:who,
                            rid=:r,status=:status,reason=:reason,outcome=:outcome
                            WHERE request_id=:q""",
                            **trace,
                        )
                except (SQLAlchemyError, OSError):
                    # 追踪更新失败只记日志；账务可能已经成功，不能改返回结果。
                    structlog.get_logger().warning("arrival_incomplete", request_id=rid)
            # 记录更新完才真正把响应头发出去。
            await send(message)

        await self.app(scope, receive, start)
