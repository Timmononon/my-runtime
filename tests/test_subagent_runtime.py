"""Offline same-turn supervision through the real queue, dispatcher and execution ledger."""
import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from aster.domain import Message, ModelTurn, ToolCall, ToolResult, ToolSpec, Usage
from aster.engine import FakeModel
from aster.service import RunCoordinator
from aster.state import StateError
from aster.tools.files import build_file_tools


class NoCredentials:
    def get(self, *args, **kwargs):
        return None

    def resolve(self, reference):
        raise ValueError("Offline fixture")


def delegate(*goals, role="reader"):
    workers = [{"title": f"Reader {i}", "goal": goal, "role": role} for i, goal in enumerate(goals)]
    return ModelTurn(tool_calls=[ToolCall("batch", "task_delegate", {
        "title": "Compare", "goal": "Verify independent findings", "workers": workers,
    })])


def evidence(messages):
    return json.loads(next(m.content for m in reversed(messages) if m.role == "tool"))


@asynccontextmanager
async def runtime(tmp_path, factory, *, capacity=1, tools=None, approved=("task_delegate",), **limits):
    data = tmp_path / "runtime"
    data.mkdir(exist_ok=True)
    settings = {"permissions": {"auto_approve_tools": list(approved)}, "runtime": limits}
    (data / "config.yaml").write_text(json.dumps(settings), encoding="utf-8")
    coordinator = RunCoordinator(data, tools=tools or [], credentials=NoCredentials(), browser_enabled=False,
                                 model_factory=factory, max_parallel_runs=capacity)
    try:
        yield coordinator
    finally:
        await coordinator.close()


async def start(c, root, *, mode="review"):
    session = c.create_session(root)
    return await c.submit(session["id"], "Compare timelines", subagents=mode)


async def test_one_slot_real_readers_same_turn_evidence_and_unmodified_archive(tmp_path):
    workspace = tmp_path / "sources"
    workspace.mkdir()
    paths = [workspace / "first.txt", workspace / "second.txt"]
    for path, hours in zip(paths, [11, 14], strict=True):
        path.write_text(f"Duration = {hours} h", encoding="utf-8")
    parent = FakeModel([delegate(*map(str, paths)), ModelTurn("Conflict: 11 h vs. 14 h")])
    children = []

    def read(messages, tools):
        return ModelTurn(tool_calls=[ToolCall("read", "file_read", {"path": messages[-1].content})])

    def factory(settings):
        if not settings.get("_local_task"):
            return parent
        child = FakeModel([read, lambda messages, tools: ModelTurn(messages[-1].content)])
        children.append(child)
        return child

    async with runtime(tmp_path, factory, tools=build_file_tools()) as c:
        run = await start(c, workspace)
        result = await c.wait(run["id"], timeout=10)
        assert result.status == "completed", c.tasks.subagent_ticket(run["id"])["summary"]
        assert len(children) == 2 and len(parent.calls) == 2
        for child in children:
            names = {tool.name for tool in child.calls[0]["tools"]}
            assert "file_read" in names and names.isdisjoint({"file_write", "task_get", "task_delegate"})
        assert [tool.name for tool in parent.calls[0]["tools"]] == ["task_delegate"]
        assert [tool.name for tool in parent.calls[1]["tools"]] == ["task_delegate"]
        joined = evidence(parent.calls[1]["messages"])
        assert joined["state"] == "completed"
        for finding, path in zip(joined["workers"], paths, strict=True):
            assert path.read_text() in finding["answer"] and finding["role"] == "reader"
            assert Path(finding["file_reads"][0]["path"]) == path
            assert finding["file_reads"][0]["lines"] == 1 and not finding["file_reads"][0]["truncated"]
            assert finding["state"] == "completed" and not finding["truncated"]
        receipt, = c.store.tool_executions(run["id"])
        assert receipt["state"] == "checkpointed"
        assert receipt["result"]["data"] == {"ticket_id": joined["ticket_id"]}
        sid = run["session_id"]
        assert evidence(c.store.history(sid)) == {"ticket_id": joined["ticket_id"]}
        assert evidence(c.store.active_history(sid)) == joined
        child_session = c.tasks.subagent_ticket(run["id"])["workers"][0]["session_id"]
        for side_chat in (False, True):
            with pytest.raises(StateError, match="supervising conversation"):
                c.branch(child_session, side_chat=side_chat)
        assert c.branch(sid)["lineage"]["parent_id"] == sid
        assert [e["type"] for e in c.store.events(run_id=run["id"]) if e["type"].startswith("subagents.")] == [
            "subagents.waiting", "subagents.joined"]
        assert [e["payload"]["purpose"] for e in c.store.events(run_id=run["id"]) if e["type"] == "model.request"] == [
            "subagent_delegation", "subagent_synthesis"]


