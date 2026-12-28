"""模拟售后系统的后端。只发送一次提问，随后按业务结果编号查账。"""

import argparse
import json
import os
from uuid import uuid4

import httpx


# 应用只认识 smart-chat。选择哪个上游是平台的事。
def ask(client: httpx.Client, fault: str) -> None:
    body = {
        "model": "smart-chat",
        "messages": [{"role": "user", "content": "客户说机器显示 E17，帮我写两句话。"}],
        "stream": True,
        "mock_fault": fault,
    }
    with client.stream(
        "POST", "/chat/completions", json=body, headers={"Idempotency-Key": uuid4().hex}
    ) as response:
        response.raise_for_status()
        rid = response.headers["X-Operation-ID"]
        print(f"业务编号 {rid}")
        for line in response.iter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            value = json.loads(data)
            if "error" in value:
                print("\n" + value["error"]["message"], end="")
                break
            print(value["choices"][0]["delta"].get("content", ""), end="", flush=True)
    print()
    detail = client.get("/requests/" + rid)
    detail.raise_for_status()
    item = detail.json()
    for attempt in item["attempts"]:
        print(attempt["model"], attempt["result"])
    if item["state"] == "pending_reconcile":
        print(item["end_reason"], item["state"], "缺少用量，等待核对")
    else:
        print(item["end_reason"], item["state"], "本次结算", item["cost"], "积分")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fault", choices=["none", "500", "interrupt"], default="none")
    parser.add_argument("--port", type=int, default=8310)
    args = parser.parse_args()
    key = os.getenv("HUB_KEY", "demo-support")
    with httpx.Client(
        base_url=f"http://127.0.0.1:{args.port}/v1",
        headers={"Authorization": f"Bearer {key}"},
        trust_env=False,
        timeout=30,
    ) as client:
        ask(client, args.fault)
