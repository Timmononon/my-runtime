"""Exercise public opt-in policies and supervised sandboxed execution together."""
import pytest
from test_capability_gate import purposes, verdict
from test_subagent_runtime import delegate, evidence, runtime
from test_task_control import decision

from aster.domain import ModelTurn, ToolCall
from aster.engine import FakeModel
from aster.engine.capability_gate import POLICY as CAPABILITY
from aster.engine.readiness_gate_v2 import POLICY as READINESS
from aster.engine.readiness_prompt import POLICY as PROMPT
from aster.engine.readiness_prompt import SYSTEM_PREAMBLE as READINESS_SYSTEM
from aster.engine.task_control import POLICY as CONTROL
from aster.engine.task_control import SYSTEM_PREAMBLE as CONTROL_SYSTEM
from aster.tools.files import build_file_tools


def _policy(name):
    return {"task_control": name} if name == CONTROL else {"prompt_policy": PROMPT, "capability_gate": name}


@pytest.mark.parametrize("policy", [CONTROL, CAPABILITY, READINESS])
@pytest.mark.parametrize("cap", [5, 6])
async def test_supervised_policies_charge_every_helper_and_keep_synthesis_tool_free(tmp_path, policy, cap):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "input.txt"
    source.write_text("fixture", encoding="utf-8")
    dispatch = delegate("Inspect the input", role="worker")
    dispatch.tool_calls[0].arguments["workers"][0]["required_reads"] = [str(source)]
    inspect = ModelTurn(tool_calls=[ToolCall("read", "file_read", {"path": str(source)})])
    if policy == CONTROL:
        preamble, helper = CONTROL_SYSTEM, "task_control"
        plan, check = (decision("execute", next_tools=[name]) for name in ("task_delegate", "file_read"))
        finish = decision("complete", reply="Read fixture")
    else:
        preamble, helper = READINESS_SYSTEM, "capability_check"
        plan, check, finish = verdict(), verdict(), ModelTurn("Read fixture")
    parent = FakeModel([plan, dispatch, ModelTurn("Synthesis")])
    worker = FakeModel([check, inspect, finish])
    async with runtime(tmp_path, lambda s: worker if s.get("_local_task") else parent,
                       tools=build_file_tools(), max_model_requests=cap, max_iterations=cap, **_policy(policy)) as c:
        sid = c.create_session(workspace)["id"]
        run = await c.submit(sid, "Inspect the input", subagents="work", sandbox_mode="read-only")
        rid = run["id"]
        result = await c.wait(rid, timeout=10)
        assert result.status == ("completed" if cap == 6 else "failed"), result
        child, = c.tasks.subagent_detail(rid)["workers"]
        assert purposes(c.store, rid) == [helper, "subagent_delegation", "subagent_synthesis"]
        last = helper if policy == CONTROL else "main"
        assert purposes(c.store, child["run_id"]) == [helper, "main", last][:cap - 3]
        assert sum(c.store.run_budget(i)["iterations"] for i in [rid, child["run_id"]]) == cap
        assert parent.calls[0]["system"].startswith(preamble)
        assert worker.calls[0]["system"].startswith(preamble)
        assert [tool.name for tool in parent.calls[1]["tools"]] == ["task_delegate"]
        assert "file_write" not in {tool.name for tool in worker.calls[1]["tools"]}
        assert parent.calls[-1]["tools"] == []
        record, = evidence(parent.calls[-1]["messages"])["workers"]
        assert record["file_read_count"] == 1
        assert record["answer"] == ("Read fixture" if cap == 6 else "")
        assert c.store.run_request(child["run_id"])["snapshot"]["sandbox"] == {
            "mode": "read-only", "network_access": False}


@pytest.mark.parametrize("mode", ["auto", "review"])
@pytest.mark.parametrize("policy", [CONTROL, READINESS])
async def test_policy_clarification_preserves_reply_and_cannot_authorize_a_batch(tmp_path, mode, policy):
    question = "Which input?"
    reply = (decision("clarify", reply=question, pending=["source"]) if policy == CONTROL
             else verdict("needs_clarification", question))
    parent = FakeModel([reply])
    async with runtime(tmp_path, lambda _: parent, **_policy(policy)) as c:
        sid = c.create_session(tmp_path / "work")["id"]
        rid = (await c.submit(sid, "Inspect", subagents=mode, sandbox_mode="read-only"))["id"]
        result = await c.wait(rid, timeout=6)
        assert result.status == ("completed" if mode == "auto" else "failed")
        assert result.text == c.store.history(sid)[-1].content == question
        assert not c.tasks.list_tickets() and not c.store.tool_executions(rid)
        assert len(parent.calls) == 1 and not parent.calls[0]["tools"]


async def test_auto_cannot_delegate_outside_the_authorized_control_step(tmp_path):
    parent = FakeModel([decision("execute", next_tools=["file_read"]), delegate("Unselected")])
    async with runtime(tmp_path, lambda _: parent, tools=build_file_tools(), task_control=CONTROL) as c:
        sid = c.create_session(tmp_path / "work")["id"]
        rid = (await c.submit(sid, "Read", subagents="auto"))["id"]
        assert (await c.wait(rid, timeout=6)).status == "failed"
        assert not c.tasks.list_tickets() and not c.store.tool_executions(rid)
        assert [tool.name for tool in parent.calls[1]["tools"]] == ["file_read"]
        assert c.store.history(sid)[-1].metadata["error_category"] == "task_control"
