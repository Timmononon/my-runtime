"""The in-chat panel reflects only this ticket's Runtime receipts and live controls."""
import json
import re
from pathlib import Path

import pytest
from playwright.async_api import expect
from test_subagent_workflows_browser import choose, submit
from test_subagents_browser import approve_batch, assert_waiting, begin, progress, workbench
from test_web_workbench import wait_run
from test_web_workbench import workbench_server as workbench_server  # noqa: PLC0414
from test_web_workbench_browser import screenshot

pytestmark = pytest.mark.browser
PROMPT = "请核对 Project K 的报告语言并整理交付清单"


async def check_width(panel):
    assert await panel.evaluate("""el => [el, ...el.querySelectorAll('.subagent-row')].every(row =>
        row.scrollWidth <= row.clientWidth + 1 && row.getBoundingClientRect().right <= innerWidth + 1)""")


async def check_activity(page, panel, member, tool):
    toggle = panel.get_by_role("button", name=f"查看过程 · {member}", exact=True)
    await expect(toggle).to_have_attribute("aria-expanded", "false")
    await toggle.click()
    await expect(toggle).to_have_attribute("aria-expanded", "true")
    target = await toggle.get_attribute("aria-controls")
    assert target
    log = panel.locator(f'[id="{target}"]')
    await expect(log).to_be_visible()
    await expect(log).to_contain_text(tool)
    await expect(log).not_to_contain_text(re.compile("fixture-note.txt|Offline workbench fixture|delivery-checklist.txt"))
    await check_width(panel)
    await log.scroll_into_view_if_needed()
    await screenshot(page, f"subagent-panel-{tool}-{page.viewport_size['width']}.png")
    await toggle.click()
    await expect(toggle).to_have_attribute("aria-expanded", "false")
    await expect(log).to_be_hidden()
    await toggle.click()
    await expect(log).to_be_visible()
    await expect(log).to_contain_text(tool)
    await toggle.click()
    await expect(log).to_be_hidden()