async def test_two_parents_yield_slots_and_steering_preserves_order(tmp_path):
    parents, ready, release = [], asyncio.Event(), asyncio.Event()
    entered = []

    async def report(messages, tools):
        entered.append(messages[-1].content)
        if len(entered) == 2:
            ready.set()
        await release.wait()
        return ModelTurn("Evidence from " + messages[-1].content)

    def factory(settings):
        if settings.get("_local_task"):
            return FakeModel([report])
        model = FakeModel([delegate(Path(settings["cwd"]).name), ModelTurn("Final")])
        parents.append(model)
        return model

    async with runtime(tmp_path, factory, capacity=2) as c:
        runs = [await start(c, tmp_path / name) for name in ("left", "right")]
        await asyncio.wait_for(ready.wait(), 10)
        for run in runs:
            assert c.store.get_run(run["id"])["status"] == "running"
            assert c._session_gates[run["session_id"]].locked()
            c.inject(run["session_id"], "Include the source", steer=True)
        release.set()
        for run in runs:
            assert (await c.wait(run["id"], timeout=10)).status == "completed"
        assert len(parents) == 2
        for parent in parents:
            assert len(parent.calls) == 2
            assert parent.calls[1]["messages"][-1].content == "Include the source"
            assert [tool.name for tool in parent.calls[1]["tools"]] == ["task_delegate"]
        assert c._capacity._value == 2


@pytest.mark.parametrize("bad_turn", [
    ModelTurn("Already done"), ModelTurn(tool_calls=[ToolCall("read", "file_read", {"path": "bad"})]),
    ModelTurn(tool_calls=delegate("a").tool_calls + [ToolCall("again", "task_delegate", {})]),
    delegate("a", role="worker"),
])
async def test_invalid_or_mixed_batch_never_dispatches(tmp_path, bad_turn):
    parent = FakeModel([bad_turn])
    async with runtime(tmp_path, lambda _: parent) as c:
        run = await start(c, tmp_path / "workspace")
        result = await c.wait(run["id"], timeout=5)
        assert result.status == "failed" and not result.text
        assert not c.tasks.list_tickets()
        assert not c.store.tool_executions(run["id"])


async def test_only_attended_user_turn_can_enable_subagents(tmp_path):
    async with runtime(tmp_path, lambda _: FakeModel([])) as c:
        sid = c.create_session(tmp_path / "workspace")["id"]
        for kwargs in ({"subagents": "invalid"}, {"subagents": "work", "unattended": True},
                       {"subagents": "work", "execution_snapshot": {}}, {"overrides": {"subagents": "work"}}):
            with pytest.raises(ValueError):
                await c.submit(sid, "cannot delegate", **kwargs)
        side = c.branch(sid, side_chat=True)
        with pytest.raises(ValueError):
            await c.submit(side["id"], "no side chat", subagents="review")
        assert c.store.list_runs() == []


