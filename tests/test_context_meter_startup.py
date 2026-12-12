"""Exercise the real blank composer during delayed Runtime management setup."""
import asyncio

import pytest
from playwright.async_api import expect
from test_subagents_browser import workbench
from test_web_context_meter_browser import open_saved
from test_web_workbench import workbench_server as workbench_server  # noqa: PLC0414


@pytest.mark.browser
@pytest.mark.parametrize("switch", [False, True], ids=["keep-open", "pick-model"])
async def test_context_meter_during_initial_management_read(workbench_server, switch):
    async with workbench(workbench_server) as (page, api):
        model = page.get_by_role("button", name="选择模型", exact=True)
        await expect(model).to_contain_text("deepseek-flash")
        created = await api.post("/providers", json={
            "name": "Offline option", "protocol": "openai_chat", "base_url": "https://fixture.example/v1",
            "models": [{"id": "offline-alternative"}], "api_key": "synthetic-fixture-only"})
        assert created.status_code == 201
        session = (await api.post("/sessions", json={"cwd": workbench_server["cwd"], "title": "已存空白会话"})).json()
        delayed, resume = asyncio.Event(), asyncio.Event()

        async def hold_management(route):
            response = await route.fetch()
            delayed.set()
            await resume.wait()
            await route.fulfill(response=response)

        await page.route("**/management", hold_management)
        try:
            await page.reload(wait_until="domcontentloaded")
            await asyncio.wait_for(delayed.wait(), 10)
            meter = page.get_by_role("button", name="上下文使用情况，暂无完整统计", exact=True)
            panel = page.get_by_role("dialog", name="上下文已用", exact=True)
            await meter.click()
            await expect(panel).to_contain_text("暂无完整统计")
            if switch:
                await model.click()
                await expect(panel).to_have_count(0)
                alternative = page.get_by_role("button", name="offline-alternative", exact=True)
                await alternative.hover()
                await alternative.click()
                await expect(model).to_contain_text("offline-alternative")
                await expect(panel).to_have_count(0)
                await meter.click()
                await expect(panel).to_be_visible()
            # The projects read starts only after management has settled.
            async with page.expect_response(lambda r: r.url.endswith("/workbench/projects")):
                resume.set()
            await expect(model).to_contain_text("offline-alternative" if switch else "deepseek-flash")
            await expect(panel).to_contain_text("暂无完整统计")
            await expect(meter).to_have_attribute("aria-expanded", "true")
            await open_saved(page, session["title"])
            await expect(panel).to_have_count(0)
            await expect(model).to_contain_text("deepseek-flash")
            assert (await api.get(f"/sessions/{session['id']}")).json()["runs"] == []
        finally:
            resume.set()
            await page.unroute("**/management", hold_management)


@pytest.mark.browser
@pytest.mark.parametrize("width", [1440, 390])
async def test_meter_and_composer_menus_switch_without_overlapping(workbench_server, width):
    async with workbench(workbench_server, narrow=width == 390) as (page, api):
        assert page.viewport_size["width"] == width
        meter = page.get_by_role("button", name="上下文使用情况，暂无完整统计", exact=True)
        panel = page.get_by_role("dialog", name="上下文已用", exact=True)
        await expect(page.locator(".model-picker")).to_contain_text("deepseek-flash")
        for name, title, choice in (("选择模型", "模型选择", "deepseek-flash"),
                                    ("选择推理强度", "推理强度选择", "低"),
                                    ("更多输入选项", "输入选项", "子智能体")):
            trigger = page.get_by_role("button", name=name, exact=True)
            menu = page.get_by_role("dialog", name=title, exact=True)
            await meter.click()
            await expect(panel).to_be_visible()
            await trigger.hover()
            await trigger.click()
            # The previous popup must be gone before the user picks anything.
            await expect(panel).to_have_count(0)
            option = menu.get_by_role("button", name=choice, exact=True)
            await option.hover()
            await option.click()
            await expect(menu).to_have_count(0)
            if choice == "子智能体":
                previous = page.get_by_role("dialog", name="子智能体模式", exact=True)
                await previous.get_by_role("button", name="只读审查", exact=True).hover()
            else:
                await trigger.click()
                previous = menu
            await expect(previous).to_be_visible()
            await meter.hover()
            await meter.click()
            await expect(previous).to_have_count(0)
            await expect(panel).to_be_visible()

            # A keyboard user can move directly from the meter to the next
            # trigger. Escape still restores the matching trigger's focus.
            await trigger.press("Enter")
            await expect(panel).to_have_count(0)
            await expect(menu).to_be_visible()
            await expect(menu.get_by_role("button").first).to_be_focused()
            await page.keyboard.press("Escape")
            await expect(menu).to_have_count(0)
            await expect(trigger).to_be_focused()
        assert (await api.get("/sessions")).json()["sessions"] == []
