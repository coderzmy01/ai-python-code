"""仅由 verify.py 在隔离环境调用，独立浏览器上下文不读取本机用户草稿。"""

import os
import re

from playwright.sync_api import expect, sync_playwright

if not re.fullmatch(r"hub-test-[a-f0-9]{10}", os.getenv("HUB_TEST", "")):
    raise SystemExit("请运行 verify.py --browser")

with sync_playwright() as p:
    b = p.chromium.launch(executable_path=os.getenv("HUB_CHROMIUM"))
    t = b.new_page(viewport={"width": 1360, "height": 900})
    t.set_default_timeout(6500)
    problems = []
    t.on("pageerror", lambda e: problems.append(str(e)))
    t.on(
        "response",
        lambda r: problems.append((r.status, r.url)) if r.status >= 400 else None,
    )
    base = "http://127.0.0.1:" + os.environ["HUB_PORT"]

    def ui(cmd):
        t.click('[data-cmd="' + cmd + '"]')

    def ok():
        t.wait_for_timeout(200)
        assert not problems, problems
        assert not t.inner_text("#notice"), t.inner_text("#notice")
        assert t.evaluate("document.body.scrollWidth") <= t.viewport_size["width"]

    try:
        t.goto(base + "/desk")
        t.wait_for_selector("#list button")
        t.click("#generate")
        t.wait_for_selector(".source")
        r = t.inner_text("#operation")
        t.click("#confirm")
        t.click("#generate")
        t.wait_for_selector(".source")
        assert t.inner_text("#operation") != r
        expect(t.locator("#confirm")).to_be_enabled()
        r = t.inner_text("#operation")
        t.click("#confirm")
        t.reload()
        expect(t.locator("#operation")).to_have_text(r)
        expect(t.locator("#status")).to_have_text("草稿已确认")
        expect(t.locator("#confirm")).to_be_disabled()
        t.click("#edit")
        t.fill("#question", "我想退货，要带什么？退款进度怎么看？")
        t.click("#generate")
        expect(t.locator(".source")).to_have_count(2)
        print("二次确认与复合问答通过", flush=True)
        t.goto(base + "/console#runs")
        t.wait_for_selector("#runBudget")
        ok()
        ui("startRun")
        expect(t.locator("#other")).to_contain_text("签收 30 天", timeout=14000)
        ok()
        t.select_option("#runBudget", "256")
        ui("startRun")
        expect(t.locator("#other")).to_contain_text("任务剩余积分不足", timeout=8500)
        ui("startRun")
        t.locator('[data-cmd^="cancelRun/"]').first.click()
        expect(t.locator("#other")).to_contain_text("已取消", timeout=5000)
        t.wait_for_timeout(1600)
        ok()
        print("Agent 正常、预算不足、取消通过", flush=True)
        for width in [1360, 390]:
            t.set_viewport_size({"width": width, "height": 860})
            t.goto(base + "/console#incidents")
            t.wait_for_selector('[data-cmd="incident/INC-001"]')
            ok()
            ui("incident/INC-001")
            t.locator("details.clue summary").first.click()
            t.check('[name="answer"][value="1"]')
            ui("judge/INC-001")
            expect(t.locator("#judgement")).to_contain_text("判断正确")
            ok()
            ui("tab/7")
            t.wait_for_selector(".latency")
            ok()
            ui("tab/4")
            t.wait_for_selector("#candidate")
            assert t.locator('[name="reader"]').count() == 3
            ui("copyCurrent")
            expect(t.locator("#manual")).to_have_value(re.compile(".*E17.*"))
            ui("compareBook")
            expect(t.locator("#comparison")).to_contain_text("20 / 20")
            ok()
            ui("tab/8")
            t.wait_for_selector("#runBudget")
            ok()
            for i in [0, 1, 2, 3, 5, 6]:
                ui("tab/" + str(i))
                ok()
            print("UI OK", width, flush=True)
    finally:
        print("problems", problems)
        b.close()