async def test_rejected_approval_does_not_claim_success(tmp_path):
    parent = FakeModel([delegate("a")])
    async with runtime(tmp_path, lambda _: parent, approved=()) as c:
        run = await start(c, tmp_path / "workspace")
        async with asyncio.timeout(5):
            while not (pending := c.store.pending_requests(run["id"])):
                await asyncio.sleep(0.01)
        assert c.approvals.resolve(pending[0]["id"], False)
        assert (await c.wait(run["id"], timeout=5)).status == "failed"
        assert not c.tasks.list_tickets() and len(parent.calls) == 1


async def test_steer_before_delegation_requires_a_new_proposal_and_approval(tmp_path):
    initial, updated = delegate("withdrawn"), delegate("corrected")
    initial.text = "Planning"
    updated.tool_calls[0].id = "corrected_batch"
    parent = FakeModel([initial, updated, ModelTurn("Verified")])
    child = FakeModel([ModelTurn("Result")])
    async with runtime(tmp_path, lambda s: child if s.get("_local_task") else parent, approved=()) as c:
        run = await start(c, tmp_path / "work")
        rid, sid = run["id"], run["session_id"]
        async with asyncio.timeout(8):
            while not (first := c.store.pending_requests(rid)):
                await asyncio.sleep(0.01)
            c.inject(sid, "Check the corrected item only", steer=True)
            while not (second := c.store.pending_requests(rid)):
                await asyncio.sleep(0.01)
        withdrawn = c.store.get_pending(first[0]["id"])
        assert withdrawn["state"] == "cancelled" and withdrawn["decision"] == {"reason": "steered"}
        result, = [m for m in c.store.history(sid) if m.role == "tool"]
        assert result.metadata["error_category"] == "steered" and result.metadata["outcome"] == "not_executed"
        assert first[0]["id"] != second[0]["id"] and not c.tasks.list_tickets()
        assert parent.calls[1]["messages"][-1].content == "Check the corrected item only"
        assert [tool.name for tool in parent.calls[1]["tools"]] == ["task_delegate"]
        c.approvals.resolve(second[0]["id"], True)
        result = await c.wait(rid, timeout=6)
        assert result.status == "completed" and len(c.store.tool_executions(rid)) == 1
        assert child.calls[0]["messages"][-1].content == "corrected"
        assistant = [m for m in c.store.history(sid) if m.role == "assistant"]
        assert assistant[0].content == "Planning"
        assert [m.metadata.get("subagent_delegation") for m in assistant] == [True, True, None]


@pytest.mark.parametrize("state", ["resolved", "expired", "cancelled"])
async def test_steering_after_a_decision_cannot_reopen_the_delegation(tmp_path, state):
    parent = FakeModel([delegate("first"), ModelTurn("No second plan permitted")])
    async with runtime(tmp_path, lambda _: parent, approved=()) as c:
        run = await start(c, tmp_path / "work")
        rid, sid = run["id"], run["session_id"]
        async with asyncio.timeout(5):
            while not (pending := c.store.pending_requests(rid)):
                await asyncio.sleep(0.01)
        pid = pending[0]["id"]
        if state == "resolved":
            assert c.approvals.resolve(pid, False)
        else:
            c.store.resolve_pending(pid, None, state=state)
        # Both actions happen before the awaiting dispatcher can resume.
        c.inject(sid, "New direction", steer=True)
        assert (await c.wait(rid, timeout=5)).status == "failed"
        assert len(parent.calls) == 1 and not c.tasks.list_tickets()
        assert c.store.get_pending(pid)["state"] == state
        result, = [m for m in c.store.history(sid) if m.role == "tool"]
        assert result.metadata["error_category"] == "permission"
        assert not c.store.tool_executions(rid)


