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
                await page.get_by_role("button", name="offline-alternative", exact=True).click()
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
