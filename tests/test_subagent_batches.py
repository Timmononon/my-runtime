"""Additional work is an explicit, metered extension of the same supervised ticket."""
import asyncio
import json

import pytest
from test_subagent_runtime import delegate, evidence, runtime, start
from test_subagent_workflows_runtime import pending, submit
from test_task_control import decision

from aster.domain import ModelTurn, ToolCall, ToolResult, Usage
from aster.engine import FakeModel, telemetry
from aster.engine.task_control import POLICY as CONTROL
from aster.state import StateError
from aster.tools.files import build_file_tools


def extra(*goals, name="next", role="reader"):
    turn = delegate(*goals, role=role)
    turn.tool_calls[0].id = name
    return turn


def configure(c, **settings):
    path = c.data_dir / "config.yaml"
    path.write_text(json.dumps({**json.loads(path.read_text()), **settings}), encoding="utf-8")


@pytest.mark.parametrize("daemon", [False, True])
async def test_three_batches_keep_first_answers_receipts_and_the_original_budget(tmp_path, daemon):
    def extend(messages, tools):
        assert [t.name for t in tools] == ["task_delegate"]
        assert tools[0].parameters["properties"]["workers"]["maxItems"] == 1
        assert [w["answer"] for w in evidence(messages)["workers"]] == ["10", "20"]
        return extra("Check the difference", name="third")

    parent = FakeModel([delegate("Read A"), extra("Read B"), extend, ModelTurn("10 apart")])
    responses = iter(("10", "20", "difference 10"))

    def factory(settings):
        if not settings.get("_local_task"):
            return parent
        return FakeModel([ModelTurn(next(responses), usage=Usage(input_tokens=15, output_tokens=5))])

    async with runtime(tmp_path, factory, capacity=1, max_model_requests=7, max_iterations=7,
                       max_tool_calls=4, max_total_tokens=50000) as c:
        if daemon:
            await c.tasks.start()
        run = await start(c, tmp_path / "work")
        rid = run["id"]
        outcome = await c.wait(rid, timeout=12)
        ticket = c.tasks.subagent_ticket(rid)
        assert outcome.status == "completed", (outcome, c.store.history(run["session_id"]))
        assert len(c.tasks.list_tickets()) == 1 and ticket["batch_count"] == 3
        assert len(parent.calls) == 4 and not parent.calls[-1]["tools"]
        joined = evidence(parent.calls[-1]["messages"])
        assert [w["answer"] for w in joined["workers"]] == ["10", "20", "difference 10"]
        assert [w["batch"] for w in joined["workers"]] == [1, 2, 3]
        receipts = c.store.tool_executions(rid)
        assert [e["tool_call_id"] for e in receipts] == ["batch", "next", "third"]
        assert all(e["state"] == "checkpointed" and e["result"]["data"] == {"ticket_id": ticket["id"]}
                   for e in receipts)
        original = [json.loads(m.content) for m in c.store.history(run["session_id"]) if m.role == "tool"]
        assert original == [{"ticket_id": ticket["id"]}] * 3
        projected = [json.loads(m.content) for m in parent.calls[-1]["messages"] if m.role == "tool"]
        assert projected == original[:2] + [joined]
        workers = ticket["workers"]
        assert len({w["session_id"] for w in workers}) == len({w["cwd"] for w in workers}) == 3
        pins = [c.tasks.worker_binding(w["session_id"]) for w in workers]
        assert [p["delegation_id"] for p in pins] == [e["id"] for e in receipts]
        assert [p["initial_budget"]["max_model_requests"] for p in pins] == [5, 3, 1]
        assert [p["initial_budget"]["max_total_tokens"] for p in pins] == [33333, 33313, 33293]
        ids = sorted(w["run_id"] for w in workers)
        assert c.tasks.subagent_usage_runs(rid) == (3, ids)
        total = telemetry.performance(c.store, rid)["subagent_summary"]
        assert total["workers"] == 3 and total["model_requests"] == 7
        assert sum(c.store.run_budget(i)["model_requests"] for i in [rid, *ids]) == 7
        assert all(c.store.run_budget(i)["deadline_at"] <= c.store.run_budget(rid)["deadline_at"] for i in ids)
        assert c._capacity._value == 1 and not c.store._share_waiters


