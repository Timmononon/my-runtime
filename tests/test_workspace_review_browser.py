"""Review real isolated copies and restore a selection in the production renderer."""

from pathlib import Path

import pytest
from playwright.async_api import expect
from test_subagent_workflows_browser import choose, submit
from test_subagents_browser import progress, workbench
from test_web_audit_browser import sidebar
from test_web_workbench import wait_run
from test_web_workbench import workbench_server as workbench_server  # noqa: PLC0414
from test_web_workbench_browser import screenshot

pytestmark = pytest.mark.browser


async def write_selection(page, dialog, action, run_id):
    verb = "应用" if action == "apply" else "恢复"
    await dialog.get_by_role("button", name=verb + "所选", exact=True).click()
    confirmation = dialog.get_by_role("region", name="核对文件")
    await expect(confirmation).to_contain_text("summary.md")
    await expect(confirmation).not_to_contain_text("report.csv")
    async with page.expect_response(lambda r: r.request.method == "POST"
                                    and r.url.endswith(f"/runs/{run_id}/changes/{action}")) as request:
        await dialog.get_by_role("button", name="确认" + verb, exact=True).click()
    response = await request.value
    body = response.request.post_data_json
    assert response.status == 200 and body["revision"] and len(body["change_ids"]) == 1
    assert set(body) == {"revision", "change_ids"}
    await expect(dialog.get_by_role("status").filter(has_text="已" + verb)).to_contain_text("1 个文件")


@pytest.mark.parametrize("narrow", [False, True])
async def test_apply_one_isolated_proposal_and_restore_after_reload(workbench_server, narrow):
    root = Path(workbench_server["cwd"])
    source, addition = root / "summary.md", root / "report.csv"
    original = "本周进度\n文档审核中\n".encode()
    source.write_bytes(original)
    async with workbench(workbench_server, narrow=narrow) as (page, api):
        await choose(page, "分工执行")
        await page.get_by_role("button", name="配置本轮子智能体").click()
        options = page.get_by_role("dialog", name="本轮子智能体")
        strategy = options.get_by_role("combobox", name="执行型子任务的工作区")
        await expect(strategy).to_have_value("shared")
        await strategy.select_option("isolated")
        await expect(options).to_contain_text("主智能体仍使用原工作区")
        await screenshot(page, f"workspace-options-{page.viewport_size['width']}.png")
        await options.get_by_role("button", name="应用到本轮").click()
        rid, body = await submit(page, "更新项目周报并生成交付清单")
        assert body["subagent_options"] == {"workspace_strategy": "isolated"}
        await expect(page.locator(".pending-card")).to_contain_text("执行型子任务使用独立副本")
        await page.get_by_role("button", name="允许这一次", exact=True).click()
        for name in ("report.csv", "summary.md"):
            card = progress(page)
            await expect(card.locator(".approval-arguments")).to_contain_text(name, timeout=20000)
            await card.get_by_role("button", name="允许这一次", exact=True).click()
        result = await wait_run(api, rid)
        assert result["status"] == "completed", result.get("error")
        assert result["subagent_ticket"]["workers"][0]["workspace_strategy"] == "isolated"
        assert source.read_bytes() == original and not addition.exists()
        history = f"/sessions/{result['session_id']}"
        before = (await api.get(history)).json()
        assert before["change_runs"] == [rid]
        review = page.get_by_role("button", name="本轮文件变更", exact=True)
        await review.click()
        dialog = page.get_by_role("dialog", name="本轮文件变更")
        await expect(dialog.get_by_role("button", name="应用所选")).to_be_disabled()
        await dialog.get_by_label("选择 summary.md", exact=False).check()
        await expect(dialog.get_by_label("文本差异")).to_contain_text("+文档审核已完成")
        await expect(dialog.get_by_label("文本差异")).to_contain_text("-文档审核中")
        assert await dialog.evaluate("""d => d.scrollWidth <= d.clientWidth + 1 &&
            d.getBoundingClientRect().width <= innerWidth""")
        await screenshot(page, f"workspace-review-{page.viewport_size['width']}.png")
        await write_selection(page, dialog, "apply", rid)
        assert source.read_text("utf-8") == "本周进度\n文档审核已完成\n接口验收待复核\n"
        assert not addition.exists()
        await page.keyboard.press("Escape")
        await page.reload()
        await page.locator(".recent-item").first.wait_for(state="attached")
        await sidebar(page)
        await page.locator(".recent-item").first.click()
        await review.click()
        await dialog.get_by_role("button", name="项目修改", exact=False).click()
        await dialog.get_by_label("选择 summary.md", exact=False).check()
        await write_selection(page, dialog, "restore", rid)
        assert source.read_bytes() == original and not addition.exists()
        after = (await api.get(history)).json()
        assert before["messages"] == after["messages"]
        await page.keyboard.press("Escape")
        await expect(dialog).to_have_count(0)


async def test_project_checkpoint_escapes_html_and_disables_restore_on_manual_change(workbench_server):
    async with workbench(workbench_server) as (page, api):
        rid, _ = await submit(page, "测试审批")
        await page.get_by_role("button", name="允许这一次", exact=True).click()
        assert (await wait_run(api, rid))["status"] == "completed"
        report, = Path(workbench_server["cwd"]).glob("workbench-report-*.html")
        await page.get_by_role("button", name="本轮文件变更", exact=True).click()
        dialog = page.get_by_role("dialog", name="本轮文件变更")
        await expect(dialog.get_by_label("文本差异")).to_contain_text("<h1>ASTER WORKBENCH VERIFIED</h1>")
        await expect(dialog.locator("iframe, h1, script")).to_have_count(0)
        await dialog.get_by_label("全选可恢复的文件").check()
        await dialog.get_by_role("button", name="恢复所选").click()
        await expect(dialog.get_by_role("region", name="核对文件")).to_contain_text("删除")
        await dialog.get_by_role("button", name="返回核对").click()
        report.write_text("A human edited this report", encoding="utf-8")
        await dialog.get_by_role("button", name="刷新变更").click()
        await expect(dialog.get_by_text("有冲突", exact=True)).to_be_visible()
        await expect(dialog.get_by_role("button", name="恢复所选")).to_be_disabled()
        await expect(dialog.get_by_label("选择 " + report.name)).to_be_disabled()
        assert report.read_text(encoding="utf-8") == "A human edited this report"