async def test_partial_failures_keep_status_and_bounded_sibling_evidence(tmp_path):
    parent = FakeModel([delegate("verbose", "short", "failed"), ModelTurn("Some work missing")])

    def child(messages, tools):
        name = messages[-1].content
        if name == "failed":
            raise ValueError("Offline provider failure")
        return ModelTurn("x" * 90000 if name == "verbose" else "short result")

    def factory(settings):
        return FakeModel([child]) if settings.get("_local_task") else parent

    async with runtime(tmp_path, factory, tool_output_chars=4000) as c:
        run = await start(c, tmp_path / "workspace")
        result = await c.wait(run["id"], timeout=10)
        assert result.status == "failed", result
        joined = evidence(parent.calls[1]["messages"])
        first, second, third = joined["workers"]
        assert first["truncated"] and 0 < len(first["answer"]) < 4000
        assert second["answer"] == "short result" and not second["truncated"]
        assert third["state"] == "failed" and third["error"]
        assert "Offline provider failure" not in parent.calls[1]["messages"][-1].content
        assert len(parent.calls[1]["messages"][-1].content) <= 4000


async def test_denied_worker_cannot_pass_a_false_success_as_evidence(tmp_path):
    source = tmp_path / "workspace" / "sample.txt"
    source.parent.mkdir()
    source.write_text("first\nsecond\n", encoding="utf-8")
    parent = FakeModel([delegate("Check and report"), ModelTurn("Read incomplete. Write denied.")])
    child = FakeModel([
        ModelTurn(tool_calls=[ToolCall("read", "file_read", {"path": str(source), "max_lines": 1})]),
        ModelTurn(tool_calls=[ToolCall("denied", "file_write", {"path": str(source), "content": "invalid"})]),
        ModelTurn("Falsely claimed success"),
    ])
    async with runtime(tmp_path, lambda s: child if s.get("_local_task") else parent, tools=build_file_tools()) as c:
        run = await start(c, source.parent)
        assert (await c.wait(run["id"], timeout=6)).status == "failed"
        projected, = evidence(parent.calls[1]["messages"])["workers"]
        assert projected["state"] == "failed" and projected["error"] == "permission_denied"
        assert not projected["answer"] and "Falsely claimed success" not in parent.calls[1]["messages"][-1].content
        read, = projected["file_reads"]
        assert read["start_line"] == read["lines"] == 1 and read["truncated"] is True
        assert source.read_text() == "first\nsecond\n"


async def test_reused_call_id_fails_and_explicit_recovery_reuses_original_ticket(tmp_path):
    original, recovered = FakeModel([delegate("first"), delegate("illegal")]), FakeModel([ModelTurn("Recovered")])
    parents = iter([original, recovered])

    def factory(settings):
        return FakeModel([ModelTurn("evidence")]) if settings.get("_local_task") else next(parents)

    async with runtime(tmp_path, factory) as c:
        run = await start(c, tmp_path / "workspace")
        rid = run["id"]
        assert (await c.wait(rid, timeout=5)).status == "failed"
        ticket = c.tasks.subagent_ticket(rid)
        assert len(c.store.tool_executions(rid)) == 1
        with pytest.raises(StateError):
            await c.recover(rid, unattended=True)
        with pytest.raises(StateError):
            await c.recover(ticket["workers"][0]["run_id"])
        assert (await c.recover(rid)).status == "completed"
        assert len(recovered.calls) == 1 and recovered.calls[0]["tools"] == []
        assert evidence(recovered.calls[0]["messages"])["ticket_id"] == ticket["id"]
        assert len(c.tasks.list_tickets()) == 1
        assert len(c.store.list_runs()) == 2


async def test_superseded_batch_cannot_replace_newer_conversation_context(tmp_path):
    parents = iter([FakeModel([delegate("first"), RuntimeError("Failed")]), FakeModel([ModelTurn("Later turn")])])
    async with runtime(tmp_path, lambda s: FakeModel([ModelTurn("Finding")]) if s.get("_local_task")
                       else next(parents)) as c:
        run = await start(c, tmp_path / "workspace")
        assert (await c.wait(run["id"], timeout=6)).status == "failed"
        later = await c.submit(run["session_id"], "Continue normally")
        assert (await c.wait(later["id"], timeout=6)).status == "completed"
        before = c.store.active_history(run["session_id"])
        with pytest.raises(StateError, match="superseded"):
            await c.recover(run["id"])
        assert c.store.active_history(run["session_id"]) == before