async def test_each_batch_repeats_plan_review_and_verifies_only_its_own_findings(tmp_path):
    parent = FakeModel([delegate("A"), extra("Discard this"), ModelTurn("Summary")])
    reviewers = []

    def factory(settings):
        marker = settings.get("_local_task")
        if not marker:
            return parent
        if marker["is_verifier"]:
            reviewer = FakeModel([ModelTurn("Independent verification")])
            reviewers.append(reviewer)
            return reviewer
        return FakeModel([ModelTurn("Finding " + str(marker["batch"]))])

    async with runtime(tmp_path, factory) as c:
        configure(c, local_tasks={"max_workers_per_ticket": 4})
        rid = (await submit(c, tmp_path / "work", edit_plan=True, verify=True))["id"]
        first = await pending(c, rid)
        assert c.store.get_pending(first)["payload"]["batch"] == 1
        assert c.approvals.resolve(first, True)
        second = await pending(c, rid)
        proposal = c.store.get_pending(second)["payload"]
        assert proposal["batch"] == 2 and proposal["remaining_workers"] == 2 and proposal["verify"]
        old = c.tasks.subagent_ticket(rid)
        assert len(old["workers"]) == 2 and len(reviewers) == 1
        with pytest.raises(ValueError, match="Too many"):
            c.approvals.approve_plan(second, delegate("B", "C").tool_calls[0].arguments)
        revised = delegate("Corrected").tool_calls[0].arguments
        revised["goal"] = "New overall objective"
        assert c.approvals.approve_plan(second, revised)
        assert (await c.wait(rid, timeout=10)).status == "completed"
        current = c.tasks.subagent_ticket(rid)
        assert current["id"] == old["id"] and current["revision"] == old["revision"] + 1
        assert current["workers"][:2] == old["workers"]
        assert [w["batch"] for w in current["workers"]] == [1, 1, 2, 2]
        assert current["workers"][2]["goal"] == "Corrected"
        assert evidence(parent.calls[-1]["messages"])["approved_goal"] == revised["goal"]
        assert current["goal"] == old["goal"] != revised["goal"]
        assert len(reviewers) == 2 and not parent.calls[-1]["tools"]
        for number, reviewer in enumerate(reviewers, start=1):
            prompt = reviewer.calls[0]["messages"][-1].content
            assert f"Finding {number}" in prompt and f"Finding {3-number}" not in prompt
            assert not any(t.name == "subagent_message" for t in reviewer.calls[0]["tools"])


@pytest.mark.parametrize("action", ["reject", "cancel", "revoke", "steer"])
async def test_second_plan_is_not_authority_until_approved(tmp_path, action):
    parent = FakeModel([delegate("A"), extra("Never admitted"), ModelTurn("First only")])
    child = FakeModel([ModelTurn("First finding")])
    async with runtime(tmp_path, lambda s: child if s.get("_local_task") else parent) as c:
        run = await submit(c, tmp_path / "work", edit_plan=True)
        rid = run["id"]
        assert c.approvals.resolve(await pending(c, rid), True)
        pid = await pending(c, rid)
        if action == "cancel":
            assert c.cancel(rid)
        elif action == "steer":
            c.inject(run["session_id"], "Stop after the first batch", steer=True)
        else:
            if action == "revoke":
                configure(c, permissions={"denied_tools": ["task_delegate"]})
            assert c.approvals.resolve(pid, action == "revoke")
        outcome = await c.wait(rid, timeout=8)
        assert outcome.status == {"cancel": "cancelled", "steer": "completed"}.get(action, "failed"), outcome
        assert len(child.calls) == 1 and len(c.store.list_runs()) == 2
        ticket = c.tasks.subagent_ticket(rid)
        assert ticket["batch_count"] == 1 and ticket["workers"][0]["answer"] == "First finding"


