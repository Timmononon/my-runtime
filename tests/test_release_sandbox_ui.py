"""Joint coverage for turn sandbox ceilings, human review and supervised receipts."""
import re
from pathlib import Path

import httpx
import pytest
from playwright.async_api import expect
from test_subagent_api import TOKEN
from test_subagent_runtime import delegate, runtime
from test_subagent_workflows_browser import choose, submit
from test_subagents_browser import progress, workbench
from test_web_workbench import wait_run
from test_web_workbench import workbench_server as workbench_server  # noqa: PLC0414
from test_web_workbench_browser import open_settings, screenshot

from aster.api import create_app
from aster.domain import ModelTurn, ToolCall
from aster.engine import FakeModel
from aster.tools.files import build_file_tools

READ_ONLY = {"mode": "read-only", "network_access": False}
PROMPT = "测试子任务的写入限制"


@pytest.mark.browser
@pytest.mark.parametrize("mode", ["read-only", "workspace-write"])
async def test_sandbox_bound_to_edited_delegation_and_denied_child_result(workbench_server, mode):
    restricted = mode == "read-only"
    label = "只读" if restricted else "工作区写入"
    async with workbench(workbench_server, narrow=restricted) as (page, api):
        await choose(page, "分工执行")
        await page.get_by_role("button", name="配置本轮子智能体").click()
        options = page.get_by_role("dialog", name="本轮子智能体")
        await options.get_by_role("combobox", name="本轮沙箱上限").select_option(mode)
        await options.get_by_role("checkbox", name=re.compile("先编辑分工")).check()
        await options.get_by_role("button", name="应用到本轮").click()
        rid, submitted = await submit(page, PROMPT)
        assert submitted["sandbox_mode"] == mode and submitted["subagents"] == "work"
        assert submitted["subagent_options"] == {"edit_plan": True}
        run = await wait_run(api, rid, status="waiting_approval")
        ceiling = {"mode": mode, "network_access": False}
        assert run["subagent_sandbox"] == ceiling and not run["subagent_ticket"]
        scope = f"子任务沙箱上限 · {label} · 禁止命令联网"
        await expect(page.locator(".pending-card .sandbox-approval")).to_contain_text(scope)
        await page.get_by_role("button", name="编辑分工").click()
        edit = page.get_by_role("dialog", name="编辑分工")
        await expect(edit.get_by_role("note")).to_contain_text(scope)
        await edit.get_by_label("任务名称").fill("核对写入结果")
        if restricted:
            await edit.get_by_text("文件要求与附件").click()
            output = edit.get_by_label("交付文件")
            await output.fill("scope-probe.txt")
            await edit.get_by_role("button", name="核对分工").click()
            await expect(edit.get_by_role("alert")).to_contain_text("本轮沙箱只读")
            assert (await api.get("/tasks")).json()["tickets"] == []
            await screenshot(page, "sandbox-worker-edit-blocked.png")
            await output.fill("")
        await edit.get_by_role("button", name="核对分工").click()
        confirm = page.get_by_role("dialog", name="核对修改后的分工")
        await expect(confirm.get_by_role("note")).to_contain_text(scope)
        await expect(confirm).to_contain_text("核对写入结果")
        await screenshot(page, f"sandbox-worker-confirm-{mode}.png")
        await confirm.get_by_role("button", name="批准修改后的分工").click()
        card = progress(page)
        if not restricted:
            await expect(card.locator(".sandbox-approval")).to_contain_text("工作区写入 · 禁止命令联网")
            await card.get_by_role("button", name="拒绝", exact=True).click()
        final = await wait_run(api, rid)
        assert final["status"] == "failed", final
        assert "误报样例" not in (final["answer"] or "")
        await expect(card.get_by_role("status")).to_have_text("执行失败 · 0/1")
        await expect(card.get_by_role("button", name="允许这一次")).to_have_count(0)
        await card.get_by_text(re.compile("^结果与用量")).click()
        await expect(card).to_contain_text(f"{label} · 禁止命令联网")
        await expect(page.get_by_text(re.compile("误报样例"))).to_have_count(0)
        item, = (await api.get(f"/runs/{rid}/subagents")).json()["workers"]
        assert item["sandbox"] == ceiling and item["role"] == "worker"
        assert item["state"] == "failed" and not item["answer"] and not item["artifacts"]
        assert any(row["tool"] == "file_write" and row["status"] == "error"
                   for row in item["evidence"]["records"])
        assert not list(Path(workbench_server["cwd"]).rglob("scope-probe.txt"))
        await screenshot(page, f"sandbox-worker-denied-{mode}.png")

        # The raw worker answer is still inspectable but not represented as a verified result.
        await card.get_by_role("button", name="工作对话").click()
        summary = page.get_by_text("子任务未完成，查看未经核验的原始回答", exact=True)
        await expect(summary).to_be_visible()
        claim = page.get_by_text(re.compile("误报样例"))
        await expect(claim).to_be_hidden()
        await expect(page.get_by_role("button", name="复制回答")).to_have_count(0)
        await summary.click()
        await expect(claim).to_be_visible()
        await page.get_by_role("button", name="返回来源对话").click()
        await expect(card).to_be_visible()
        _, ordinary = await submit(page, "你好")
        assert not {"sandbox_mode", "subagents", "subagent_options"} & ordinary.keys()