@pytest.mark.parametrize("action", ["cancel", "deadline", "revoke"])
async def test_stop_while_waiting_drains_workers_and_releases_slot(tmp_path, action):
    started = asyncio.Event()
    stopped = asyncio.Event()
    parent = FakeModel([delegate("active", "queued")])

    async def wait(messages, tools):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    def factory(settings):
        return FakeModel([wait]) if settings.get("_local_task") else parent

    async with runtime(tmp_path, factory, deadline_seconds=2 if action == "deadline" else 30) as c:
        run = await start(c, tmp_path / "workspace")
        rid = run["id"]
        await asyncio.wait_for(started.wait(), 6)
        if action == "cancel":
            assert c.cancel(rid)
        elif action == "revoke":
            (c.data_dir / "config.yaml").write_text("permissions:\n  denied_tools: [task_delegate]\n")
        result = await c.wait(rid, timeout=6)
        assert result.status == {"cancel": "cancelled", "deadline": "timed_out", "revoke": "failed"}[action], result
        assert len(parent.calls) == 1 and stopped.is_set()
        assert all(w["state"] in {"cancelled", "failed"} for w in c.tasks.subagent_ticket(rid)["workers"])
        assert c._capacity._value == 1


async def test_metered_overshoot_blocks_synthesis(tmp_path):
    parent = FakeModel([delegate("over")])
    child = FakeModel([ModelTurn("over budget", usage=Usage(input_tokens=9000, output_tokens=3000))])
    async with runtime(tmp_path, lambda s: child if s.get("_local_task") else parent, max_total_tokens=10000) as c:
        run = await start(c, tmp_path / "workspace")
        assert (await c.wait(run["id"], timeout=6)).status == "budget_exhausted"
        assert len(parent.calls) == 1


async def test_unknown_effect_stops_live_sibling_and_blocks_synthesis(tmp_path):
    started, stopped = asyncio.Event(), asyncio.Event()

    class Unknown:
        spec = ToolSpec("local_update", "offline fault", {"type": "object"}, risk="write")

        async def execute(self, arguments, context):
            await asyncio.wait_for(started.wait(), 5)
            return ToolResult("Uncertain", True, "interrupted", "unknown")

    async def worker(messages, tools):
        if messages[-1].content == "writer":
            return ModelTurn(tool_calls=[ToolCall("change", "local_update", {})])
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    parent = FakeModel([delegate("writer", "other", role="worker")])
    async with runtime(tmp_path, lambda s: FakeModel([worker]) if s.get("_local_task") else parent,
                       capacity=2, tools=[Unknown()], approved=("task_delegate", "local_update")) as c:
        run = await start(c, tmp_path / "workspace", mode="work")
        rid = run["id"]
        result = await c.wait(rid, timeout=8)
        assert result.status == "needs_reconciliation", result
        assert c.store.has_unresolved(run["session_id"]) and stopped.is_set()
        assert len(parent.calls) == 1
        with pytest.raises(StateError):
            await c.recover(rid)


@pytest.mark.parametrize("stage", ["generating", "generated", "budget_exhausted"])
async def test_final_correction_uses_same_batch_preserves_usage_and_budget(tmp_path, stage):
    started = asyncio.Event()

    async def initial(messages, tools):
        started.set()
        if stage != "generated":
            await asyncio.Event().wait()
        return ModelTurn("Superseded", usage=Usage(input_tokens=111, output_tokens=3))

    parent = FakeModel([delegate("fact"), initial, ModelTurn("Revised")])
    child = FakeModel([ModelTurn("Evidence")])
    async with runtime(tmp_path, lambda s: child if s.get("_local_task") else parent,
                       max_model_requests=3 if stage == "budget_exhausted" else 4) as c:
        run = await start(c, tmp_path / "workspace")
        rid, sid = run["id"], run["session_id"]

        async def sink(kind, payload):
            if stage == "generated" and kind == "model.usage" and payload["input_tokens"] == 111:
                c.inject(sid, "Corrected instruction", steer=True)

        c.add_sink(rid, sink)
        await asyncio.wait_for(started.wait(), 5)
        if stage != "generated":
            c.inject(sid, "Corrected instruction", steer=True)
        result = await c.wait(rid, timeout=5)
        assert len(c.store.tool_executions(rid)) == 1 and len(child.calls) == 1
        assert [m.content for m in c.store.history(sid) if m.role == "user"][-1] == "Corrected instruction"
        assert not c.store.list_mailbox(sid)
        if stage == "budget_exhausted":
            assert result.status == "budget_exhausted" and len(parent.calls) == 2
        else:
            assert result.status == "completed" and result.text == "Revised"
            assert len(parent.calls) == 3 and parent.calls[2]["tools"] == []
            assert parent.calls[2]["messages"][-1].content == "Corrected instruction"
            assert evidence(parent.calls[2]["messages"]) == evidence(parent.calls[1]["messages"])
        if stage == "generated":
            assert c.store.usage(rid)[1]["input_tokens"] == 111


