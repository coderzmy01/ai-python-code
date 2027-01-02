"""从临时环境采集工单。只保留排查需要的响应和数值。"""

import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from uuid import uuid4

import httpx

from hub.benchmark import write_report
from hub.db import Row


# 在临时全栈环境里依次制造 8 个故障场景，把证据和答案写成工单。
def collect(c: httpx.Client, wait: Callable[[Callable[[], bool]], None]) -> None:
    # 从控制台页面里取出管理员令牌，后面调管理接口要用。
    match = re.search(r"initial\s*=\s*'([^']+)'", c.get("/console").text)
    assert match
    admin = {"X-Console": match[1]}
    # 收集所有工单；log 负责自动编号并追加。
    cases: list[Row] = []

    # 每张工单包含现象、排查面板、三个选项、正确答案和解释。
    def log(
        title: str, proof: Row, choices: list[str], answer: int, reason: str
    ) -> None:
        cases.append(
            dict(
                code=f"INC-{len(cases) + 1:03}",
                title=title,
                panels=proof,
                choices=choices,
                answer=answer,
                reason=reason,
            )
        )

    # 演示应用的 Bearer 凭据。
    def app(name: str) -> dict[str, str]:
        return {"Authorization": "Bearer demo-" + name}

    # 发一笔带默认模拟延迟的聊天请求，可覆盖任意字段或指定幂等键。
    def call(
        name: str = "aftercare-a", key: str = "", **opts: object
    ) -> httpx.Response:
        body: Row = dict(
            model="smart-chat",
            messages=[dict(role="user", content="E17")],
            mock_ttft_ms=25,
            mock_chunk_ms=45,
        )
        return c.post(
            "/v1/chat/completions",
            json=body | opts,
            headers=app(name) | {"Idempotency-Key": key or uuid4().hex},
        )

    # 按响应头里的业务编号查业务详情。
    def detail(r: httpx.Response, name: str = "aftercare-a") -> Row:
        rid = r.headers["X-Operation-ID"]
        data: Row = (
            c.get("/v1/requests/" + rid, headers=app(name)).raise_for_status().json()
        )
        return data

    # 只挑账务字段做面板，不把整份详情塞进页面。
    def bill(d: Row) -> Row:
        return dict(
            业务编号=d["rid"],
            状态=d["state"],
            预留=d["reserved"],
            用量来源=d["usage_source"],
            结算笔数=d["settlements"],
            已扣=d["cost"],
        )

    # 场景一：同一个幂等键以 500 故障发两次，验证两次入站、两次尝试、只结算一笔。
    key = uuid4().hex
    a = call(key=key, mock_fault="500")
    b = call(key=key, mock_fault="500")
    d = detail(b)
    assert a.headers["X-Operation-ID"] == d["rid"] and d["settlements"] == 1
    assert len(d["attempts"]) == len(d["requests"]) == 2
    log(
        "客服只点了一次，为什么查到了两次请求？",
        {"入站记录": d["requests"], "模型尝试": d["attempts"], "账本": bill(d)},
        [
            "扣了两笔，需要退款",
            "客户端重发同一操作，只结算一次",
            "两条记录都是缓存命中",
        ],
        1,
        "第二次入站标记 replay。首次操作中主模型拒绝接单，备用模型完成。"
        "重放没有再产生模型调用。",
    )

    # 读到首段便关闭流，等网关完成收尾。
    with c.stream(
        "POST",
        "/v1/chat/completions",
        headers=app("aftercare-a"),
        json=dict(
            model="smart-chat",
            stream=True,
            mock_chunk_ms=4000,
            messages=[dict(role="user", content="E17")],
        ),
    ) as stream:
        stream.raise_for_status()
        next(stream.iter_lines())
    # 等业务离开 processing 再查，避免读到还没收尾的中间状态。
    wait(lambda: detail(stream)["state"] != "processing")
    d = detail(stream)
    assert d["end_reason"] == "client_aborted"
    log(
        "点停止后页面只剩半句话，这笔钱该不该退？",
        {
            "连接状态": {"HTTP": stream.status_code, "结束原因": d["end_reason"]},
            "模型尝试": d["attempts"],
            "账本": bill(d),
        },
        ["HTTP 成功就收全款", "应立刻退回全部预留", "按已产生的用量核对回执"],
        2,
        "响应头先到达，断开前已有正文。冻结与结算分开判断，实际用量等供应商回执确认。",
    )

    # 场景三：上传改过条款的新手册并设为名单试用，验证只有名单内主管看到新版。
    docs = "/lab/documents/a"

    # 查看企业 A 售后手册的当前状态和版本列表。
    def book() -> Row:
        x: Row = (
            c.get(docs, params={"library": "handbook"}, headers=admin)
            .raise_for_status()
            .json()
        )
        return x

    # 上传手册新版本，返回版本号。
    def upload(text: str, fault: bool = False) -> int:
        r = c.post(
            docs + "?library=handbook", headers=admin, json=dict(text=text, fault=fault)
        )
        return int(r.raise_for_status().json()["version"])

    # 把 E17 条款里的「报错照片」改成「订单截图」，上传后等它就绪。
    v = upload(book()["current"].replace("报错照片", "订单截图"))
    wait(lambda: book()["versions"][0]["status"] == "ready")
    # 设为试用版本，只允许 trainer 和 trainer2 两个主管读。
    c.post(
        f"{docs}/{v}/preview?library=handbook",
        headers=admin,
        json={"readers": ["trainer", "trainer2"]},
    ).raise_for_status()

    # 用各自凭据检索 E17，看读到的版本和命中内容。
    def read(name: str) -> Row:
        r = c.post(
            "/v1/retrieve",
            headers=app(name),
            json=dict(query="E17", library="handbook"),
        )
        x = r.raise_for_status().json()
        return dict(应用=name, 版本=x["version"], 命中=x["data"][0]["content"])

    versions = [read(name) for name in ["trainer", "aftercare-a", "aftercare-b"]]
    assert versions[0]["版本"] == v != versions[1]["版本"]
    log(
        "新版刚上传成功，为什么客服仍要求提供旧材料？",
        {
            "版本状态": {k: book()[k] for k in ["active", "preview", "readers"]},
            "独立检索": versions,
        },
        ["仅指定人员在试用", "企业 B 的手册覆盖了企业 A 的手册", "旧版缓存未清除"],
        0,
        "独立检索没有使用对话缓存。就绪不等于全量发布，当前仅名单内主管读取试用版。",
    )

    # 场景四和八：把主模型并发名额设为 1，制造「排队慢」和「上游首段慢」两种对照。
    route = dict(
        name="smart-chat", slots=1, targets=[dict(provider="mock", model="primary")]
    )
    c.post("/lab/routes", headers=admin, json=route).raise_for_status()

    # 根据等待名额是否超过 300ms 判断主要原因，生成对应工单。
    def slow(s: Row) -> None:
        queued = s["stages"]["等待名额"] > 300
        log(
            "发出问题后，客服等了很久才看到第一句话。",
            {
                "网关耗时 ms": dict(首段=s["ttft_ms"], **s["stages"]),
                "模型尝试": s["attempts"],
                "账本": bill(s),
            },
            ["模型等待首段过长", "同一模型的并发名额不足", "缓存回源合并"],
            1 if queued else 0,
            "对比等待名额和模型实际 first_ms。本次主要耗时在"
            + ("模型排队。" if queued else "上游首段。"),
        )

    # 一个请求占住唯一名额，另一个晚 0.24 秒发出，前者等待名额会超过 300ms。
    with ThreadPoolExecutor(2) as pool:
        job = pool.submit(call, mock_chunk_ms=1100)
        time.sleep(0.24)
        delayed = detail(call())
        job.result().raise_for_status()
    # 再发一个单请求但首段延迟 960ms 的调用，作为上游首段慢的对照。
    upstream = detail(call(mock_ttft_ms=960))
    assert (
        delayed["stages"]["等待名额"] > 300
        and upstream["attempts"][0]["first_ms"] > 800
    )
    slow(delayed)
    # 场景五：触发审计延迟投递，结算已成功但审计事件暂时未送达。
    d = detail(call(mock_fault="audit", thread="complaint"))
    assert not d["audit"][0]["delivered"] and d["settlements"] == 1
    log(
        "财务有流水，客服却找不到会话记录。",
        {
            "账本": bill(d),
            "审计投递": d["audit"],
            "网关": {"结束原因": d["end_reason"]},
        },
        ["撤销扣款", "重新调用模型", "检查待投递事件，恢复后补投"],
        2,
        "账务事务已提交，审计未送达。按事件编号补投后再查会话，无需再次扣款。",
    )
    # 场景六：把客服应用 RPM 设为 1，再请求触发应用限流，用销售请求成功作对比。
    policy = dict(rpm=1, libraries="handbook", can_read=True)
    c.post(
        "/lab/apps/a/aftercare-a/policy", json=policy, headers=admin
    ).raise_for_status()
    denied = call()
    sales = call("sales")
    assert denied.status_code == 429 and sales.status_code == 200
    log(
        "同一企业里销售正常，客服接口却反复返回 429。",
        {
            "客服请求": {
                "编号": denied.headers["X-Request-ID"],
                "HTTP": 429,
                "原因": denied.json()["detail"],
                "业务编号": denied.headers.get("X-Operation-ID"),
            },
            "销售请求": bill(detail(sales, "sales")),
            "客服每分钟请求上限": policy["rpm"],
        },
        ["客服应用独立额度耗尽", "企业余额为零", "整个租户已被限流"],
        0,
        "拒绝发生在应用限流阶段，未进入冻结。应先核对应用窗口，不能仅看企业余额。",
    )
    # 场景七：上传带故障的版本，等它失败，验证未就绪版本不能发布。
    fault = upload("E17 请登记编号", True)
    wait(lambda: book()["versions"][0]["status"] == "failed")
    x = book()
    assert x["versions"][0]["version"] == fault and x["active"] != fault
    log(
        "导入任务停止推进，应该重新上传整份手册吗？",
        {
            "任务详情": x["versions"][0],
            "发布指针": {"线上": x["active"], "试用": x["preview"]},
        },
        ["直接切到最新版", "检查失败原因，修复后重放原任务", "清空线上知识库"],
        1,
        "重试已耗尽，未就绪的版本不能发布。重放前还需检查版本是否已过期。",
    )
    # 把上游首段慢的工单补上，再把全部工单写入样例文件。
    slow(upstream)
    write_report(
        "incidents-mock.json",
        dict(created=datetime.now(UTC).isoformat(), mode="mock", cases=cases),
    )
    print("隔离工单", len(cases), flush=True)
