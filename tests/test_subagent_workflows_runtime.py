"""Advanced delegation stays opt-in, bound to the original run and its approved plan."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from test_auto_memory_runtime import runtime as memory_runtime
from test_auto_memory_runtime import submit_and_drain
from test_subagent_cli import runtime as terminal_runtime
from test_subagent_pool import turns
from test_subagent_runtime import delegate, evidence, runtime

from aster.domain import ModelTurn, ToolCall
from aster.engine import FakeModel
from aster.state import StateError
from aster.tools.files import build_file_tools


async def submit(c, root, mode="review", **options):
    sid = c.create_session(root)["id"]
    return await c.submit(sid, "Investigate", subagents=mode, subagent_options=options)


async def pending(c, rid):
    async with asyncio.timeout(6):
        while not (items := c.store.pending_requests(rid)):
            await asyncio.sleep(0.02)
    return items[0]["id"]


async def test_excess_verifier_is_rejected_before_approval(tmp_path):
    parent = FakeModel([delegate("A", "B", "C", "D")])
    async with runtime(tmp_path, lambda _: parent, approved=()) as c:
        (c.data_dir / "config.yaml").write_text("local_tasks:\n  max_workers_per_ticket: 4\n")
        rid = (await submit(c, tmp_path / "work", verify=True))["id"]
        result = await c.wait(rid, timeout=6)
        assert result.status == "failed" and "Reserve one worker slot" in result.error
        assert not c.store.tool_executions(rid) and not c.tasks.list_tickets()
        assert all(e["type"] != "approval.requested" for e in c.store.events(run_id=rid))


@pytest.mark.parametrize("cap", [5, 6])
async def test_deferred_verifier_and_queued_reader_both_have_reserved_shares(tmp_path, cap):
    parent = FakeModel([delegate("A", "B"), ModelTurn("Reviewed")])
    children = iter([FakeModel(turns(2)), FakeModel([ModelTurn("B result")])])
    verifier = FakeModel([ModelTurn("Independent comparison")])

    def factory(s):
        binding = s.get("_local_task")
        if not binding:
            return parent
        return verifier if binding["is_verifier"] else next(children)

    async with runtime(tmp_path, factory, capacity=1, tools=build_file_tools(),
                       max_model_requests=cap, max_iterations=cap) as c:
        run = await submit(c, tmp_path / "work", verify=True)
        outcome = await c.wait(run["id"], timeout=8)
        ticket = c.tasks.subagent_ticket(run["id"])
        assert outcome.status == ("completed" if cap == 6 else "failed"), (outcome, ticket)
        assert len(verifier.calls) == 1 and "B result" in verifier.calls[0]["messages"][-1].content
        assert "task_delegate" not in [tool.name for tool in verifier.calls[0]["tools"]]
        workers = ticket["workers"]
        assert [len(c.store.usage(w["run_id"])) for w in workers] == [cap-4, 1, 1]
        assert len(c.store.usage(run["id"])) == 2
        assert evidence(parent.calls[-1]["messages"])["workers"][-1]["is_verifier"]


@pytest.mark.parametrize("choice", ["direct", "ordinary_then_delegate", "mixed", "write"])
async def test_auto_can_delegate_readers_or_workers_in_a_separate_call(tmp_path, choice):
    read = ModelTurn(tool_calls=[ToolCall("list", "directory_list", {"path": "."})])
    planned = delegate("Inspect")
    if choice == "mixed":
        planned.tool_calls.append(read.tool_calls[0])
    if choice == "write":
        planned = delegate("Write", role="worker")
    parent = FakeModel({"direct": [read, ModelTurn("Single")],
                        "ordinary_then_delegate": [read, planned, ModelTurn("Final")],
                        "mixed": [planned], "write": [planned, ModelTurn("Final")]}[choice])
    worker = FakeModel([ModelTurn("Evidence")])
    async with runtime(tmp_path, lambda s: worker if s.get("_local_task") else parent, tools=build_file_tools()) as c:
        rid = (await submit(c, tmp_path / "data", mode="auto"))["id"]
        outcome = await c.wait(rid, timeout=6)
        assert {"directory_list", "task_delegate"} <= {spec.name for spec in parent.calls[0]["tools"]}
        if choice in {"ordinary_then_delegate", "write"}:
            assert outcome.status == "completed" and len(worker.calls) == 1
            assert len(parent.calls) == (3 if choice == "ordinary_then_delegate" else 2)
            assert [tool.name for tool in parent.calls[-1]["tools"]] == ["task_delegate"]
            assigned, = c.tasks.subagent_ticket(rid)["workers"]
            assert assigned["role"] == ("reader" if choice == "ordinary_then_delegate" else "worker")
        else:
            assert not c.tasks.list_tickets() and not worker.calls
            assert outcome.status == ("completed" if choice == "direct" else "failed")
            assert len(c.store.tool_executions(rid)) == int(choice == "direct")


async def test_auto_without_batch_preserves_human_memory_capture(tmp_path):
    async with memory_runtime(tmp_path) as (c, gates, extracts):
        run = await submit_and_drain(c, c.create_session(tmp_path), subagents="auto")
        assert run["status"] == "completed" and len(gates) == len(extracts) == 1


@pytest.mark.parametrize("mutate_hook", [False, True])
async def test_edited_plan_uses_new_digest_and_preserves_original_transcript(tmp_path, mutate_hook):
    parent = FakeModel([delegate("Old"), ModelTurn("Done")])
    child = FakeModel([ModelTurn("Finding")])
    async with runtime(tmp_path, lambda s: child if s.get("_local_task") else parent) as c:
        if mutate_hook:
            original = c._build_engine

            class Hook:
                async def run(self, name, payload, context):
                    if name == "PreToolUse" and payload["arguments"]["goal"] == "Changed":
                        payload["arguments"]["goal"] = "Hook changed it again"
                    return SimpleNamespace(allow=True)

            async def build(*args, **kwargs):
                engine, services, resources = await original(*args, **kwargs)
                services["hooks"] = Hook()
                return engine, services, resources

            c._build_engine = build
        run = await submit(c, tmp_path / "workspace", edit_plan=True, profiles=["explorer"])
        rid = run["id"]
        pid = await pending(c, rid)
        with pytest.raises(ValueError):
            c.approvals.approve_plan(pid, delegate("Bad", role="worker").tool_calls[0].arguments)
        edited = delegate("Corrected").tool_calls[0].arguments
        edited["goal"] = "Changed"
        edited["workers"][0]["profile"] = "explorer"
        assert c.approvals.approve_plan(pid, edited)
        with pytest.raises(StateError):
            c.approvals.approve_plan(pid, edited)
        outcome = await c.wait(rid, timeout=6)
        if mutate_hook:
            assert outcome.status == "failed" and not c.tasks.list_tickets() and not child.calls
            assert not c.store.tool_executions(rid)
        else:
            assert outcome.status == "completed", outcome
            assert child.calls[0]["messages"][-1].content == "Corrected"
            assert "Trace relevant definitions" in child.calls[0]["system"]
            ledger, = c.store.tool_executions(rid)
            assert ledger["arguments"] == edited
            assert ledger["arguments_hash"] == c.store.get_pending(pid)["decision"]["arguments_hash"]
            assert ledger["arguments_hash"] != c.store.get_pending(pid)["payload"]["arguments_hash"]
            assert c.store.history(run["session_id"])[1].tool_calls[0].arguments["workers"][0]["goal"] == "Old"
            result = evidence(parent.calls[-1]["messages"])
            assert result["approved_goal"] == "Changed" and result["workers"][0]["approved_goal"] == "Corrected"


async def test_followup_uses_one_new_assignment_and_keeps_history_human(tmp_path):
    first = FakeModel([delegate("Investigate"), ModelTurn("First")])
    revised = delegate("Inspect again")
    revised.tool_calls[0].id = "followup"
    second = FakeModel([revised, ModelTurn("Second")])
    parents = iter([first, second])
    async with runtime(tmp_path, lambda s: FakeModel([ModelTurn("Earlier detail")]) if s.get("_local_task")
                       else next(parents)) as c:
        old = await submit(c, tmp_path / "work")
        assert (await c.wait(old["id"], timeout=6)).status == "completed"
        worker, = c.tasks.subagent_ticket(old["id"])["workers"]
        follow = {"run_id": old["id"], "worker_id": worker["id"]}
        new = await c.submit(old["session_id"], "Double check", subagents="review", subagent_options={"followup": follow})
        assert (await c.wait(new["id"], timeout=6)).status == "completed"
        assert "Earlier detail" in second.calls[0]["messages"][-1].content
        assert [m.content for m in c.store.history(old["session_id"]) if m.role == "user"][-1] == "Double check"
        new_worker, = c.tasks.subagent_ticket(new["id"])["workers"]
        assert new_worker["session_id"] != worker["session_id"]


@pytest.mark.parametrize("remote", [False, True])
async def test_cli_edits_exact_plan_and_offers_worker_profile(tmp_path, monkeypatch, remote):
    plan = delegate("Revised").tool_calls[0].arguments
    plan["workers"][0]["profile"] = "researcher"
    answers = iter(["e", json.dumps(plan), "y"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    async with terminal_runtime(tmp_path, monkeypatch, remote, role="reader") as (run, c, _, child):
        assert await run("--subagents", "review", "--edit-plan", "--profile", "researcher", "--json", "Inspect") == 0
        assert child.calls[0]["messages"][-1].content == "Revised"
        assert c.tasks.list_tickets()[0]["workers"][0]["profile"] == "researcher"


async def test_duplicate_edited_write_targets_can_be_corrected_without_spending_requests(tmp_path):
    workspace = tmp_path / "workspace"
    parent = FakeModel([delegate("Investigate"), ModelTurn("Checked")])

    def write(messages, tools):
        return ModelTurn(tool_calls=[ToolCall("save", "file_write", {
            "path": messages[-1].content, "content": "Temporary offline fixture",
        })])

    def factory(settings):
        return FakeModel([write, ModelTurn("Saved")]) if settings.get("_local_task") else parent

    async with runtime(tmp_path, factory, tools=build_file_tools(), approved=("task_delegate", "file_write")) as c:
        run = await submit(c, workspace, mode="work", edit_plan=True)
        rid = run["id"]
        pid = await pending(c, rid)
        proposed = delegate("One", "Two", role="worker").tool_calls[0].arguments
        first, second = proposed["workers"]
        first["required_writes"], second["required_writes"] = ["Output.txt"], [str(workspace / "output.TXT")]
        before = c.store.run_budget(rid)
        with pytest.raises(ValueError):
            c.approvals.approve_plan(pid, proposed)
        assert c.store.run_budget(rid) == before and before["model_requests"] == 1
        assert c.store.get_pending(pid)["state"] == "pending"
        assert not c.tasks.list_tickets() and not c.store.tool_executions(rid)
        for worker, name in zip((first, second), ("first.txt", "second.txt"), strict=True):
            worker["goal"] = str(workspace / name)
            worker["required_writes"] = [worker["goal"]]
        assert c.approvals.approve_plan(pid, proposed)
        assert (await c.wait(rid, timeout=8)).status == "completed"
        assert (workspace / "first.txt").read_text() == (workspace / "second.txt").read_text()
        assert not (workspace / "Output.txt").exists()
        assert len(c.tasks.list_tickets()) == len(c.store.tool_executions(rid)) == 1


async def test_revoke_during_plan_review_prevents_worker_admission(tmp_path):
    parent = FakeModel([delegate("Inspect")])
    async with runtime(tmp_path, lambda _: parent) as c:
        run = await submit(c, tmp_path / "workspace", edit_plan=True)
        rid = run["id"]
        pid = await pending(c, rid)
        (c.data_dir / "config.yaml").write_text("permissions:\n  denied_tools: [task_delegate]\n")
        assert c.approvals.approve_plan(pid, delegate("Revised").tool_calls[0].arguments)
        assert (await c.wait(rid, timeout=6)).status == "failed"
        assert not c.tasks.list_tickets() and len(parent.calls) == 1
        assert all(e["state"] == "failed_no_effect" for e in c.store.tool_executions(rid))


@pytest.mark.parametrize("corrupt", [False, True])
async def test_explicit_recovery_reuses_only_the_approved_edited_plan(tmp_path, corrupt):
    parent = FakeModel([delegate("Unapproved"), RuntimeError("Interrupted synthesis")])
    child, recovered = FakeModel([ModelTurn("Checked")]), FakeModel([ModelTurn("Complete")])
    models = iter([parent, recovered])
    async with runtime(tmp_path, lambda s: child if s.get("_local_task") else next(models)) as c:
        run = await submit(c, tmp_path / "workspace", edit_plan=True)
        rid = run["id"]
        assert c.approvals.approve_plan(await pending(c, rid), delegate("Edited goal").tool_calls[0].arguments)
        assert (await c.wait(rid, timeout=6)).status == "failed"
        if corrupt:
            with c.store.transaction() as db:
                db.execute("UPDATE tool_executions SET result_json='{}' WHERE run_id=?", (rid,))
            with pytest.raises(StateError):
                await c.recover(rid)
            assert not recovered.calls
        else:
            assert (await c.recover(rid)).status == "completed"
            assert evidence(recovered.calls[0]["messages"])["workers"][0]["approved_goal"] == "Edited goal"
            assert recovered.calls[0]["tools"] == []
        assert len(child.calls) == len(c.store.tool_executions(rid)) == 1
