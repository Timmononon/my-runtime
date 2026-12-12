"""Offline contracts for same-turn task receipts and containment."""
import asyncio
import json
from contextlib import asynccontextmanager

import pytest
from jsonschema import Draft202012Validator

from aster.domain import ModelTurn, ToolCall, ToolContext, ToolResult, ToolSpec, Usage
from aster.engine import FakeModel
from aster.service import RunCoordinator
from aster.state import ReconciliationRequired, SessionBusy, StateError
from aster.tools.files import build_file_tools
from aster.tools.tasks import build_task_tools


def assignment(*roles):
    workers = [{"title": f"Part {i}", "goal": f"UNTRUSTED-GOAL-{i}", **({"role": role} if role else {})}
               for i, role in enumerate(roles)]
    return {"title": "Inspect files", "goal": "Return evidence", "workers": workers}


@asynccontextmanager
async def batch(tmp_path, *roles, mode="review", config="", child_turns=None, skill=None):
    models = []

    def factory(settings):
        if "_local_task" in settings:
            turns = child_turns or [ModelTurn("Evidence and gaps")]
        else:
            turns = [ModelTurn(tool_calls=[ToolCall("batch", "task_delegate", assignment(*roles))],
                               usage=Usage(input_tokens=20, output_tokens=10)), ModelTurn("Combined evidence")]
        model = FakeModel(turns)
        models.append(model)
        return model

    coordinator = RunCoordinator(tmp_path / "state", tools=build_file_tools(), model_factory=factory)
    try:
        (coordinator.data_dir / "config.yaml").write_text(
            "permissions:\n  auto_approve_tools: [task_delegate, file_write]\n" + config, encoding="utf-8")
        if skill:
            root = coordinator.data_dir / "skills" / "scope"
            root.mkdir(parents=True)
            (root / "SKILL.md").write_text(
                "---\nname: scope\nallowed-tools: [" + skill + "]\n---\nInspect only.\n", encoding="utf-8")
        source = coordinator.create_session(tmp_path / "work")
        branch = coordinator.store.fork_session(source["id"])
        kwargs = {"selected_skill": "scope"} if skill else {}
        run = await coordinator.submit(source["id"], "Check the files", subagents=mode, **kwargs)
        result = await coordinator.wait(run["id"], timeout=12)
        ticket = coordinator.tasks.subagent_ticket(run["id"])
        yield coordinator, result, ticket, models, branch
    finally:
        await coordinator.close()


def test_enabled_schema_is_tight_and_has_no_new_tool_names():
    old = build_task_tools()
    for mode in ("review", "work"):
        tools = build_task_tools(subagents=mode)
        assert [tool.spec.name for tool in old] == [tool.spec.name for tool in tools]
        assert tools[0].spec.risk == "execute" and not tools[0].spec.replay_safe
        validate = Draft202012Validator(tools[0].spec.parameters).is_valid
        assert validate(assignment(None, "reader"))
        assert validate(assignment("worker")) is (mode == "work")
        forged = assignment(None)
        forged["workers"][0]["agent_id"] = "another"
        assert not validate(forged)
        assert not validate(assignment())
        assert not validate(assignment(*(["reader"] * 5)))
        assert not validate({"title": "x", "goal": "y"})
        assert not validate({**assignment(None), "goal": "x" * 8001})
    assert Draft202012Validator(old[0].spec.parameters).is_valid({"title": "x", "goal": "y"})


async def test_bound_receipt_permission_ceiling_and_residual_budgets(tmp_path):
    config = ("  denied_tools: [glob]\nruntime:\n  max_iterations: 8\n  max_tool_calls: 9\n"
              "  max_model_requests: 10\n  max_total_tokens: 30030\n  deadline_seconds: 90\n")
    async with batch(tmp_path, None, "worker", mode="work", config=config) as (c, result, ticket, models, _):
        assert result.status == "completed", (result, c.store.history(result.session_id))
        assert ticket["origin"] == "subagent" and ticket["state"] == "completed"
        receipt, = c.store.tool_executions(result.run_id)
        assert receipt["state"] == "checkpointed" and ticket["request_id"] == "tool:" + receipt["id"]
        assert receipt["result"]["data"] == json.loads(receipt["result"]["content"]) == {"ticket_id": ticket["id"]}
        assert not ticket["can_retry"] and not ticket["can_add_input"]
        with pytest.raises(StateError):
            await c.tasks.add_input(ticket["id"], "New work")
        with pytest.raises(StateError):
            await c.tasks.retry_ticket(ticket["id"])
        assert len(models) == 3
        for i, worker in enumerate(ticket["workers"]):
            binding = c.tasks.worker_binding(worker["session_id"])
            assert binding["subagent_mode"] == "work"
            assert binding["role"] == ("reader" if i == 0 else "worker")
            payload = c.store.run_request(worker["run_id"])
            assert payload["snapshot"]["_local_task"]["subagent_mode"] == "work"
            assert "UNTRUSTED-GOAL" not in c.store.get_run(worker["run_id"])["system"]
            assert payload["text"] == f"UNTRUSTED-GOAL-{i}"
            allowed = set(payload["snapshot"]["permissions"]["allowed_tools"])
            assert "file_read" in allowed and ("file_write" in allowed) is (i == 1)
            assert not {"session_search", "glob", "memory_read", "schedule_list", "task_get", "task_list"} & allowed
            limits = payload["snapshot"]["runtime"]
            assert (limits["max_iterations"], limits["max_model_requests"], limits["max_tool_calls"]) == (3, 4, 4)
            assert limits["max_total_tokens"] == 10000 and 0 < limits["deadline_seconds"] < 90
        assert c.tasks.subagent_ticket(ticket["workers"][0]["run_id"]) is None
        with pytest.raises(StateError):
            c.tasks.worker_guard(ticket["workers"][0]["session_id"])


