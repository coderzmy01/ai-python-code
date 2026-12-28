"""给每次对话分配入站编号，不读取正文与密钥，也不缓冲 SSE。"""

from uuid import uuid4

import structlog
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from hub.db import Row, Stores, rows


class Arrival:
    def __init__(self, app: ASGIApp, db: Stores):
        self.app, self.db = app, db

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope["path"] != "/v1/chat/completions"
            or scope["method"] != "POST"
        ):
            await self.app(scope, receive, send)
            return
        rid = uuid4().hex
        trace: Row = dict(q=rid, r="", a="", who="", outcome="received", reason="")
        scope.setdefault("state", {})["arrival"] = trace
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

        async def start(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = rid
                trace["status"] = message["status"]
                trace["r"] = headers.get("X-Operation-ID", "")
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
                    # 账务可能已完成，不因追踪失败改变返回语义。
                    structlog.get_logger().warning("arrival_incomplete", request_id=rid)
            await send(message)

        await self.app(scope, receive, start)
