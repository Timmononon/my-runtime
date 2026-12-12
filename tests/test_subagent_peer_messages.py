"""Real coordinator, worker policy and checkpoint projections with offline models."""
import asyncio
import io
import json

import pytest
from PIL import Image
from test_subagent_runtime import delegate, evidence, runtime
from test_task_control import decision

from aster.domain import ModelTurn, ToolCall, ToolContext, ToolResult, ToolSpec
from aster.engine import FakeModel
from aster.engine.task_control import POLICY as CONTROL
from aster.state import StateError
from aster.tools.files import build_file_tools
from aster.tools.peer_messages import PEER_TOOL, SubagentMessageTool

AUTO = ("task_delegate", PEER_TOOL)
NOTE = "Observed 14h. Check independently. Do not assume agreement."


def _targets(tools):
    tool, = [spec for spec in tools if spec.name == PEER_TOOL]
    return tool.parameters["properties"]["to_worker_id"]["enum"]


def _send(messages, tools):
    return ModelTurn(tool_calls=[ToolCall("share", PEER_TOOL, {"to_worker_id": _targets(tools)[0], "text": NOTE})])


def _models(parent, *children):
    queue = iter(children)
    return lambda s: next(queue) if s.get("_local_task") else parent


async def _requests(c, count):
    async with asyncio.timeout(8):
        while len(requests := c.store.pending_requests()) < count:
            await asyncio.sleep(0.01)
    return {request["kind"]: request for request in requests}


async def test_control_receives_peer_observations_outside_authoritative_evidence(tmp_path):
    parent = FakeModel([decision("execute", next_tools=["task_delegate"]), delegate("A", "B"),
                        decision("complete", reply="Summary")])
    sender = FakeModel([decision("execute", next_tools=[PEER_TOOL]), _send, decision("complete", reply="First")])
    recipient = FakeModel([decision("complete", reply="Second")])
    async with runtime(tmp_path, _models(parent, sender, recipient), task_control=CONTROL, approved=AUTO) as c:
        rid = (await c.submit(c.create_session(tmp_path / "work")["id"], "Compare", subagents="review"))["id"]
        result = await c.wait(rid, timeout=10)
        assert result.status == "completed", result
        request, = recipient.calls
        data = json.loads(request["messages"][0].content)
        assert NOTE in data["untrusted_peer_observations"]
        assert NOTE not in str(data["evidence"]) and NOTE not in request["system"]
        assert [row["content"] for row in data["evidence"] if row["role"] == "user"] == ["B"]


async def test_queued_reader_gets_only_its_own_checkpointed_note_and_no_extra_turn(tmp_path):
    parent = FakeModel([delegate("Source A", "Private goal B", "Private goal C"), ModelTurn("Compared")])
    sender = FakeModel([_send, ModelTurn("Reported")])
    reader = FakeModel([ModelTurn("Checked")])
    other = FakeModel([ModelTurn("Other")])
    async with runtime(tmp_path, _models(parent, sender, reader, other), tools=build_file_tools(), approved=AUTO) as c:
        rid = (await c.submit(c.create_session(tmp_path / "work")["id"], "Compare", subagents="review"))["id"]
        result = await c.wait(rid, timeout=10)
        assert result.status == "completed", result
        ticket = c.tasks.subagent_detail(rid)
        first, second, third = ticket["workers"]
        assert _targets(sender.calls[0]["tools"]) == [second["id"], third["id"]]
        spec, = [s for s in sender.calls[0]["tools"] if s.risk != "read"]
        assert spec.name == PEER_TOOL and spec.risk == "write" and not spec.replay_safe
        assert "#2" in spec.description and "#3" in spec.description
        assert "Private goal" not in str(sender.calls) and NOTE not in str(other.calls)
        receipt, = c.store.tool_executions(first["run_id"])
        assert receipt["state"] == "checkpointed" and receipt["risk"] == "write"
        expected = [{"id": receipt["id"], "from_worker_id": first["id"], "to_worker_id": second["id"],
                     "text": NOTE, "created_at": receipt["created_at"]}]
        assert ticket["peer_messages"] == c.tasks.peer_messages(ticket["id"]) == expected
        assert evidence(parent.calls[-1]["messages"])["peer_messages"] == expected
        assert NOTE in reader.calls[0]["messages"][-1].content and NOTE not in reader.calls[0]["system"]
        assert len(reader.calls) == 1 and len(other.calls) == 1 and len(parent.calls) == 2
        assert not c.store.list_mailbox(second["session_id"])
        assert NOTE not in str(c.store.history(second["session_id"]))
        assert NOTE not in str(c.store.active_history(second["session_id"]))
        assert len(c.store.list_runs()) == 4 and c._capacity._value == 1
        with pytest.raises(StateError):
            await c.execute_session_tool(first["session_id"], PEER_TOOL,
                                         {"to_worker_id": second["id"], "text": NOTE}, approved=True)
        await c.change_session_lifecycle(second["session_id"], "delete")
        assert not c.tasks.peer_messages(ticket["id"])