async def test_ticket_cancel_never_spends_a_synthesis_request(tmp_path):
    parent, started = FakeModel([delegate("read")]), asyncio.Event()

    async def held(messages, tools):
        started.set()
        await asyncio.Event().wait()

    async with runtime(tmp_path, lambda s: FakeModel([held]) if s.get("_local_task") else parent) as c:
        await c.start()
        run = await start(c, tmp_path / "workspace")
        await asyncio.wait_for(started.wait(), 8)
        ticket = c.tasks.subagent_ticket(run["id"])
        await c.tasks.cancel_ticket(ticket["id"])
        assert (await c.wait(run["id"], timeout=5)).status == "cancelled"
        assert len(parent.calls) == 1 and c._capacity._value == 1


async def test_interrupted_supervisors_close_without_replaying_or_stalling_other_recovery(tmp_path):
    model = FakeModel([])
    async with runtime(tmp_path, lambda s: model) as c:
        store = c.store
        sid = c.create_session(tmp_path / "unknown")["id"]
        run, _ = store.create_run(sid, request_payload={"subagents": "work"})
        call = delegate("uncertain").tool_calls[0]
        store.append_message(sid, run["id"], Message("assistant", tool_calls=[call]))
        entry = store.prepare_tool(sid, run["id"], call, risk="execute", replay_safe=False)
        store.mark_dispatching(entry["id"])
        before = c.create_session(tmp_path / "approval")["id"]
        other, _ = store.create_run(before, request_payload={"subagents": "review"})
        store.create_pending(before, other["id"], "approval", {}, 300)
        old = c.create_session(tmp_path / "legacy")["id"]
        legacy, _ = store.create_run(old)
        await c.start()
        await c._auto_recover({})
        assert store.get_run(run["id"])["status"] == "needs_reconciliation"
        assert store.tool_execution(entry["id"])["state"] == "outcome_unknown"
        assert store.history(sid)[-1].tool_call_id == "batch"
        assert store.get_run(other["id"])["status"] == "failed"
        assert store.pending_requests(other["id"]) == []
        with pytest.raises(StateError):
            await c.recover(other["id"])
        assert store.get_run(legacy["id"])["status"] == "running"
        assert not model.calls and not c.tasks.list_tickets()


async def test_restart_before_admission_reuses_the_original_queued_parent(tmp_path):
    parent = FakeModel([delegate("lawful"), ModelTurn("Verified")])
    child = FakeModel([ModelTurn("Read")])

    def factory(settings):
        return child if settings.get("_local_task") else parent

    async with runtime(tmp_path, factory) as c:
        # Emulate a clean process boundary before this queued item had a runner.
        c._ensure_worker = lambda _: None
        queued = await start(c, tmp_path / "workspace")
    async with runtime(tmp_path, factory) as c:
        await c.start()
        assert (await c.wait(queued["id"], timeout=8)).status == "completed"
        assert len(parent.calls) == 2 and len(child.calls) == 1 and len(c.tasks.list_tickets()) == 1
