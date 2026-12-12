"""Offline supervision against the real renderer, run ledger and file tools."""
import re
from pathlib import Path

import pytest
from playwright.async_api import expect
from test_subagents_browser import REVIEW, approve_batch, assert_waiting, begin, progress, workbench
from test_web_workbench import wait_run
from test_web_workbench import workbench_server as workbench_server  # noqa: PLC0414
from test_web_workbench_browser import open_settings, screenshot, send

pytestmark = pytest.mark.browser


def records(server):
    for name, hours in (("A.txt", 11), ("B.txt", 14)):
        (Path(server["cwd"]) / name).write_text(f"Project K: {hours} hours\n", encoding="utf-8")


async def choose(page, mode):
    for label in ("更多输入选项", "子智能体", mode):
        await page.get_by_role("button", name=label, exact=True).click()


async def submit(page, text):
    async with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/runs")) as submitted:
        await send(page, text)
    response = await submitted.value
    assert response.status == 202, await response.text()
    return (await response.json())["id"], response.request.post_data_json


async def test_auto_peer_note_and_approved_additional_batch(workbench_server):
    records(workbench_server)
    async with workbench(workbench_server) as (page, api):
        await choose(page, "自动判断")
        rid, _ = await submit(page, REVIEW + "并补查")
        await expect(page.get_by_role("region", name="本轮分工")).to_contain_text("执行")
        await approve_batch(page)
        card = progress(page)
        await expect(card.locator(".approval-arguments")).to_contain_text("建议补查记录 B。")
        await expect(card.get_by_role("heading", name="选择报告语言")).to_be_visible()
        await card.get_by_role("button", name="允许这一次", exact=True).click()
        await card.locator(".subagent-peer-log summary").click()
        await expect(card.get_by_label("同级消息发送记录")).to_contain_text("建议补查记录 B。")
        await card.get_by_role("button", name=re.compile("^中文")).click()
        await card.get_by_role("button", name="确认回答").click()
        await expect(page.get_by_role("heading", name="批准第 2 批分工吗？")).to_be_visible()
        prior = await wait_run(api, rid, status="waiting_approval")
        ticket = prior["subagent_ticket"]
        assert ticket["batch_count"] == 1 and len(ticket["workers"]) == 2
        assert len(ticket["peer_messages"]) == 1
        await page.get_by_role("button", name="允许这一次", exact=True).click()
        final = await wait_run(api, rid)
        assert final["status"] == "completed" and "14 小时" in final["answer"], final.get("error")
        assert final["subagent_ticket"]["id"] == ticket["id"]
        await expect(card.get_by_role("status")).to_have_text("已完成 · 3/3")
        await expect(card.locator(".subagent-row").last).to_contain_text("第 2 批")
        await card.get_by_role("button", name="查看任务详情").click()
        detail = page.get_by_role("region", name="任务详情")
        await detail.locator(".subagent-peer-log summary").click()
        await expect(detail.get_by_label("同级消息发送记录")).to_contain_text("建议补查记录 B。")
        await expect(detail).to_contain_text("共 2 批")
        await screenshot(page, "subagent-peer-batches.png")


