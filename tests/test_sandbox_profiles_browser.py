"""Manage directory profiles using the packaged renderer and an offline Runtime."""
import pytest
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
)


@pytest.mark.browser
@pytest.mark.parametrize("width", [1440, 390])
async def test_profile_editor_add_validate_switch_reopen_and_delete(workbench_server, width):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            context, page, errors = await open_workbench(browser, workbench_server, width=width, height=900)
            await sidebar(page)
            dialog = await open_settings(page)
            panel = await tab(dialog, "工具权限")
            mode = panel.get_by_label("沙箱模式", exact=True)
            selector = panel.get_by_label("目录权限方案", exact=True)
            name = panel.get_by_label("方案名称", exact=True)
            writes = panel.get_by_label("读写目录", exact=True)
            deny = panel.get_by_label("禁止访问", exact=True)
            save = panel.get_by_role("button", name="保存工具权限", exact=True)

            async def submit():
                async with page.expect_response(lambda rsp: rsp.request.method == "PATCH"
                                                and rsp.url.endswith("/management")) as response:
                    await save.click()
                saved = await response.value
                assert saved.status == 200
                await expect(panel.get_by_role("status")).to_contain_text("工具权限已保存")
                return (await saved.json())["sandbox"]

            await expect(selector).to_have_value("")
            await selector.select_option("template/科研分析")
            await expect(writes).to_have_value("code\nresults")
            await expect(mode.locator("option[value=danger-full-access]")).to_have_js_property("disabled", True)
            await name.fill("实验分析")
            await deny.fill("private\nresults")
            await expect(panel.get_by_role("alert")).to_contain_text("同一目录")
            await expect(save).to_be_disabled()
            await deny.fill("private\nresults/closed\n")
            await writes.fill("code\nresults\n")
            await expect(save).to_be_enabled()
            await geometry(page, dialog)
            await screenshot(page, f"sandbox-directory-profile-{width}.png")
            async with client_for(workbench_server) as client:
                assert "profile" not in (await client.get("/management")).json()["sandbox"]
            saved = await submit()
            assert saved["profile"] == "实验分析"
            assert saved["profiles"]["实验分析"]["read_write"] == ["code", "results"]
            assert len(saved["profiles"]["实验分析"]["deny"]) == 2
            await selector.select_option("template/文档处理")
            await expect(writes).to_have_value("output")
            await mode.select_option("read-only")
            await expect(panel.get_by_text("当前模式为只读", exact=False)).to_be_visible()
            assert len((await submit())["profiles"]) == 2
            await tab(dialog, "Hooks")
            await tab(dialog, "工具权限")
            await expect(selector).to_have_value("named/文档处理")
            await selector.select_option("named/实验分析")
            await expect(writes).to_have_value("code\nresults")
            await panel.get_by_role("button", name="删除方案", exact=True).click()
            await panel.get_by_role("button", name="确认删除", exact=True).click()
            await expect(selector).to_have_value("")
            result = await submit()
            assert "profile" not in result and list(result["profiles"]) == ["文档处理"]
            await assert_basics(page)
            assert not errors, errors
            assert_transport(page)
            await context.close()
        finally:
            await browser.close()
