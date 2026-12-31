"""只向本机 Nginx 发模拟请求。三轮分别检查完整、降级和中断的业务结果。"""

import os
from uuid import uuid4

from locust import HttpUser, constant, task


# 一次任务是一笔全新操作，即使问题相同也不会复用上次的业务编号。
class Support(HttpUser):
    # 只打本机 Nginx，不直接访问 FastAPI 端口。
    host = "http://127.0.0.1:8310"
    # 每个虚拟用户每 0.5 秒发一次请求，持续产生并发。
    wait_time = constant(0.5)

    @task
    def ask(self) -> None:
        # 由外部脚本按轮次切换 FAULT：none 完整、interrupt 中断等。
        fault = os.getenv("FAULT", "none")
        with self.client.post(
            "/v1/chat/completions",
            headers={
                "Authorization": "Bearer demo-support",
                # 每次新建幂等键，压测里的每笔请求都是独立业务。
                "Idempotency-Key": uuid4().hex,
            },
            json={
                "model": "smart-chat",
                "messages": [{"role": "user", "content": "E17"}],
                "stream": True,
                "mock_fault": fault,
                # 首段等 150ms、段间 300ms，一轮完整回答约 450ms。
                "mock_ttft_ms": 150,
                "mock_chunk_ms": 300,
            },
            # 自己判断成败，不让 Locust 只凭 HTTP 状态码记成功。
            catch_response=True,
            # 报表里按故障类型合并统计这个接口。
            name=f"chat-{fault}",
        ) as response:
            # 先确认拿到 200 和第一句，再按轮次检查结束方式。
            ok = response.status_code == 200 and "设备型号" in response.text
            # 中断轮次要带 error 且没有结束标记；其他轮次两句齐全并以 [DONE] 收尾。
            if fault == "interrupt":
                ok = ok and '"error"' in response.text and "[DONE]" not in response.text
            else:
                ok = ok and "照片" in response.text and "[DONE]" in response.text
            # 结束状态不符要记失败，避免把异常轮次算进成功吞吐。
            if not ok:
                response.failure("流的结束状态与预期不符")