async def test_skill_ceiling_and_local_only_reader_with_default_budgets(tmp_path):
    async with batch(tmp_path, None, skill="task_delegate, file_read") as (c, result, ticket, models, _):
        assert result.status == "completed", result
        worker, = ticket["workers"]
        payload = c.store.run_request(worker["run_id"])
        assert payload["selected_skill_snapshot"] == c.store.run_request(result.run_id)["selected_skill_snapshot"]
        assert set(payload["snapshot"]["permissions"]["allowed_tools"]) == {"file_read", "tool_search"}
        assert {spec.name for spec in models[1].calls[0]["tools"]} == {"file_read", "tool_search"}


@pytest.mark.parametrize("config", ["runtime:\n  max_model_requests: 3\n", "runtime:\n  max_iterations: 3\n",
                                    "runtime:\n  max_tool_calls: 2\n", "local_tasks:\n  max_workers_per_ticket: 1\n"])
async def test_budget_or_operator_limit_cannot_be_reset_by_delegation(tmp_path, config):
    async with batch(tmp_path, None, None, config=config) as (c, result, ticket, models, _):
        assert result.status != "completed" and ticket is None and len(models) == 1
        assert c.tasks.list_tickets() == []
        receipt, = c.store.tool_executions(result.run_id)
        assert receipt["state"] == "failed_no_effect"


async def test_forged_ledger_and_reusing_old_receipt_denied(tmp_path):
    async with batch(tmp_path, None) as (c, result, ticket, _, _):
        tool = build_task_tools(subagents="review")[0]
        receipt, = c.store.tool_executions(result.run_id)
        ctx = ToolContext(result.session_id, result.run_id, tmp_path, tmp_path, asyncio.Event(), services={
            "store": c.store, "tasks": c.tasks, "tool_execution_id": receipt["id"], "tool_call_id": "batch"})
        rejected = await tool.execute(assignment(None), ctx)
        assert rejected.is_error and rejected.outcome == "not_executed" and len(c.tasks.list_tickets()) == 1
        with c.store.transaction() as db:
            db.execute("UPDATE local_task_tickets SET request_id='tool:forged' WHERE id=?", (ticket["id"],))
        with pytest.raises(StateError, match="receipt"):
            c.tasks.subagent_ticket(result.run_id)


@pytest.mark.parametrize("role,tool", [("reader", "task_list"), ("worker", "session_search"),
                                       ("worker", "task_delegate"), ("reader", "file_write")])
async def test_forbidden_tools_and_false_completion_cannot_escape_the_assignment(tmp_path, role, tool):
    turns = [ModelTurn(tool_calls=[ToolCall("forbidden", tool, {})]), ModelTurn("Claimed completion")]
    async with batch(tmp_path, role, mode="work", child_turns=turns) as (c, result, ticket, _, _):
        worker, = ticket["workers"]
        assert worker["run_status"] == "completed" and worker["state"] == "failed"
        assert "回到原对话" in worker["error"] and "重试" not in worker["error"]
        assert ticket["state"] == result.status == "failed"
        assert len(c.tasks.list_tickets()) == 1 and not c.store.tool_executions(worker["run_id"])


async def test_standalone_delegation_does_not_launch_an_unrelated_ticket(tmp_path):
    parent = FakeModel([ModelTurn(tool_calls=[ToolCall("batch", "task_delegate", assignment(None))]), ModelTurn("Done")])
    c = RunCoordinator(tmp_path / "state", tools=[],
                       model_factory=lambda s: FakeModel([ModelTurn("Child")]) if s.get("_local_task") else parent)
    try:
        (c.data_dir / "config.yaml").write_text("permissions:\n  auto_approve_tools: [task_delegate]\n")
        other = c.create_session(tmp_path / "other")
        unrelated = c.tasks.create_ticket(other["id"], "Other", "Do other work")
        source = c.create_session(tmp_path / "work")
        rid = (await c.submit(source["id"], "Supervise", subagents="review"))["id"]
        assert (await c.wait(rid, timeout=8)).status == "completed"
        assert c.tasks.get_ticket(unrelated["id"])["state"] == "queued"
        assert len(c.store.list_runs()) == 2
    finally:
        await c.close()