async def test_history_receipts_session_return_and_targeted_followup(workbench_server):
    records(workbench_server)
    async with workbench(workbench_server) as (page, api):
        rid = await begin(page, review=True)
        await approve_batch(page)
        first = await wait_run(api, rid)
        target = next(w for w in first["subagent_ticket"]["workers"] if w["title"] == "记录 A")
        await expect(progress(page).get_by_role("status")).to_have_text("已完成 · 2/2")
        await expect(page.get_by_role("button", name="停止", exact=True)).to_have_count(0)
        await choose(page, "自动判断")
        ordinary_id, posted = await submit(page, "你好")
        assert posted["subagents"] == "auto"
        ordinary = await wait_run(api, ordinary_id)
        assert ordinary["subagent_ticket"] is None and ordinary["status"] == "completed"
        await expect(page.get_by_text(re.compile("^离线验收：你好"))).to_be_visible()
        group = page.locator("details.subagent-session-group")
        await expect(group.locator("summary")).to_contain_text("子智能体 · 2")
        await group.locator("summary").press("Enter")
        await expect(group.get_by_role("button", name=re.compile("记录 A")).first).to_be_visible()
        history = page.get_by_role("region", name="历史分工结果")
        await expect(history).to_have_count(0)
        async with page.expect_response(lambda r: r.url.endswith(f"/runs/{rid}/subagents")):
            await page.locator(".subagent-history summary").press("Enter")
        row = history.locator("li").filter(has_text="记录 A").first
        await expect(history.get_by_role("button", name=re.compile("停止子任务|允许这一次|补充子任务"))).to_have_count(0)
        await row.get_by_text(re.compile("^结果与用量")).click()
        await row.get_by_text(re.compile("^执行证据")).click()
        await expect(row).to_contain_text("摘录从第 1 行开始")
        await expect(row).to_contain_text("Project K: 11 hours")
        await expect(row).to_contain_text("SHA-256")
        await screenshot(page, "subagents-history-evidence.png")
        await row.get_by_role("button", name="工作对话").click()
        await page.get_by_role("button", name="返回来源对话").click()
        await expect(history).to_be_in_viewport()
        await row.get_by_role("button", name="只补查这项").click()
        await expect(page.get_by_role("button", name="配置本轮子智能体")).to_contain_text("只读补查 · 记录 A")
        follow_id, body = await submit(page, "补查 Project K 的首份交付记录")
        assert body["subagents"] == "review"
        assert body["subagent_options"] == {"followup": {"run_id": rid, "worker_id": target["id"]}}
        await expect(page.get_by_role("region", name="本轮分工").get_by_role("listitem")).to_have_count(1)
        await page.get_by_role("button", name="允许这一次", exact=True).click()
        final = await wait_run(api, follow_id)
        assert final["status"] == "completed" and "只补查了一份" in final["answer"]
        worker, = final["subagent_ticket"]["workers"]
        assert worker["session_id"] != target["session_id"] and worker["role"] == "reader"
        await expect(progress(page).get_by_role("status")).to_have_text("已完成 · 1/1")


async def test_auto_approval_edit_role_verification_and_selected_attachment(workbench_server):
    records(workbench_server)
    async with workbench(workbench_server) as (page, api):
        settings = await open_settings(page)
        await settings.get_by_role("tab", name="子智能体角色").click()
        await settings.get_by_role("button", name="新增角色").click()
        for label, text in [("角色标识", "time_audit"), ("角色名称", "时间核验"),
                            ("角色描述", "核查交付时间"), ("工作指令", "根据原始记录核查时间并注明出处。")]:
            await settings.get_by_label(label).fill(text)
        await settings.get_by_role("combobox", name=re.compile("^模型")).select_option("deepseek-flash")
        await settings.get_by_role("combobox", name="推理强度").select_option("low")
        await settings.get_by_role("button", name="保存角色").click()
        await expect(settings.get_by_text("已保存角色，后续新任务可选择。")).to_be_visible()
        await screenshot(page, "subagents-roles.png")
        await page.keyboard.press("Escape")
        await page.locator('input[type="file"]').set_input_files([
            {"name": "shared.txt", "mimeType": "text/plain", "buffer": b"test grant"},
            {"name": "private.txt", "mimeType": "text/plain", "buffer": b"private"},
        ])
        await expect(page.locator(".draft-attachments")).to_contain_text("private.txt")
        await choose(page, "自动判断")
        await page.get_by_role("button", name="配置本轮子智能体").click()
        options = page.get_by_role("dialog", name="本轮子智能体")
        await options.get_by_text(re.compile("^可用角色")).click()
        for name in ["先编辑分工", "独立复核", "时间核验", "shared.txt"]:
            await options.get_by_role("checkbox", name=re.compile(name)).check()
        await expect(options.get_by_role("checkbox", name=re.compile("执行")).first).to_be_visible()
        await screenshot(page, "subagents-turn-options.png")
        await options.get_by_role("button", name="应用到本轮").click()
        rid, submitted = await submit(page, REVIEW)
        shared, = submitted["subagent_options"]["share_attachments"]
        assert submitted["subagent_options"] == {"profiles": ["time_audit"], "verify": True,
                                                 "edit_plan": True, "share_attachments": [shared]}
        pending = await wait_run(api, rid, status="waiting_approval")
        assert pending["subagent_choices"]["attachments"] == [{"attachment_id": shared, "filename": "shared.txt"}]
        assert [p["id"] for p in pending["subagent_choices"]["profiles"]] == ["time_audit"]
        await page.get_by_role("button", name="编辑分工").click()
        edit = page.get_by_role("dialog", name="编辑分工")
        next_button = edit.get_by_role("button", name="核对分工")
        await expect(next_button).to_be_in_viewport()
        await screenshot(page, "subagents-edit-initial.png")
        first = edit.get_by_role("group", name="子任务 1")
        await first.get_by_label("任务名称").fill("核验首份")
        await first.get_by_label("预算权重").fill("2")
        await first.get_by_label("已授权角色").select_option("time_audit")
        await first.get_by_text("文件要求与附件").click()
        await first.get_by_label("必查文件").fill("A.txt")
        await first.get_by_role("checkbox", name="shared.txt").check()
        await first.get_by_role("button", name="列为必查").click()
        await expect(first.get_by_label("必查文件")).to_have_value("A.txt\n" + shared)
        await first.get_by_role("button", name="取消必查").click()
        await expect(first.get_by_text("private.txt")).to_have_count(0)
        await expect(next_button).to_be_in_viewport()
        await screenshot(page, "subagents-edit.png")
        last = edit.get_by_role("button", name="增加子任务")
        await last.scroll_into_view_if_needed()
        assert await edit.evaluate("""dialog => {
            const scroll = dialog.querySelector('.supervision-edit-fields');
            const action = dialog.querySelector('.modal-actions');
            return scroll.scrollTop > 0 && scroll.getBoundingClientRect().bottom <= action.getBoundingClientRect().top + 1;
        }""")
        await expect(last).to_be_in_viewport()
        await next_button.click()
        confirm = page.get_by_role("dialog", name="核对修改后的分工")
        await expect(confirm).to_contain_text("角色 · 时间核验")
        await expect(confirm).to_contain_text("共享附件 · shared.txt")
        await expect(confirm).to_contain_text("独立复核")
        assert (await api.get("/tasks")).json()["tickets"] == []
        async with page.expect_response(lambda r: r.url.endswith("/decision")) as approval:
            await confirm.get_by_role("button", name="批准修改后的分工").click()
        response = await approval.value
        assert response.status == 200, await response.text()
        edited = response.request.post_data_json["subagent_plan"]["workers"][0]
        assert edited["attachments"] == [shared] and edited["required_reads"] == ["A.txt"]
        final = await wait_run(api, rid)
        assert final["status"] == "completed" and "独立核查" in final["answer"], final.get("error")
        detail = (await api.get(f"/runs/{rid}/subagents")).json()
        first, second, verifier = detail["workers"]
        assert first["title"] == "核验首份" and first["weight"] == 2 and first["profile"] == "time_audit"
        assert first["profile_name"] == "时间核验"
        assert first["model"] == "deepseek-flash" and first["reasoning_effort"] == "low"
        assert second["reasoning_effort"] == verifier["reasoning_effort"] == "high"
        assert first["shared_files"] == ["shared.txt"] and first["required_reads"] == ["A.txt"]
        assert second["shared_files"] == verifier["shared_files"] == []
        assert not second["profile"] and verifier["is_verifier"] and verifier["role"] == "reader"
        await expect(progress(page).get_by_role("status")).to_have_text("已完成 · 3/3")
        await expect(progress(page).locator(".subagent-row").last).to_contain_text("只读独立复核")
        await expect(page.get_by_role("button", name="停止", exact=True)).to_have_count(0)
        await expect(page.get_by_text(final["answer"], exact=True)).to_have_count(1)
        await screenshot(page, "subagents-verified.png")