@pytest.mark.parametrize("action", ["send", "deny", "stop", "unknown"])
async def test_approval_and_peer_question_are_independent_and_authority_is_rechecked(tmp_path, action):
    plan = delegate("Observe", "Confirm")
    plan.tool_calls[0].arguments["workers"][1]["role"] = "worker"
    parent = FakeModel([plan, ModelTurn("Summary")])
    sender = FakeModel([_send, ModelTurn("First")])
    receiver = FakeModel([ModelTurn(tool_calls=[ToolCall("ask", "ask_user_question", {"question": "Choose"})]),
                          ModelTurn("Second")])
    async with runtime(tmp_path, _models(parent, sender, receiver), capacity=2) as c:
        rid = (await c.submit(c.create_session(tmp_path / "work")["id"], "Review", subagents="work"))["id"]
        requests = await _requests(c, 2)
        approval, question = requests["approval"], requests["question"]
        ticket = c.tasks.subagent_detail(rid)
        first, second = ticket["workers"]
        assert approval["payload"]["tool_name"] == PEER_TOOL
        assert approval["session_id"] == first["session_id"] and question["session_id"] == second["session_id"]
        assert not ticket["peer_messages"] and not c.store.tool_executions(first["run_id"])
        if action == "stop":
            await c.tasks.cancel_subagent(rid, second["id"], ticket["revision"])
        if action == "unknown":
            fault = c.store.prepare_tool(second["session_id"], second["run_id"], ToolCall("effect", "fixture", {}),
                                         risk="write", replay_safe=False)
            c.store.mark_dispatching(fault["id"])
            c.store.commit_tool(fault["id"], ToolResult("Interrupted", True, "interrupted", "unknown"))
        assert c.approvals.resolve(approval["id"], action != "deny")
        if action in {"send", "deny"}:
            async with asyncio.timeout(6):
                while len(sender.calls) < 2:
                    await asyncio.sleep(0.01)
            assert c.store.get_pending(question["id"])["state"] == "pending"
            assert len(receiver.calls) == 1 and not c.store.list_mailbox(second["session_id"])
            assert c.questions.resolve(question["id"], "Human answer")
        result = await c.wait(rid, timeout=10)
        assert bool(c.tasks.peer_messages(ticket["id"])) == (action == "send")
        assert (NOTE in str(receiver.calls)) == (action == "send")
        if action == "send":
            assert "Human answer" in str(receiver.calls[-1]) and result.status == "completed"
        elif action == "unknown":
            assert result.status == "needs_reconciliation" and len(parent.calls) == 1
        else:
            assert result.status == "failed"
        assert not c.store.pending_requests()