async def test_child_effect_barrier_blocks_source_and_branches_until_verified(tmp_path):
    async with batch(tmp_path, "worker", mode="work") as (c, result, ticket, _, branch):
        store = c.store
        worker, = ticket["workers"]
        entry = store.prepare_tool(worker["session_id"], worker["run_id"], ToolCall("write", "file_write", {}),
                                   risk="write", replay_safe=False)
        with store.tool_dispatch(entry["id"]):
            assert store.has_unresolved(worker["session_id"])
            assert not store.has_unresolved(result.session_id) and not store.has_unresolved(branch["id"])
        assert store.has_unresolved(result.session_id, include_live_dispatches=False)
        assert store.has_unresolved(branch["id"])
        store.commit_tool(entry["id"], ToolResult("missing receipt", True, "interrupted", "unknown"))
        for sid in (result.session_id, branch["id"]):
            for initial in ("queued", "running"):
                with pytest.raises(ReconciliationRequired):
                    store.create_run(sid, initial_status=initial)
            with pytest.raises(StateError):
                c.tasks.create_ticket(sid, "test", "Inspect")
            with pytest.raises(ReconciliationRequired):
                store.fork_session(sid)
        with pytest.raises(SessionBusy):
            store.delete_session(result.session_id)
        store.reconcile_tool(entry["id"], ToolResult("confirmed"), evidence="Local fixture verified")
        assert not store.has_unresolved(result.session_id) and not store.has_unresolved(branch["id"])
        assert store.create_run(branch["id"], initial_status="queued")[1]


@pytest.mark.parametrize("checkpoint", ["tool_return", "child_writing"])
async def test_restore_lost_owner_never_replays_unacknowledged_assignments(tmp_path, checkpoint):
    """Capture the real SQLite ledger at two different interruption boundaries."""
    restored = tmp_path / "restored" / "runtime.db"
    restored.parent.mkdir()

    class Write:
        spec = ToolSpec("write_example", "offline", {"type": "object"}, risk="write")

        async def execute(self, arguments, context):
            if checkpoint == "child_writing":
                context.services["store"].backup(restored)
            return ToolResult("ok")

    def factory(settings):
        if settings.get("_local_task"):
            return FakeModel([ModelTurn(tool_calls=[ToolCall("write", "write_example", {})]), ModelTurn("Done")])
        return FakeModel([ModelTurn(tool_calls=[ToolCall("batch", "task_delegate", assignment("worker"))]),
                          ModelTurn("Done")])

    live = RunCoordinator(tmp_path / "live", tools=[Write()], model_factory=factory)
    try:
        (live.data_dir / "config.yaml").write_text(
            "permissions:\n  auto_approve_tools: [task_delegate, write_example]\n", encoding="utf-8")
        source = live.create_session(tmp_path / "work")
        rid = (await live.submit(source["id"], "Supervise", subagents="work"))["id"]

        async def capture(kind, data):
            if kind == "tool.finished" and checkpoint == "tool_return":
                await live.tasks.tick()
                if len(live.store.list_runs()) == 1:
                    live.store.backup(restored)

        live.add_sink(rid, capture)
        assert (await live.wait(rid, timeout=10)).status == "completed"
        assert restored.is_file()
    finally:
        await live.close()

    models = []
    recovered = RunCoordinator(restored.parent, tools=[Write()], model_factory=lambda config: models.append(config))
    try:
        await recovered.start()
        await recovered.tasks.tick()
        ticket = recovered.tasks.subagent_ticket(rid)
        child, = ticket["workers"]
        if checkpoint == "tool_return":
            assert ticket["state"] == "cancelled" and child["run_id"] is None
            assert len(recovered.store.list_runs()) == 1
        else:
            assert ticket["state"] == "needs_reconciliation"
            assert "打开工作对话核验" in ticket["attention"] and "重试" not in ticket["attention"]
            entry, = recovered.store.tool_executions(child["run_id"])
            assert entry["state"] == "outcome_unknown"
            assert recovered.store.has_unresolved(source["id"])
            recovered.store.reconcile_tool(entry["id"], ToolResult("confirmed"), evidence="Fixture reconciled")
            assert not recovered.store.has_unresolved(source["id"])
            assert recovered.tasks.subagent_ticket(rid)["state"] == "failed"
        assert models == []
    finally:
        await recovered.close()