@pytest.mark.parametrize("limit", ["max_iterations", "max_model_requests", "max_tool_calls", "max_workers_per_ticket"])
async def test_cumulative_caps_remove_the_append_tool_before_spending(tmp_path, limit):
    parent = FakeModel([delegate("First"), extra("Invented")])
    child = FakeModel([ModelTurn("Done")])
    limits = {} if limit == "max_workers_per_ticket" else {limit: 2 if limit == "max_tool_calls" else 4}
    async with runtime(tmp_path, lambda s: child if s.get("_local_task") else parent, **limits) as c:
        if not limits:
            configure(c, local_tasks={limit: 1})
        rid = (await start(c, tmp_path / "work"))["id"]
        assert (await c.wait(rid, timeout=7)).status == "failed"
        assert not parent.calls[-1]["tools"] and len(child.calls) == 1
        assert len(c.store.tool_executions(rid)) == len(c.tasks.subagent_ticket(rid)["workers"]) == 1


async def test_completed_work_is_read_only_during_manual_recovery(tmp_path):
    parent = FakeModel([delegate("First"), extra("Second"), RuntimeError("Offline interruption")])
    resumed = FakeModel([ModelTurn("Recovered")])
    parents = iter((parent, resumed))
    children = FakeModel([ModelTurn("A"), ModelTurn("B")])
    async with runtime(tmp_path, lambda s: children if s.get("_local_task") else next(parents)) as c:
        rid = (await start(c, tmp_path / "work"))["id"]
        assert (await c.wait(rid, timeout=8)).status == "failed"
        before = c.tasks.subagent_ticket(rid)
        assert before["batch_count"] == 2 and before["state"] == "completed"
        assert (await c.recover(rid)).status == "completed"
        assert not resumed.calls[0]["tools"] and len(children.calls) == 2
        assert [w["answer"] for w in evidence(resumed.calls[0]["messages"])["workers"]] == ["A", "B"]
        assert before["workers"] == c.tasks.subagent_ticket(rid)["workers"]
        assert len(c.store.tool_executions(rid)) == 2


async def test_interrupted_extension_never_launches_after_restart(tmp_path, monkeypatch):
    original, restored = tmp_path / "original", tmp_path / "restored"
    original.mkdir()
    (restored / "runtime").mkdir(parents=True)
    parent = FakeModel([delegate("A"), extra("B"), ModelTurn("Done")])
    async with runtime(original, lambda s: FakeModel([ModelTurn("Finding")]) if s.get("_local_task") else parent) as c:
        commit = c.store.commit_tool

        def snapshot(eid, result):
            if result.data.get("ticket_id") and c.store.tool_execution(eid)["tool_call_id"] == "next":
                c.store.backup(restored / "runtime" / "runtime.db")
            return commit(eid, result)

        monkeypatch.setattr(c.store, "commit_tool", snapshot)
        rid = (await start(c, tmp_path / "work"))["id"]
        assert (await c.wait(rid, timeout=8)).status == "completed"
    models = []
    async with runtime(restored, lambda s: models.append(s)) as c:
        c.prepare_foreground_supervision()
        a, b = c.store.tool_executions(rid)
        assert (a["state"], b["state"]) == ("checkpointed", "outcome_unknown")
        assert c.tasks.subagent_ticket(rid)["state"] == "cancelled"
        c.store.reconcile_tool(b["id"], ToolResult("Second batch never started"), evidence="Checked task rows")
        await c.tasks.tick()
        first, second = c.tasks.subagent_detail(rid)["workers"]
        assert first["answer"] == "Finding" and second["state"] == "cancelled" and not second["run_id"]
        with pytest.raises(StateError):
            await c.recover(rid)
        assert not models and len(c.store.list_runs()) == 2


async def test_cancel_while_second_batch_running_drains_only_live_children(tmp_path):
    entered = asyncio.Event()

    async def held(messages, tools):
        entered.set()
        await asyncio.Event().wait()

    parent = FakeModel([delegate("A"), extra("B")])
    children = iter((FakeModel([ModelTurn("Keep me")]), FakeModel([held])))
    async with runtime(tmp_path, lambda s: next(children) if s.get("_local_task") else parent) as c:
        rid = (await start(c, tmp_path / "work"))["id"]
        await asyncio.wait_for(entered.wait(), 8)
        assert c.cancel(rid)
        assert (await c.wait(rid, timeout=8)).status == "cancelled"
        first, second = c.tasks.subagent_ticket(rid)["workers"]
        assert first["answer"] == "Keep me" and second["state"] == "cancelled"
        assert len(parent.calls) == 2 and c._capacity._value == 1