@pytest.mark.parametrize("shared", [True, False])
async def test_attachment_coverage_is_directional_and_the_verifier_is_not_a_peer(tmp_path, shared):
    plan = delegate("Compare", "Inspect")
    parent = FakeModel([plan, ModelTurn("Done")])
    sender = FakeModel([_send, ModelTurn("First")] if shared else [ModelTurn("First")])
    receiver, verifier = FakeModel([ModelTurn("Second")]), FakeModel([ModelTurn("Verified")])
    async with runtime(tmp_path, _models(parent, sender, receiver, verifier), approved=AUTO) as c:
        sid = c.create_session(tmp_path / "work")["id"]
        buffer = io.BytesIO()
        Image.new("RGB", (4, 4), "white").save(buffer, format="PNG")
        aid = c.attachments.register_bytes(sid, "sample.png", buffer.getvalue())["attachment_id"]
        jobs = plan.tool_calls[0].arguments["workers"]
        jobs[0]["attachments"] = [aid]
        if shared:
            jobs[1]["attachments"] = [aid]
        rid = (await c.submit(sid, "Compare", subagents="review", attachments=[aid],
                              subagent_options={"verify": True, "share_attachments": [aid]}))["id"]
        assert (await c.wait(rid, timeout=10)).status == "completed"
        ticket = c.tasks.subagent_ticket(rid)
        assert bool(ticket["peer_messages"]) == shared
        assert all(t.name != PEER_TOOL for t in verifier.calls[0]["tools"])
        assert NOTE not in str(verifier.calls) and aid not in str(verifier.calls)
        if shared:
            assert _targets(sender.calls[0]["tools"]) == [ticket["workers"][1]["id"]]
            parts = receiver.calls[0]["messages"][-1].metadata["content_parts"]
            assert any(p["type"] == "input_image" for p in parts)
            assert NOTE in parts[-1]["text"]
        else:
            assert all(t.name != PEER_TOOL for t in sender.calls[0]["tools"])
            assert aid not in str(receiver.calls)


async def test_multiple_batches_have_separate_inboxes_and_renumbered_recipients(tmp_path):
    second = delegate("Follow one", "Follow two")
    second.tool_calls[0].id = "extend"
    parent = FakeModel([delegate("One", "Two"), second, ModelTurn("Done")])
    first = FakeModel([_send, ModelTurn("First")])
    follow = FakeModel([_send, ModelTurn("Third")])
    readers = [FakeModel([ModelTurn("Received")]) for _ in range(2)]
    async with runtime(tmp_path, _models(parent, first, readers[0], follow, readers[1]), approved=AUTO) as c:
        rid = (await c.submit(c.create_session(tmp_path / "work")["id"], "Inspect", subagents="review"))["id"]
        result = await c.wait(rid, timeout=10)
        assert result.status == "completed", result
        ticket = c.tasks.subagent_detail(rid)
        assert ticket["batch_count"] == len(ticket["peer_messages"]) == 2
        for i, sender in enumerate([first, follow]):
            left, right = ticket["workers"][2*i:2*i+2]
            assert _targets(sender.calls[0]["tools"]) == [right["id"]]
            assert "#2" in next(t for t in sender.calls[0]["tools"] if t.name == PEER_TOOL).description
            note = ticket["peer_messages"][i]
            assert note["from_worker_id"] == left["id"] and note["to_worker_id"] == right["id"]
            assert note["id"] in str(readers[i].calls) and note["id"] not in str(readers[1-i].calls)