@pytest.mark.browser
async def test_global_readonly_cannot_be_raised_by_turn_controls(workbench_server):
    async with workbench(workbench_server) as (page, api):
        dialog = await open_settings(page)
        await dialog.get_by_role("tab", name="工具权限").click()
        await dialog.get_by_role("combobox", name="沙箱模式").select_option("read-only")
        await dialog.get_by_role("button", name="保存工具权限").click()
        await expect(dialog.get_by_role("status")).to_contain_text("工具权限已保存")
        await page.keyboard.press("Escape")
        await choose(page, "分工执行")
        await page.get_by_role("button", name="配置本轮子智能体").click()
        options = page.get_by_role("dialog", name="本轮子智能体")
        control = options.get_by_role("combobox", name="本轮沙箱上限")
        await expect(control.locator('option[value="workspace-write"]')).to_have_js_property("disabled", True)
        await control.press("End")
        await expect(control).to_have_value("read-only")
        await control.press("Home")
        await expect(control).to_have_value("")
        await expect(control.locator('option[value="danger-full-access"]')).to_have_count(0)
        await options.get_by_role("button", name="应用到本轮").click()
        rid, body = await submit(page, PROMPT)
        assert "sandbox_mode" not in body
        run = await wait_run(api, rid, status="waiting_approval")
        assert run["subagent_sandbox"] == READ_ONLY
        await page.reload()
        await page.locator(".recent-item").first.click()
        await expect(page.locator(".pending-card .sandbox-approval")).to_contain_text("只读 · 禁止命令联网")
        await page.get_by_role("button", name="拒绝", exact=True).click()
        final = await wait_run(api, rid)
        assert final["status"] == "failed" and final["subagent_ticket"] is None
        assert (await api.get("/tasks")).json()["tickets"] == []


async def test_reopened_runtime_projects_captured_restrictions_without_model_calls(tmp_path):
    parent = FakeModel([delegate("Read", role="worker"), ModelTurn("Done")])
    child = FakeModel([ModelTurn(tool_calls=[ToolCall("check", "file_read", {"path": str(tmp_path / "in.txt")})]),
                       ModelTurn("Checked")])
    (tmp_path / "in.txt").write_text("fixture", encoding="utf-8")
    async with runtime(tmp_path, lambda s: child if s.get("_local_task") else parent, tools=build_file_tools()) as c:
        sid = c.create_session(tmp_path)["id"]
        rid = (await c.submit(sid, "Confirm", subagents="work", sandbox_mode="read-only"))["id"]
        assert (await c.wait(rid, timeout=10)).status == "completed"
    calls = []
    async with runtime(tmp_path, lambda s: calls.append(s), tools=build_file_tools()) as c:
        c.prepare_foreground_supervision()
        app = create_app(c, token=TOKEN, manage_lifecycle=False)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost",
                                    headers={"Authorization": "Bearer " + TOKEN}) as api:
            assert (await api.get("/management")).json()["sandbox"]["mode"] == "workspace-write"
            assert (await api.get(f"/runs/{rid}")).json()["subagent_sandbox"] == READ_ONLY
            worker, = (await api.get(f"/runs/{rid}/subagents")).json()["workers"]
            assert worker["sandbox"] == READ_ONLY and worker["state"] == "completed"
            assert not worker["can_cancel"] and not worker["can_steer"] and not calls