async def test_narrow_single_cancel_and_steer_preserve_sibling(workbench_server):
    async with workbench(workbench_server, narrow=True) as (page, api):
        rid = await begin(page, review=False)
        await page.get_by_role("button", name="编辑分工").click()
        edit = page.get_by_role("dialog", name="编辑分工")
        await expect(edit.get_by_role("button", name="核对分工")).to_be_in_viewport()
        await edit.get_by_role("button", name="增加子任务").click()
        await expect(edit.get_by_role("group", name="子任务 3")).to_have_count(1)
        await edit.get_by_role("button", name="移除子任务 3").click()
        await expect(edit.get_by_role("group", name="子任务 3")).to_have_count(0)
        await expect(edit.get_by_role("button", name="核对分工")).to_be_in_viewport()
        await screenshot(page, "subagents-edit-narrow.png")
        await edit.get_by_role("button", name="取消").click()
        await approve_batch(page)
        await assert_waiting(page)
        card = progress(page)
        await card.get_by_role("button", name="补充子任务 语言确认").click()
        dialog = page.get_by_role("dialog", name="单项补充")
        await dialog.get_by_role("textbox").fill("请改为采用中文。")
        async with page.expect_response(lambda r: r.url.endswith("/steer")) as steered:
            await dialog.get_by_role("button", name="发送补充").click()
        sent = await steered.value
        assert sent.status == 200, await sent.text()
        await expect(dialog).to_have_count(0)
        await expect(card.get_by_role("status")).to_contain_text("1/2")
        await card.get_by_role("button", name="停止子任务 交付记录").click()
        await screenshot(page, "subagents-narrow-stop-one.png")
        dialog = page.get_by_role("dialog", name="停止这个子任务")
        async with page.expect_response(lambda r: r.url.endswith("/cancel")) as stopped:
            await dialog.get_by_role("button", name="确认停止").click()
        accepted = await stopped.value
        assert accepted.status == 200, await accepted.text()
        await expect(card.locator(".approval-arguments")).to_have_count(0)
        await expect(card.get_by_role("button", name="确认回答")).to_have_count(0)
        final = await wait_run(api, rid)
        assert "已写入核验备注" not in (final["answer"] or "")
        detail = (await api.get(f"/runs/{rid}/subagents")).json()
        writer, reader = detail["workers"]
        assert writer["state"] == "cancelled" and not writer["answer"]
        assert reader["state"] == "completed" and "中文" in reader["answer"]
        await expect(card.get_by_role("status")).to_contain_text("1/2")
        await expect(page.get_by_role("button", name="停止", exact=True)).to_have_count(0)
        await expect(card.get_by_text("已请求停止，等待操作结束。")).to_have_count(0)
        await screenshot(page, "subagents-narrow-partial.png")


