"""Real Chromium with the built desktop renderer and a temporary offline Runtime."""
from pathlib import Path

import pytest
import yaml
from playwright.async_api import async_playwright, expect
from test_web_audit_browser import geometry, sidebar, tab
from test_web_workbench import client_for
from test_web_workbench import workbench_server as workbench_server  # noqa: PLC0414 - fixture re-export
from test_web_workbench_browser import (
    assert_basics,
    assert_transport,
    open_settings,
    open_workbench,
    screenshot,
    send,
)


@pytest.mark.browser
@pytest.mark.parametrize("width", [1440, 390])
async def test_command_sandbox_form_confirms_exact_transition_and_persists_only_after_save(workbench_server, width):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            context, page, errors = await open_workbench(browser, workbench_server, width=width, height=900)
            await sidebar(page)
            dialog = await open_settings(page)
            panel = await tab(dialog, "工具权限")
            choice = panel.get_by_role("combobox", name="沙箱模式", exact=True)
            network = panel.get_by_label("允许命令出站联网", exact=True)
            confirmation = panel.get_by_label("我了解风险，确认启用完全访问", exact=True)
            save = panel.get_by_role("button", name="保存工具权限", exact=True)

            async def commit():
                async with page.expect_response(lambda response: response.request.method == "PATCH"
                                                and response.url.endswith("/management")) as changed:
                    await save.click()
                response = await changed.value
                assert response.status == 200
                await expect(panel.get_by_role("status")).to_contain_text("工具权限已保存")
                return response.request.post_data_json

            await expect(choice).to_have_value("workspace-write")
            await expect(network).not_to_be_checked()
            await expect(panel.locator(".sandbox-check")).to_contain_text("MXC 1.2.0")
            await expect(panel.get_by_role("region", name="命令沙箱")).to_contain_text("入站连接")
            await expect(panel.get_by_role("region", name="命令沙箱")).to_contain_text("连接本机服务")
            await expect(panel.get_by_role("region", name="命令沙箱")).to_contain_text("必要的诊断数据")
            await geometry(page, dialog)
            await screenshot(page, f"sandbox-settings-{width}.png")
            await choice.select_option("danger-full-access")
            await expect(network).to_be_checked()
            await expect(network).to_be_disabled()
            await expect(confirmation).not_to_be_checked()
            await expect(save).to_be_disabled()
            await expect(save).to_be_in_viewport()
            await expect(panel.locator(".sandbox-saved")).to_contain_text("修改未保存。当前配置为工作区写入")
            await confirmation.check()
            await expect(save).to_be_enabled()
            await choice.select_option("read-only")
            await expect(network).not_to_be_checked()
            await choice.select_option("danger-full-access")
            await expect(confirmation).not_to_be_checked()
            await confirmation.check()
            await tab(dialog, "Hooks")
            await tab(dialog, "工具权限")
            await expect(choice).to_have_value("workspace-write")
            await choice.select_option("danger-full-access")
            await expect(confirmation).not_to_be_checked()
            await expect(save).to_be_disabled()
            await geometry(page, dialog)
            await screenshot(page, f"sandbox-confirm-{width}.png")
            await confirmation.check()
            body = await commit()
            assert body["confirm_full_access"] is True
            assert body["sandbox"] == {"mode": "danger-full-access", "network_access": True}
            await expect(confirmation).to_have_count(0)
            await panel.get_by_label("每次询问", exact=True).fill("file_write")
            body = await commit()
            assert "confirm_full_access" not in body and "sandbox" not in body
            await choice.select_option("read-only")
            await network.check()
            body = await commit()
            assert body["sandbox"] == {"mode": "read-only", "network_access": True}
            assert "confirm_full_access" not in body
            async with client_for(workbench_server) as client:
                state = (await client.get("/management")).json()
                assert state["sandbox"] == body["sandbox"]
                assert state["permissions"]["ask_tools"] == ["file_write"]
                assert not (await client.get("/sessions")).json()["sessions"]
            disk = yaml.safe_load((Path(workbench_server["data_dir"]) / "config.yaml").read_text(encoding="utf-8"))
            assert disk["sandbox"] == body["sandbox"] and "confirm_full_access" not in disk
            await assert_basics(page)
            assert not errors, errors
            assert_transport(page)
            await context.close()
        finally:
            await browser.close()


@pytest.mark.browser
async def test_sandbox_scope_on_approval_is_the_pending_runtime_snapshot(workbench_server):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            context, page, errors = await open_workbench(browser, workbench_server)
            await send(page, "测试审批")
            scope = page.locator(".pending-card .sandbox-approval")
            await expect(scope).to_contain_text("工作区写入 · 禁止命令联网")
            async with client_for(workbench_server) as api:
                before = (await api.get("/management")).json()
                response = await api.patch("/management", json={
                    "expected_revision": before["revision"], "sandbox": {"mode": "read-only"}})
                assert response.status_code == 200
            await page.reload()
            await page.locator(".recent-item").first.click()
            await expect(scope).to_contain_text("工作区写入 · 禁止命令联网")
            await page.get_by_role("button", name="允许这一次", exact=True).click()
            await expect(page.get_by_text("离线验收：写入没有获准，未创建交付物。", exact=True)).to_be_visible()
            assert not list(Path(workbench_server["cwd"]).glob("workbench-report-*.html"))
            assert not errors, errors
            assert_transport(page)
            await context.close()
        finally:
            await browser.close()
