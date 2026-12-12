"""Single-turn delegation through the local renderer, real Runtime and offline model."""
from __future__ import annotations

import hashlib
import re
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from playwright.async_api import async_playwright, expect
from test_web_workbench import client_for, wait_run
from test_web_workbench import workbench_server as workbench_server  # noqa: PLC0414
from test_web_workbench_browser import assert_basics, assert_transport, open_workbench, screenshot, send

pytestmark = pytest.mark.browser
REVIEW = "核对 Project K 的两份交付时间"
WORK = "为 Project K 写入备注并确认语言"


@asynccontextmanager
async def workbench(server, *, narrow=False, connection_fault=False):
    async with async_playwright() as playwright, client_for(server) as api:
        browser = await playwright.chromium.launch(headless=True)
        try:
            viewport = {"width": 390, "height": 844, "has_touch": True} if narrow else {}
            context, page, errors = await open_workbench(browser, server, **viewport)
            page.set_default_timeout(12000)
            yield page, api
            await assert_basics(page)
            assert not errors
            assert_transport(page, connection_fault=connection_fault)
            await context.close()
        finally:
            await browser.close()


def progress(page):
    return page.get_by_role("region", name="子智能体进度", exact=True)


async def begin(page, *, review):
    plus = page.get_by_role("button", name="更多输入选项", exact=True)
    await plus.click()
    entry = page.get_by_role("button", name="子智能体", exact=True)
    if review:
        await entry.press("Enter")
        await expect(page.get_by_role("button", name="只读审查", exact=True)).to_be_focused()
        await page.keyboard.press("Enter")
    else:
        await entry.click()
        await page.get_by_role("button", name="分工执行", exact=True).click()
    chip = page.get_by_role("button", name="取消本轮子智能体", exact=True)
    await expect(chip).to_be_visible()
    controls = page.locator(".chat-composer .composer-send")
    assert await controls.evaluate("""area => {
        const rects = [".context-meter-trigger", ".model-picker", ".effort-picker", ".send-button"]
            .map(selector => area.querySelector(selector).getBoundingClientRect());
        const [meter, model, effort, send] = rects;
        return model.right <= effort.left + 1 && effort.right <= meter.left + 1 &&
            meter.right <= send.left + 1 && area.scrollWidth <= area.clientWidth + 1 &&
            rects.every(b => b.left >= 0 && b.right <= innerWidth + 1 &&
                Math.abs(b.top + b.height / 2 - model.top - model.height / 2) <= 1);
    }""")
    await screenshot(page, f"subagents-mode-{page.viewport_size['width']}.png")
    async with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/runs")) as submitted:
        await send(page, REVIEW if review else WORK)
    response = await submitted.value
    assert response.status == 202, await response.text()
    assert response.request.post_data_json["subagents"] == ("review" if review else "work")
    await expect(chip).to_have_count(0)
    await expect(page.get_by_role("heading", name="批准此次分工吗？")).to_be_visible(timeout=15000)
    goals = page.get_by_role("region", name="本轮分工")
    await expect(goals.get_by_role("listitem")).to_have_count(2)
    await expect(goals).to_contain_text("核查 A.txt" if review else "写入核验备注")
    await expect(goals).to_contain_text("核查 B.txt" if review else "测试提问")
    await expect(page.locator(".tool-group summary").last).to_contain_text("子智能体分工")
    await expect(page.locator(".approval-arguments")).to_be_hidden()
    return (await response.json())["id"]


async def approve_batch(page):
    await page.get_by_role("button", name="允许这一次", exact=True).click()
    await expect(progress(page)).to_be_visible(timeout=15000)
    await expect(progress(page).locator(".subagent-row")).to_have_count(2)