async def test_child_registered_artifact_download(workbench_server):
    async with workbench(workbench_server) as (page, api):
        await choose(page, "分工执行")
        rid, _ = await submit(page, "为 Project K 生成验收报告")
        await page.get_by_role("button", name="允许这一次", exact=True).click()
        card = progress(page)
        await card.get_by_role("button", name="允许这一次", exact=True).click()
        final = await wait_run(api, rid)
        assert final["status"] == "completed" and "已生成核验报告" in final["answer"]
        await card.get_by_text(re.compile("^结果与用量")).click()
        async with page.expect_download() as finished:
            await card.get_by_role("button", name=re.compile("下载.*workbench-report")).click()
        delivery = await finished.value
        assert b"ASTER WORKBENCH VERIFIED" in (await delivery.path()).read_bytes()


async def test_narrow_unknown_effect_manual_evidence_only(workbench_server):
    (Path(workbench_server["cwd"]) / ".qa-unknown").touch()
    async with workbench(workbench_server, narrow=True) as (page, api):
        await choose(page, "分工执行")
        rid, _ = await submit(page, "测试 Project K 未知更新")
        await page.get_by_role("button", name="允许这一次", exact=True).click()
        card = progress(page)
        await card.get_by_role("button", name="允许这一次", exact=True).click()
        run = await wait_run(api, rid, status="needs_reconciliation")
        child, = run["subagent_ticket"]["workers"]
        await expect(page.get_by_role("button", name="发送消息", exact=True)).to_be_disabled()
        await expect(card.get_by_role("button", name="继续执行")).to_have_count(0)
        await card.get_by_role("button", name=re.compile("核验结果.*qa_uncertain_update")).click()
        dialog = page.get_by_role("dialog", name="登记操作核验结果")
        confirm = dialog.get_by_role("button", name="确认登记")
        await expect(confirm).to_be_disabled()
        await dialog.get_by_role("combobox").select_option("failed")
        await dialog.get_by_role("textbox", name="实际结果", exact=True).fill("确认无修改")
        await expect(confirm).to_be_disabled()
        await dialog.get_by_label("核验证据").fill("离线核对过原始文件，记录无变化。")
        await screenshot(page, "subagents-narrow-reconcile.png")
        async with page.expect_response(lambda r: r.url.endswith("/reconcile")) as result:
            await confirm.click()
        response = await result.value
        assert response.status == 200 and response.request.post_data_json["is_error"] is True
        assert response.request.post_data_json["supervision"] == {
            "parent_run_id": rid, "worker_id": child["id"], "run_id": child["run_id"]}
        await expect(dialog).to_have_count(0)
        # A missing acknowledgement stops the batch. Reconciliation records
        # the observed outcome without restarting the interrupted worker.
        await expect(card.get_by_role("status")).to_have_text("已取消 · 0/1")
        await expect(card.locator(".subagent-row")).to_contain_text("执行失败")
        await expect(card.get_by_role("button", name=re.compile("核验结果"))).to_have_count(0)
        await card.get_by_text(re.compile("^结果与用量")).click()
        await expect(card).to_contain_text("操作结果已核验，子任务未完成")
        child_run = (await api.get("/runs/" + child["run_id"])).json()
        receipt, = child_run["tool_executions"]
        assert receipt["id"] == (await response.json())["execution_id"] and receipt["state"] == "committed"
        assert not (await api.get(f"/runs/{rid}")).json()["requires_reconciliation"]
        await screenshot(page, "subagents-narrow-reconciled.png")
