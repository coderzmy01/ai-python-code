"""只向本机 Nginx 发模拟请求。三轮分别检查完整、降级和中断的业务结果。"""

import os
from uuid import uuid4

from locust import HttpUser, constant, task


# 一次任务是一笔全新操作，即使问题相同也不会复用上次的业务编号。
class Support(HttpUser):
    host = "http://127.0.0.1:8310"
    wait_time = constant(0.5)

    @task
    def ask(self) -> None:
        fault = os.getenv("FAULT", "none")
        with self.client.post(
            "/v1/chat/completions",
            headers={
                "Authorization": "Bearer demo-support",
                "Idempotency-Key": uuid4().hex,
            },
            json={
                "model": "smart-chat",
                "messages": [{"role": "user", "content": "E17"}],
                "stream": True,
                "mock_fault": fault,
                "mock_ttft_ms": 150,
                "mock_chunk_ms": 300,
            },
            catch_response=True,
            name=f"chat-{fault}",
        ) as response:
            # 故意断开的轮次，若平台反而补出了完整回答，同样要判失败。
            ok = response.status_code == 200 and "设备型号" in response.text
            if fault == "interrupt":
                ok = ok and '"error"' in response.text and "[DONE]" not in response.text
            else:
                ok = ok and "照片" in response.text and "[DONE]" in response.text
            if not ok:
                response.failure("流的结束状态与预期不符")