async def assert_waiting(page):
    card = progress(page)
    await expect(card.get_by_role("heading", name="这份报告使用哪种语言？")).to_be_visible(timeout=15000)
    await expect(card.get_by_role("button", name="允许这一次", exact=True)).to_be_visible(timeout=15000)
    await expect(card.locator(".approval-arguments")).to_contain_text("checked.txt")
    await expect(page.get_by_role("button", name="停止", exact=True)).to_be_in_viewport()
    await assert_basics(page)


async def test_review_joins_real_reads_in_same_chat_and_resets_mode(workbench_server):
    # Windows may supply the fixture's TEMP parent using an 8.3 short name.
    # Compare the receipt itself to the canonical path, without rewriting it.
    root = Path(workbench_server["cwd"]).resolve(strict=True)
    for name, hours in (("A.txt", 11), ("B.txt", 14)):
        (root / name).write_text(f"Project K: {hours} hours\n", encoding="utf-8")
    async with workbench(workbench_server) as (page, api):
        rid = await begin(page, review=True)
        before = await wait_run(api, rid, status="waiting_approval")
        assert before["subagents"] == "review" and before["subagent_ticket"] is None
        assert (await api.get("/tasks")).json()["tickets"] == []
        await screenshot(page, "subagents-desktop-approval.png")
        await page.locator(".subagent-parameters summary").click()
        await expect(page.locator(".approval-arguments")).to_be_visible()
        await expect(page.locator(".approval-arguments")).to_contain_text("reader")
        await approve_batch(page)
        card = progress(page)
        await expect(card.get_by_role("status")).to_have_text("已完成 · 2/2", timeout=15000)
        await expect(page.get_by_role("button", name="停止", exact=True)).to_have_count(0)
        final = await wait_run(api, rid)
        assert final["status"] == "completed", final.get("error")
        assert all(item in final["answer"] for item in ("A.txt 记录的是 11 小时", "B.txt 记录的是 14 小时", "冲突"))
        await expect(page.get_by_text(final["answer"], exact=True)).to_have_count(1)
        ticket = final["subagent_ticket"]
        assert ticket["parent_run_id"] == rid and ticket["source_session_id"] == final["session_id"]
        assert len({worker["session_id"] for worker in ticket["workers"]}) == 2
        reads = set()
        for worker in ticket["workers"]:
            assert worker["role"] == "reader" and "answer" not in worker and "cwd" not in worker
            child = (await api.get("/runs/" + worker["run_id"])).json()
            execution, = child["tool_executions"]
            assert execution["state"] == "checkpointed" and execution["tool_name"] == "file_read"
            data = execution["result"]["data"]
            path = Path(data["path"])
            assert path.parent == root and data["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
            reads.add(path.name)
        assert reads == {"A.txt", "B.txt"}
        await screenshot(page, "subagents-desktop-result.png")
        activity = page.get_by_role("button", name="执行状态与性能", exact=True)
        await activity.click()
        timeline = page.get_by_role("region", name="执行时间线与性能")
        await expect(timeline.get_by_role("heading", name="整组用量")).to_be_visible()
        await expect(timeline.get_by_role("heading", name="主智能体缓存与成本")).to_be_visible()
        await expect(timeline.locator(".metric-list").first.locator("dd")).to_have_text(["6", "未知", "未知", "未知"])
        await screenshot(page, "subagents-desktop-usage.png")
        await activity.click()
        await card.get_by_role("button", name="查看任务详情").click()
        detail = page.get_by_role("region", name="任务详情")
        await expect(detail.get_by_role("heading", name="交付时间核查", exact=True)).to_be_visible()
        await detail.get_by_role("button", name="打开工作对话", exact=True).first.click()
        await expect(page.get_by_text("这是任务的工作对话", exact=True)).to_be_visible()
        await expect(page.get_by_role("button", name="从这里分支", exact=True)).to_have_count(0)
        manage = page.get_by_role("button", name="管理当前对话", exact=True)
        await manage.click()
        await expect(page.get_by_role("dialog", name="当前对话操作")).to_be_visible()
        await expect(page.get_by_role("button", name="侧边聊天", exact=True)).to_have_count(0)
        await page.keyboard.press("Escape")
        await activity.click()
        await expect(page.get_by_role("region", name="执行时间线与性能")).to_be_visible()
        await expect(page.get_by_role("button", name="从完整边界创建分支")).to_have_count(0)
        await activity.click()
        await page.get_by_role("button", name="返回所属任务", exact=True).click()
        await detail.get_by_role("button", name="来源对话", exact=True).click()
        await expect(page.get_by_text(final["answer"], exact=True)).to_be_visible()
        await expect(card.get_by_role("status")).to_have_text("已完成 · 2/2")
        await expect(page.get_by_role("button", name="从这里分支", exact=True)).to_be_visible()
        await manage.click()
        await expect(page.get_by_role("button", name="侧边聊天", exact=True)).to_be_visible()
        await page.keyboard.press("Escape")
        async with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/runs")) as submitted:
            await send(page, "你好")
        ordinary = await submitted.value
        assert "subagents" not in ordinary.request.post_data_json
        await expect(card).to_have_count(0)
        await expect(page.get_by_text(re.compile("^离线验收：你好"))).to_be_visible()


async def test_work_narrow_write_question_and_parent_stop(workbench_server):
    async with workbench(workbench_server, narrow=True) as (page, api):
        rid = await begin(page, review=False)
        await screenshot(page, "subagents-narrow-approval.png")
        await approve_batch(page)
        await assert_waiting(page)
        card = progress(page)
        first = (await api.get("/runs/" + rid)).json()["subagent_ticket"]
        pending = {p["id"] for w in first["workers"] for p in w["pending_requests"]}
        assert len(pending) == 2
        assert await card.locator(".approval-arguments").evaluate("el => el.scrollHeight > el.clientHeight")
        await screenshot(page, "subagents-narrow-waiting.png")
        await card.get_by_role("button", name="允许这一次", exact=True).click()
        await expect(card.locator(".approval-arguments")).to_have_count(0)
        await card.get_by_role("button", name=re.compile("^中文")).click()
        await card.get_by_role("button", name="确认回答").click()
        final = await wait_run(api, rid)
        assert final["status"] == "completed" and "已写入核验备注" in final["answer"] and "中文" in final["answer"]
        task = (await api.get("/tasks/" + first["id"])).json()
        files = [Path(w["cwd"]) / "checked.txt" for w in task["workers"]]
        assert [p.read_text(encoding="utf-8") for p in files if p.exists()] == ["Project K\n" + "请核对交付时间。\n" * 35]
        await expect(card.get_by_role("status")).to_have_text("已完成 · 2/2")
        await expect(page.get_by_role("button", name="停止", exact=True)).to_have_count(0)
        await screenshot(page, "subagents-narrow-result.png")

        rid = await begin(page, review=False)
        await approve_batch(page)
        await assert_waiting(page)
        second = (await api.get("/runs/" + rid)).json()["subagent_ticket"]
        assert second["id"] != first["id"]
        assert pending.isdisjoint({p["id"] for w in second["workers"] for p in w["pending_requests"]})
        await expect(card.get_by_role("textbox", name="补充回答")).to_have_value("")
        await page.get_by_role("button", name="停止", exact=True).click()
        stopped = await wait_run(api, rid)
        assert stopped["status"] == "cancelled" and not stopped.get("answer")
        await expect(card.get_by_role("status")).to_have_text("已取消 · 0/2", timeout=12000)
        await expect(card.locator(".pending-card")).to_have_count(0)
        await expect(page.locator(".run-result.cancelled")).to_be_visible()
        await expect(page.get_by_role("button", name="停止", exact=True)).to_have_count(0)
        for worker in (await api.get("/tasks/" + second["id"])).json()["workers"]:
            assert worker["state"] == "cancelled" and not worker["pending_requests"]
            assert not (Path(worker["cwd"]) / "checked.txt").exists()
        await screenshot(page, "subagents-narrow-cancelled.png")


async def test_child_denied_write_cannot_claim_success_or_cross_sessions(workbench_server):
    async with workbench(workbench_server) as (page, api):
        rid = await begin(page, review=False)
        await approve_batch(page)
        await assert_waiting(page)
        await page.get_by_role("button", name="开启新对话", exact=False).click()
        await expect(page.locator(".pending-card")).to_have_count(0)
        await expect(progress(page)).to_have_count(0)
        await page.get_by_role("button", name=WORK, exact=True).click()
        await assert_waiting(page)
        card = progress(page)
        await card.get_by_role("button", name="拒绝", exact=True).click()
        await expect(card.locator(".approval-arguments")).to_have_count(0)
        await card.get_by_role("button", name=re.compile("^中文")).click()
        await card.get_by_role("button", name="确认回答").click()
        final = await wait_run(api, rid)
        assert final["status"] == "failed" and "部分子任务未完成" in final["answer"], final.get("error")
        await expect(card.get_by_role("status")).to_have_text("执行失败 · 1/2")
        await expect(page.locator(".run-result.failed")).to_be_visible()
        assert not list(Path(workbench_server["cwd"]).rglob("checked.txt"))
        await screenshot(page, "subagents-denied.png")


async def test_subagent_mode_blocks_downgrade_and_deduplicates_lost_response(workbench_server):
    async with workbench(workbench_server, connection_fault=True) as (page, api):
        async def choose_review():
            await page.get_by_role("button", name="更多输入选项", exact=True).click()
            await page.get_by_role("button", name="子智能体", exact=True).click()
            await page.get_by_role("button", name="只读审查", exact=True).click()

        async def downgrade(route):
            response = await route.fetch()
            value = await response.json()
            value["capabilities"].remove("subagents_v1")
            await route.fulfill(response=response, json=value)

        await choose_review()
        await page.route("**/capabilities", downgrade)
        await send(page, REVIEW)
        await expect(page.locator(".subagent-unavailable")).to_be_visible()
        await expect(page.get_by_role("button", name="发送消息", exact=True)).to_be_disabled()
        await expect(page.get_by_role("textbox", name="输入消息")).to_have_value(REVIEW)
        for session in (await api.get("/sessions")).json()["sessions"]:
            assert not (await api.get("/sessions/" + session["id"])).json()["runs"]
        await page.get_by_role("button", name="取消本轮子智能体").click()
        await expect(page.get_by_role("button", name="发送消息", exact=True)).to_be_enabled()
        await page.unroute("**/capabilities", downgrade)
        await page.reload()
        await choose_review()
        sent = []

        async def lose_reply(route):
            sent.append(route.request.post_data_json)
            if len(sent) == 1:
                response = await route.fetch()
                assert response.status == 202
                await route.abort("failed")
            else:
                await route.continue_()

        await page.route("**/sessions/*/runs", lose_reply)
        await send(page, REVIEW)
        await expect(page.get_by_role("alert")).to_be_visible()
        await expect(page.get_by_role("button", name="取消本轮子智能体")).to_be_visible()
        await page.get_by_role("button", name="发送消息", exact=True).click()
        await expect(page.get_by_role("heading", name="批准此次分工吗？")).to_be_visible()
        assert len(sent) == 2 and sent[0] == sent[1] and sent[0]["subagents"] == "review"
        await page.get_by_role("button", name="拒绝", exact=True).click()
        await expect(page.locator(".run-result.failed")).to_be_visible()
        runs = []
        for session in (await api.get("/sessions")).json()["sessions"]:
            runs.extend((await api.get("/sessions/" + session["id"])).json()["runs"])
        assert len(runs) == 1 and runs[0]["status"] == "failed"
        assert (await api.get("/tasks")).json()["tickets"] == []