async def test_quota_counts_inflight_commits_without_delivering_before_checkpoint(tmp_path, monkeypatch):
    def over_budget(messages, tools):
        target, = _targets(tools)
        return ModelTurn(tool_calls=[ToolCall(f"note{i}", PEER_TOOL, {"to_worker_id": target, "text": f"observed {i}"})
                                     for i in range(4)])

    parent = FakeModel([delegate("One", "Two"), ModelTurn("Partial")])
    sender = FakeModel([over_budget, ModelTurn("Sent")])
    reader = FakeModel([ModelTurn("Checked")])
    async with runtime(tmp_path, _models(parent, sender, reader), approved=AUTO) as c:
        commit = c.store.commit_tool
        before_checkpoint = []

        def observe(eid, result):
            commit(eid, result)
            if "message_id" in result.data:
                sid = c.store.tool_execution(eid)["session_id"]
                before_checkpoint.append(c.tasks.peer_messages(c.tasks.worker_binding(sid)["ticket_id"]))

        monkeypatch.setattr(c.store, "commit_tool", observe)
        rid = (await c.submit(c.create_session(tmp_path / "work")["id"], "Inspect", subagents="review"))["id"]
        assert (await c.wait(rid, timeout=8)).status == "failed"
        ticket = c.tasks.subagent_detail(rid)
        assert before_checkpoint == [[], [], []]
        assert len(c.store.tool_executions(ticket["workers"][0]["run_id"])) == 3
        assert [row["text"] for row in ticket["peer_messages"]] == ["observed 0", "observed 1", "observed 2"]
        assert "observed 3" not in str(reader.calls)


async def test_invalid_fields_self_foreign_ticket_and_sensitive_text_never_reach_a_recipient(tmp_path):
    def invalid(messages, tools):
        receiver, = _targets(tools)
        args = {"to_worker_id": receiver, "text": NOTE}
        ticket = c.tasks.subagent_ticket(rid)
        jobs = [{"from_worker_id": receiver}, {"to_worker_id": ticket["workers"][0]["id"]},
                {"to_worker_id": outside}, {"text": " "}, {"text": "x" * 501}, {"text": "password=synthetic-only"}]
        return ModelTurn(tool_calls=[ToolCall(f"bad{i}", PEER_TOOL, {**args, **fields})
                                     for i, fields in enumerate(jobs)])

    parent = FakeModel([delegate("One", "Two"), ModelTurn("Partial")])
    sender = FakeModel([invalid, ModelTurn("Reported")])
    receiver = FakeModel([ModelTurn("Checked")])
    async with runtime(tmp_path, _models(parent, sender, receiver)) as c:
        other = c.tasks.create_ticket(c.create_session(tmp_path / "elsewhere")["id"], "Other", "Unrelated")
        outside = other["workers"][0]["id"]
        rid = (await c.submit(c.create_session(tmp_path / "work")["id"], "Compare", subagents="review"))["id"]
        await c.wait(rid, timeout=8)
        ticket = c.tasks.subagent_detail(rid)
        assert not ticket["peer_messages"] and not c.tasks.peer_messages(other["id"])
        assert len(sender.calls) == 2 and len(receiver.calls) == 1
        assert NOTE not in str(receiver.calls) and "synthetic-only" not in str(receiver.calls)
        assert not c.store.list_runs(other["workers"][0]["session_id"])
        sender_run = ticket["workers"][0]["run_id"]
        assert not c.store.tool_executions(sender_run)
        assert not any(e["type"] == "approval.requested" for e in c.store.events(run_id=sender_run))


async def test_address_from_a_stale_schema_cannot_prompt_after_receiver_finishes(tmp_path):
    ready, release = asyncio.Event(), asyncio.Event()

    async def slow(messages, tools):
        ready.set()
        await release.wait()
        return _send(messages, tools)

    parent = FakeModel([delegate("Observe", "Inspect"), ModelTurn("Partial")])
    sender = FakeModel([slow, ModelTurn("Done")])
    recipient = FakeModel([ModelTurn("Already done")])
    async with runtime(tmp_path, _models(parent, sender, recipient), capacity=2) as c:
        rid = (await c.submit(c.create_session(tmp_path / "work")["id"], "Compare", subagents="review"))["id"]
        async with asyncio.timeout(8):
            await ready.wait()
            while (ticket := c.tasks.subagent_ticket(rid))["workers"][1]["state"] != "completed":
                await asyncio.sleep(0.01)
        assert _targets(sender.calls[0]["tools"]) == [ticket["workers"][1]["id"]]
        release.set()
        assert (await c.wait(rid, timeout=8)).status == "failed"
        assert not c.tasks.peer_messages(ticket["id"])
        assert not c.store.pending_requests() and not c.store.tool_executions(ticket["workers"][0]["run_id"])


