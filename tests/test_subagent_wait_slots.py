"""A supervised human wait preserves session ownership but frees compute capacity."""
import asyncio
from pathlib import Path

import pytest
from test_subagent_runtime import delegate, runtime, start

from aster.domain import ModelTurn, ToolCall, ToolResult, ToolSpec
from aster.engine import FakeModel


class Probe:
    spec = ToolSpec("probe", "Offline fixture", {"type": "object"}, risk="write")

    def __init__(self):
        self.calls = 0

    async def execute(self, arguments, context):
        self.calls += 1
        return ToolResult("Recorded")


@pytest.mark.parametrize("kind", ["approval", "question"])
@pytest.mark.parametrize("action", ["allow", "cancel", "revoke"])
async def test_human_wait_yields_slot_and_revalidates_after_reacquisition(tmp_path, kind, action):
    probe = Probe()
    parent = FakeModel([delegate("Assignment", role="worker"), ModelTurn("Combined")])
    call = ToolCall("wait", "probe", {}) if kind == "approval" else ToolCall(
        "ask", "ask_user_question", {"question": "Confirm label"})
    child = FakeModel([ModelTurn(tool_calls=[call]), ModelTurn("Finished")])
    other_started, release = asyncio.Event(), asyncio.Event()

    async def other(messages, tools):
        other_started.set()
        await release.wait()
        return ModelTurn("Independent")

    def factory(settings):
        if settings.get("_local_task"):
            return child
        return FakeModel([other]) if Path(settings["cwd"]).name == "other" else parent

    async with runtime(tmp_path, factory, capacity=1, tools=[probe]) as c:
        run = await start(c, tmp_path / "work", mode="work")
        rid = run["id"]
        async with asyncio.timeout(5):
            while not (requests := c.store.pending_requests()):
                await asyncio.sleep(0.01)
        request, = requests
        assert request["kind"] == kind and c._session_gates[request["session_id"]].locked()
        unrelated = await c.submit(c.create_session(tmp_path / "other")["id"], "Independent")
        await asyncio.wait_for(other_started.wait(), 4)
        broker = c.approvals if kind == "approval" else c.questions
        assert broker.resolve(request["id"], True if kind == "approval" else "Label")
        await asyncio.sleep(0.05)
        assert not probe.calls and len(child.calls) == 1
        if action == "cancel":
            assert c.cancel(rid)
            assert (await c.wait(rid, timeout=4)).status == "cancelled"
        elif action == "revoke":
            (c.data_dir / "config.yaml").write_text("permissions:\n  denied_tools: [probe]\n")
        release.set()
        assert (await c.wait(unrelated["id"], timeout=4)).status == "completed"
        result = await c.wait(rid, timeout=5)
        assert (result.status == "completed") == (action == "allow"), result
        assert probe.calls == int(action == "allow" and kind == "approval")
        assert c._capacity._value == 1 and not c.store.pending_requests()