@pytest.mark.parametrize("narrow", [False, True], ids=["desktop", "touch"])
async def test_live_subagent_panel_pending_usage_process_and_registered_file(workbench_server, narrow):
    data = Path(workbench_server["data_dir"])
    (data / "prices.yaml").write_text(json.dumps({
        "version": "offline-panel", "currency": "CNY",
        "models": {"deepseek-flash": {"per_million": {"input_uncached": 10, "input_cached": 10, "output": 10}}},
    }), encoding="utf-8")
    async with workbench(workbench_server, narrow=narrow) as (page, api):
        await choose(page, "分工执行")
        rid, _ = await submit(page, PROMPT)
        await approve_batch(page)
        panel = progress(page)
        width = page.viewport_size["width"]
        rows = panel.locator(".subagent-row")
        total_bar = panel.get_by_label("子任务合计", exact=True)
        await expect(panel).to_contain_text("2 项待处理")
        await expect(rows.first).to_contain_text("等待回答")
        await expect(rows.last).to_contain_text("等待批准")
        await expect(rows.first).to_contain_text("500 Token")
        await expect(rows.last).to_contain_text("1,280 Token")
        await expect(total_bar).to_contain_text("1,780 Token")
        await check_width(panel)
        await check_activity(page, panel, "核对报告语言", "file_read")

        collapse = panel.get_by_role("button", name="收起子智能体面板", exact=True)
        expand = panel.get_by_role("button", name="展开子智能体面板", exact=True)
        await expect(collapse).to_have_attribute("aria-expanded", "true")
        if narrow:
            await collapse.tap()
        else:
            await collapse.press("Enter")
        await expect(expand).to_have_attribute("aria-expanded", "false")
        await expect(rows.first).to_be_hidden()
        await expect(panel.get_by_role("button", name="允许这一次")).to_have_count(0)
        assert "2 项待处理" in await panel.inner_text()
        await expect(total_bar).to_be_visible()

        # Resolve the question through a second client. A real worker state
        # transition must update the folded header without reopening the panel.
        run = (await api.get(f"/runs/{rid}")).json()
        question, = run["subagent_ticket"]["workers"][0]["pending_requests"]
        assert question["kind"] == "question"
        answered = await api.post(f"/questions/{question['id']}/answer", json={"answer": "中文"})
        assert answered.json() == {"accepted": True}
        await expect(panel).to_contain_text("1 项待处理", timeout=12000)
        await expect(total_bar).to_contain_text("2,030 Token", timeout=12000)
        await expect(rows.first).to_be_hidden()
        assert "1 项待处理" in await panel.inner_text()
        await screenshot(page, f"subagent-panel-folded-{width}.png")
        await expand.click()
        await expect(rows.first).to_contain_text("750 Token")
        await expect(panel.get_by_role("button", name="确认回答")).to_have_count(0)
        await panel.get_by_role("button", name="允许这一次", exact=True).click()
        final = await wait_run(api, rid)
        assert final["status"] == "completed", final.get("error")
        await expect(panel.get_by_role("status")).to_have_text("已完成 · 2/2")
        await expect(rows.last).to_contain_text("2,560 Token")
        await expect(total_bar).to_contain_text("3,310 Token")
        await expect(total_bar).to_contain_text("工具调用 5 次")
        await expect(total_bar).to_contain_text("估算费用 0.0331 CNY")
        for row in (rows.first, rows.last):
            await expect(row).to_contain_text(re.compile(r"\d+(?:\.\d+)?\s*(?:秒|分|s)"))
        detail = (await api.get(f"/runs/{rid}/subagents")).json()
        assert [w["input_tokens"] + w["output_tokens"] for w in detail["workers"]] == [750, 2560]
        total = (await api.get(f"/runs/{rid}/performance")).json()["subagent_summary"]
        assert total["input_tokens"] + total["output_tokens"] == 5410
        assert "5,410 Token" not in await panel.inner_text()
        await expect(panel.get_by_role("button", name="只补查这项", exact=True)).to_have_count(2)
        await check_width(panel)
        await screenshot(page, f"subagent-panel-complete-{width}.png")

        calls = (data / "fixture-model-calls.jsonl").read_bytes()
        await expect(panel.get_by_role("button", name="查看成果 · 核对报告语言")).to_have_count(0)
        artifacts = panel.get_by_role("button", name="查看成果 · 整理交付清单", exact=True)
        results = panel.get_by_role("button", name="结果与用量 · 整理交付清单", exact=True)
        await results.click()
        await expect(results).to_have_attribute("aria-expanded", "true")
        await expect(panel).to_contain_text("0.0256 CNY")
        await artifacts.click()
        await expect(results).to_have_attribute("aria-expanded", "false")
        await expect(artifacts).to_have_attribute("aria-expanded", "true")
        download = panel.get_by_role("button", name=re.compile("下载.*delivery-checklist.txt"))
        async with page.expect_download() as finished:
            await download.click()
        artifact = await finished.value
        assert (await artifact.path()).read_text(encoding="utf-8") == "Project K 交付清单\n项目说明\n验收报告\n"
        await screenshot(page, f"subagent-panel-artifact-{width}.png")
        await artifacts.click()
        await expect(download).to_be_hidden()
        assert (data / "fixture-model-calls.jsonl").read_bytes() == calls

        if not narrow:
            # Keep a different ticket waiting while inspecting the original.
            current = await begin(page, review=False)
            await approve_batch(page)
            await assert_waiting(page)
            assert await panel.get_attribute("data-subagent-turn") == current
            await expect(total_bar).to_contain_text("Token 未知")
            await expect(total_bar).to_contain_text("估算费用 未知")
            await expect(panel).not_to_contain_text("3,310 Token")
            await page.locator(f'.subagent-history[data-subagent-turn="{rid}"] > summary').click()
            history = page.get_by_role("region", name="历史分工结果")
            await expect(history).to_contain_text("3,310 Token")
            await expect(history.get_by_role("button", name=re.compile("允许这一次|确认回答|停止子任务|补充子任务"))).to_have_count(0)
            await check_activity(page, history, "整理交付清单", "present_deliverable")
            await expect(panel).to_contain_text("2 项待处理")
            await page.get_by_role("button", name="停止", exact=True).click()
            assert (await wait_run(api, current))["status"] == "cancelled"