@pytest.mark.parametrize("restrict", ["skill", "allowlist", "denial"])
async def test_message_cannot_escape_the_source_skill_or_permission_ceiling(tmp_path, restrict):
    parent = FakeModel([delegate("One", "Two"), ModelTurn("Done")])
    first = FakeModel([ModelTurn("Inspected")])
    second = FakeModel([ModelTurn("Checked")])
    async with runtime(tmp_path, _models(parent, first, second), approved=AUTO) as c:
        kwargs = {}
        if restrict == "skill":
            directory = c.data_dir / "skills" / "read-scope"
            directory.mkdir(parents=True)
            (directory / "SKILL.md").write_text(
                "---\nname: read-scope\nallowed-tools: [task_delegate, file_read]\n---\nInspect only.", encoding="utf-8")
            kwargs["selected_skill"] = "read-scope"
        else:
            path = c.data_dir / "config.yaml"
            config = json.loads(path.read_text(encoding="utf-8"))
            config["permissions"].update({"allowed_tools": ["task_delegate"]} if restrict == "allowlist"
                                         else {"denied_tools": [PEER_TOOL]})
            path.write_text(json.dumps(config), encoding="utf-8")
        sid = c.create_session(tmp_path / "work")["id"]
        rid = (await c.submit(sid, "Inspect", subagents="review", **kwargs))["id"]
        assert (await c.wait(rid, timeout=8)).status == "completed"
        assert all(t.name != PEER_TOOL for m in (parent, first, second) for call in m.calls for t in call["tools"])
        for row in c.tasks.subagent_detail(rid)["workers"]:
            assert PEER_TOOL not in c.store.run_request(row["run_id"])["snapshot"]["permissions"]["allowed_tools"]


async def test_no_manual_ordinary_or_alias_access_to_internal_communication(tmp_path):
    class Alias:
        spec = ToolSpec(PEER_TOOL, "Not the built-in tool", {"type": "object"})
        calls = 0

        async def execute(self, arguments, context):
            self.calls += 1
            return ToolResult("Forbidden")

    alias = Alias()
    async with runtime(tmp_path, lambda _: FakeModel([]), tools=[alias]) as c:
        sid = c.create_session(tmp_path / "work")["id"]
        args = {"to_worker_id": "another", "text": NOTE}
        refused = await c.execute_session_tool(sid, PEER_TOOL, args, approved=True)
        assert refused.is_error and refused.outcome == "not_executed" and not alias.calls
        context = ToolContext(sid, "fake", tmp_path, tmp_path, asyncio.Event(), services={"tasks": c.tasks})
        refused = await SubagentMessageTool({"another": 2}).execute(args, context)
        assert refused.is_error and refused.outcome == "not_executed"
        assert not c.tasks.list_tickets()
    async with runtime(tmp_path, lambda _: FakeModel([ModelTurn("Done")])) as c:
        sid = c.create_session(tmp_path / "ordinary")["id"]
        ticket = c.tasks.create_ticket(sid, "Inspect", "Ordinary task")
        await c.tasks.tick(ticket_id=ticket["id"])
        target, = c.tasks.get_ticket(ticket["id"])["workers"]
        assert (await c.wait(target["run_id"], timeout=8)).status == "completed"
        denied = await c.execute_session_tool(target["session_id"], PEER_TOOL, args, approved=True)
        assert denied.outcome == "not_executed" and denied.is_error
        assert c.tasks.peer_context(target["session_id"]) == "" and not c.tasks.peer_messages(ticket["id"])