async def test_control_rechecks_authority_and_disallows_unrelated_tools_after_join(tmp_path):
    route = decision("execute", next_tools=["task_delegate"])
    parent = FakeModel([route, delegate("A"), route, extra("B"), decision("complete", reply="Covered")])
    async with runtime(tmp_path, lambda s: FakeModel([decision("complete", reply="Finding")])
                       if s.get("_local_task") else parent, task_control=CONTROL) as c:
        rid = (await start(c, tmp_path / "work"))["id"]
        result = await c.wait(rid, timeout=10)
        assert result.status == "completed" and result.text == "Covered", result
        assert [[t.name for t in call["tools"]] for call in parent.calls] == [
            [], ["task_delegate"], [], ["task_delegate"], []]
        assert c.tasks.subagent_ticket(rid)["batch_count"] == 2


async def test_mixed_append_and_unrelated_tools_cannot_execute(tmp_path):
    proposal = extra("B")
    proposal.tool_calls.append(ToolCall("unrelated", "task_list", {}))
    parent = FakeModel([delegate("A"), proposal])
    async with runtime(tmp_path, lambda s: FakeModel([ModelTurn("A")]) if s.get("_local_task") else parent) as c:
        rid = (await start(c, tmp_path / "work"))["id"]
        assert (await c.wait(rid, timeout=7)).status == "failed"
        assert len(c.store.tool_executions(rid)) == 1
        assert c.tasks.subagent_ticket(rid)["batch_count"] == 1


async def test_previous_output_claim_survives_the_next_plan_and_its_editor(tmp_path):
    target = tmp_path / "work" / "Evidence.txt"
    initial = delegate("Write", role="worker")
    initial.tool_calls[0].arguments["workers"][0]["required_writes"] = [target.name]
    conflict = extra("Write again", role="worker")
    conflict.tool_calls[0].arguments["workers"][0]["required_writes"] = ["./evidence.TXT"]
    parent = FakeModel([initial, conflict])
    child = FakeModel([ModelTurn(tool_calls=[ToolCall("save", "file_write", {
        "path": str(target), "content": "first"})]), ModelTurn("Created")])
    async with runtime(tmp_path, lambda s: child if s.get("_local_task") else parent,
                       approved=("task_delegate", "file_write"), tools=build_file_tools()) as c:
        rid = (await submit(c, target.parent, mode="auto", edit_plan=True))["id"]
        assert c.approvals.resolve(await pending(c, rid), True)
        second = await pending(c, rid)
        with pytest.raises(ValueError, match="同一个文件"):
            c.approvals.approve_plan(second, conflict.tool_calls[0].arguments)
        assert c.approvals.resolve(second, True)
        assert (await c.wait(rid, timeout=8)).status == "failed"
        assert c.store.tool_executions(rid)[-1]["state"] == "failed_no_effect"
        assert target.read_text() == "first" and len(child.calls) == 2
        assert len(c.tasks.subagent_ticket(rid)["workers"]) == 1


async def test_prior_usage_still_counts_when_the_last_child_borrows(tmp_path):
    parent = FakeModel([delegate("A"), extra("B"), ModelTurn("Partial")])
    a = FakeModel([ModelTurn("A")])
    b = FakeModel([ModelTurn(tool_calls=[ToolCall("inspect", "glob", {"path": ".", "pattern": "*"})]),
                   ModelTurn("No credit for this request")])
    people = iter((a, b))
    async with runtime(tmp_path, lambda s: next(people) if s.get("_local_task") else parent,
                       max_model_requests=5, tools=build_file_tools()) as c:
        rid = (await start(c, tmp_path / "work"))["id"]
        assert (await c.wait(rid, timeout=8)).status == "failed"
        assert len(parent.calls) == 3 and len(a.calls) == len(b.calls) == 1
        assert parent.calls[-1]["tools"] == []
        ticket = c.tasks.subagent_ticket(rid)
        assert [w["run_status"] for w in ticket["workers"]] == ["completed", "budget_exhausted"]
        assert telemetry.performance(c.store, rid)["subagent_summary"]["model_requests"] == 5
