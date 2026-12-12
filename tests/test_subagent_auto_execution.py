"""The auto planner can request work. Authority and execution receipts remain per action."""
import asyncio
import copy
import json

import httpx
import pytest
from jsonschema import Draft202012Validator
from test_subagent_api import TOKEN, api
from test_subagent_cli import runtime as terminal
from test_subagent_evidence import assignment, call
from test_subagent_runtime import evidence, runtime

from aster import cli
from aster.api import create_app
from aster.domain import ModelTurn
from aster.engine import FakeModel
from aster.tools.files import build_file_tools
from aster.tools.tasks import build_task_tools

OFFLINE = {"mode": "workspace-write", "network_access": False}
READ_ONLY = {"mode": "read-only", "network_access": False}


@pytest.mark.parametrize("mode", ["auto", "review", "work"])
def test_delegation_role_defaults_and_per_call_bounds(mode):
    spec = build_task_tools(subagents=mode)[0].spec
    schema = spec.parameters
    role = schema["properties"]["workers"]["items"]["properties"]["role"]
    assert role["default"] == "reader"
    assert spec.risk == "execute" and not spec.replay_safe
    validate = Draft202012Validator(schema).is_valid
    assert validate(assignment({}).tool_calls[0].arguments)
    assert validate(assignment(*([{}] * 4)).tool_calls[0].arguments)
    assert not validate(assignment(*([{}] * 5)).tool_calls[0].arguments)
    assert validate(assignment({"role": "worker"}).tool_calls[0].arguments) == (mode != "review")
    assert not validate(assignment({"agent_id": "different"}).tool_calls[0].arguments)


async def next_approval(c, tool):
    async with asyncio.timeout(8):
        while True:
            for request in c.store.pending_requests():
                if request["kind"] == "approval" and request["payload"]["tool_name"] == tool:
                    return request
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("choice", ["deny_plan", "deny_write", "approve", "edit"])
async def test_auto_worker_requires_distinct_approval_for_batch_and_real_write(tmp_path, choice):
    target = tmp_path / "workspace" / "report.txt"
    execute = {"role": "worker", "required_writes": [target.name]}
    proposed = assignment({} if choice == "edit" else execute)
    child = [call("save", "file_write", path=str(target), content="verified"), ModelTurn("Claimed saved")]
    async with api(tmp_path, parent=[proposed, ModelTurn("Summary")], child=child, auto_delegate=False) as (
            client, c, models, sid):
        (c.data_dir / "config.yaml").write_text("sandbox: {mode: danger-full-access}")
        assert "subagent_workflows_v3" in (await client.get("/capabilities")).json()["capabilities"]
        payload = {"text": "Write the report", "subagents": "auto", "request_id": "first"}
        rid = (await client.post(f"/sessions/{sid}/runs", json=payload)).json()["id"]
        url = f"/runs/{rid}"
        plan = await next_approval(c, "task_delegate")
        assert plan["run_id"] == rid and plan["payload"]["subagent_mode"] == "auto"
        first = (await client.get(url)).json()
        assert first["subagent_sandbox"] == OFFLINE and first["subagent_ticket"] is None
        assert not c.tasks.list_tickets() and not target.exists() and len(models) == 1
        decision = {"approved": choice != "deny_plan"}
        if choice == "edit":
            decision["subagent_plan"] = assignment(execute).tool_calls[0].arguments
        assert (await client.post(f"/approvals/{plan['id']}/decision", json=decision)).json()["accepted"]
        if choice == "deny_plan":
            assert (await c.wait(rid, timeout=8)).status == "failed"
            assert not c.tasks.list_tickets() and not target.exists() and len(models) == 1
            return
        action = await next_approval(c, "file_write")
        pending = (await client.get(url)).json()
        ticket = pending["subagent_ticket"]
        assert ticket["parent_run_id"] == rid and ticket["batch_count"] == 1 and ticket["peer_messages"] == []
        worker, = ticket["workers"]
        assert worker["role"] == "worker" and worker["batch"] == 1 and worker["run_id"] == action["run_id"] != rid
        assert worker["session_id"] == action["session_id"] != sid
        prompt, = worker["pending_requests"]
        assert prompt["id"] == action["id"] != plan["id"] and prompt["payload"]["sandbox"] == OFFLINE
        key, kind, _ = next(cli._bound_requests(pending))
        assert key[-1] == action["id"] and kind == "approval"
        assert not list(cli._bound_requests({**pending, "subagents": "review"}))
        assert not c.store.tool_executions(action["run_id"]) and not target.exists()
        assert (await client.post(f"/sessions/{sid}/runs", json=payload)).json()["id"] == rid
        allowed = choice != "deny_write"
        response = await client.post(f"/approvals/{action['id']}/decision", json={"approved": allowed})
        assert response.json()["accepted"]
        result = await c.wait(rid, timeout=10)
        detail = (await client.get(url + "/subagents")).json()
        row, = detail["workers"]
        assert row["id"] == worker["id"] and row["sandbox"] == OFFLINE and row["batch"] == 1
        assert result.status == row["state"] == ("completed" if allowed else "failed")
        assert not c.store.pending_requests() and len(c.store.list_runs()) == 2
        entry, = c.store.tool_executions(rid)
        assert entry["arguments"]["workers"][0]["role"] == "worker"
        if allowed:
            assert target.read_text() == "verified"
            receipt, = c.store.tool_executions(action["run_id"])
            assert receipt["state"] == "checkpointed" and receipt["risk"] == "write"
            assert receipt["result"]["data"]["path"] == str(target)
        else:
            assert row["failure_reason"] == "permission_denied" and not row["answer"]
            assert not c.store.tool_executions(action["run_id"]) and not target.exists()


@pytest.mark.parametrize("restriction", ["omitted_role", "denied_tool", "sandbox", "skill"])
async def test_auto_delegation_cannot_restore_a_missing_write_grant(tmp_path, restriction):
    target = tmp_path / "work" / "result.txt"
    parent = FakeModel([assignment({} if restriction == "omitted_role" else {"role": "worker"}), ModelTurn("Summary")])
    child = FakeModel([call("write", "file_write", path=str(target), content="forbidden"), ModelTurn("Saved")])
    async with runtime(tmp_path, lambda cfg: child if cfg.get("_local_task") else parent,
                       tools=build_file_tools(), approved=("task_delegate", "file_write")) as c:
        options = {}
        if restriction == "denied_tool":
            (c.data_dir / "config.yaml").write_text(
                "permissions:\n  denied_tools: [file_write]\n  auto_approve_tools: [task_delegate]\n")
        if restriction == "sandbox":
            options["sandbox_mode"] = "read-only"
        if restriction == "skill":
            folder = c.data_dir / "skills" / "inspect"
            folder.mkdir(parents=True)
            (folder / "SKILL.md").write_text(
                "---\nname: inspect\nallowed-tools: [task_delegate, file_read]\n---\nReview only.\n")
            options["selected_skill"] = "inspect"
        run = await c.submit(c.create_session(target.parent)["id"], "Inspect", subagents="auto", **options)
        result = await c.wait(run["id"], timeout=10)
        assert result.status == "failed" and not target.exists() and not c.store.pending_requests()
        worker, = c.tasks.subagent_detail(run["id"])["workers"]
        assert worker["role"] == ("reader" if restriction == "omitted_role" else "worker")
        assert worker["sandbox"] == (READ_ONLY if restriction in ("omitted_role", "sandbox") else OFFLINE)
        assert worker["state"] == "failed" and not worker["answer"] and not c.store.tool_executions(worker["run_id"])
        assert "file_write" not in {tool.name for tool in child.calls[0]["tools"]}
        joined, = evidence(parent.calls[-1]["messages"])["workers"]
        assert joined["error"] == "permission_denied" and not joined["answer"]


async def test_auto_direct_answer_preserves_single_call_and_does_not_reserve_a_ticket(tmp_path):
    async with api(tmp_path, parent=[ModelTurn("Direct")], auto_delegate=False) as (client, c, models, sid):
        payload = {"text": "Summarize", "subagents": "auto", "subagent_options": {"verify": True}}
        rid = (await client.post(f"/sessions/{sid}/runs", json=payload)).json()["id"]
        assert (await c.wait(rid, timeout=8)).text == "Direct"
        view = (await client.get(f"/runs/{rid}")).json()
        assert view["status"] == "completed" and view["subagent_ticket"] is None
        assert not c.tasks.list_tickets() and not c.store.tool_executions(rid)
        assert len(models) == len(models[0].calls) == 1


async def test_auto_can_request_a_separately_approved_writer_after_readers_finish(tmp_path):
    target = tmp_path / "workspace" / "follow.txt"
    first = assignment({"goal": "Read"})
    second = assignment({"goal": "Save", "role": "worker", "required_writes": [target.name]})
    second.tool_calls[0].id = "append"

    def act(messages, tools):
        if messages[-1].content == "Read":
            return ModelTurn("The required note is missing")
        assert messages[-1].content == "Save"
        return call("save", "file_write", path=str(target), content="added")

    async with api(tmp_path, parent=[first, second, ModelTurn("Done")], child=[act, ModelTurn("Saved")],
                   auto_delegate=False) as (client, c, models, sid):
        run = await client.post(f"/sessions/{sid}/runs", json={"text": "Inspect and complete", "subagents": "auto"})
        rid = run.json()["id"]
        url = f"/runs/{rid}"
        requests = []
        for batch in (1, 2):
            item = await next_approval(c, "task_delegate")
            requests.append(item["id"])
            assert item["payload"]["batch"] == batch and item["run_id"] == rid
            view = (await client.get(url)).json()
            prompt, = cli._bound_requests(view)
            assert prompt[0] == (sid, rid, item["id"])
            if batch == 2:
                assert view["subagent_ticket"]["batch_count"] == 1
                assert [tool.name for tool in models[0].calls[1]["tools"]] == ["task_delegate"]
                assert len(c.store.tool_executions(rid)) == 1
            assert not target.exists() and c.approvals.resolve(item["id"], True)
        action = await next_approval(c, "file_write")
        ticket = (await client.get(url)).json()["subagent_ticket"]
        reader, writer = ticket["workers"]
        assert reader["state"] == "completed" and reader["role"] == "reader"
        assert writer["role"] == "worker" and writer["run_id"] == action["run_id"]
        assert not target.exists() and len({*requests, action["id"]}) == 3
        assert c.approvals.resolve(action["id"], True)
        assert (await c.wait(rid, timeout=8)).status == "completed" and target.read_text() == "added"
        detail = (await client.get(url + "/subagents")).json()
        assert detail["id"] == ticket["id"] and ticket["batch_count"] == detail["batch_count"] == 2
        for value in (ticket, detail):
            assert [w["batch"] for w in value["workers"]] == [1, 2]
        assert [e["tool_call_id"] for e in c.store.tool_executions(rid)] == ["batch", "append"]
        assert len(c.tasks.list_tickets()) == 1 and len(c.store.list_runs()) == 3
        history, = (await client.get(f"/sessions/{sid}")).json()["subagent_turns"]
        assert history == {"ticket_id": ticket["id"], "run_id": rid, "tool_call_id": "batch"}


async def test_review_rejects_an_edited_execution_role_without_consuming_approval(tmp_path):
    async with api(tmp_path, parent=[assignment({}), ModelTurn("Checked")], child=[ModelTurn("Read")],
                   auto_delegate=False) as (client, c, _, sid):
        rid = (await client.post(f"/sessions/{sid}/runs", json={"text": "Review", "subagents": "review"})).json()["id"]
        plan = await next_approval(c, "task_delegate")
        endpoint = f"/approvals/{plan['id']}/decision"
        illegal = assignment({"role": "worker"}).tool_calls[0].arguments
        assert (await client.post(endpoint, json={"approved": True, "subagent_plan": illegal})).status_code == 422
        assert c.store.get_pending(plan["id"])["state"] == "pending" and not c.tasks.list_tickets()
        assert (await client.post(endpoint, json={"approved": True})).json()["accepted"]
        assert (await c.wait(rid, timeout=8)).status == "completed"
        view = (await client.get(f"/runs/{rid}")).json()
        assert view["subagent_sandbox"] == READ_ONLY and view["subagent_ticket"]["workers"][0]["role"] == "reader"


@pytest.mark.parametrize("remote", [False, True])
async def test_auto_cli_handles_worker_prompts_locally_and_via_loopback(tmp_path, monkeypatch, remote):
    answers = iter(["y", "approved label", "y"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    async with terminal(tmp_path, monkeypatch, remote) as (run, c, tool, child):
        assert await run("--subagents", "auto", "--json", "Inspect") == 0
        worker, = c.tasks.list_tickets()[0]["workers"]
        assert tool.receipts == [worker["run_id"]] and "approved label" in child.calls[1]["messages"][-1].content
        assert not c.store.pending_requests()


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("approve", [False, True])
async def test_auto_cli_extension_has_separate_edit_and_write_prompts(tmp_path, monkeypatch, capsys, remote, approve):
    workspace = tmp_path / "work"
    target = workspace / "follow.txt"
    extra = assignment({"goal": "Proposed"})
    extra.tool_calls[0].id = "additional"
    amended = assignment({"role": "worker", "goal": "Approved", "required_writes": [target.name]})
    parent = FakeModel([assignment({}), extra, ModelTurn("Combined")])
    reader = FakeModel([ModelTurn("No report yet")])
    writer = FakeModel([call("save", "file_write", path=str(target), content="created"), ModelTurn("Prepared")])
    answers = iter(["y", "e", json.dumps(amended.tool_calls[0].arguments), "y", "y"] if approve else ["y", "n"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))

    def factory(settings):
        if binding := settings.get("_local_task"):
            return writer if binding["role"] == "worker" else reader
        return parent

    async with runtime(tmp_path, factory, tools=build_file_tools(), approved=()) as c:
        args = cli.parser().parse_args(["--data-dir", str(c.data_dir), "run", "--cwd", str(workspace),
                                        "--subagents", "auto", "--json", "Inspect"])
        if remote:
            app = create_app(c, token=TOKEN, manage_lifecycle=False)
            client = httpx.AsyncClient
            monkeypatch.setattr(cli, "load_api_token", lambda _: TOKEN)
            monkeypatch.setattr(cli.httpx, "AsyncClient", lambda **kw: client(transport=httpx.ASGITransport(app=app), **kw))
            action = cli._remote_work(args, {"host": "127.0.0.1", "port": 8799})
        else:
            action = cli._local_work(args, c)
        assert await asyncio.wait_for(action, 15) == (0 if approve else 2)
        printed = capsys.readouterr()
        result = json.loads(printed.out)
        assert "Batch 1." in printed.err and "Batch 2." in printed.err
        assert printed.err.count("task_delegate") == 2 and printed.err.count("file_write") == int(approve)
        ticket, = c.tasks.list_tickets()
        assert ticket["batch_count"] == len(ticket["workers"]) == 1 + int(approve)
        assert len(c.store.tool_executions(result["run_id"])) == 1 + int(approve)
        assert not c.store.pending_requests()
        if approve:
            assert result["text"] == "Combined" and target.read_text() == "created"
            assert writer.calls[0]["messages"][-1].content == "Approved"
        else:
            assert result["status"] == "failed" and not writer.calls and not target.exists()


async def test_cli_reserves_the_verifier_before_confirming_an_edited_addition(monkeypatch):
    one = assignment({}).tool_calls[0].arguments
    too_many = assignment({}, {}).tool_calls[0].arguments
    answers = iter(["e", json.dumps(too_many), json.dumps(one), "y"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    approved = []
    payload = {"tool_name": "task_delegate", "editable": True, "remaining_workers": 2, "verify": True,
               "arguments": one}
    pending = {"session_id": "s", "run_id": "r", "id": "approval", "state": "pending",
               "kind": "approval", "payload": payload}

    async def fetch(rid):
        return {"session_id": "s", "id": rid, "subagents": "auto", "pending_requests": [pending],
                "status": "completed" if approved else "waiting_approval", "answer": "Done", "error": None}

    sink = cli.ConsoleSink(approve=None, answer=None)
    async with asyncio.timeout(3):
        await cli._wait_supervised(fetch, sink, "s", "r", "auto", edit=lambda pid, plan: approved.append((pid, plan)))
    assert approved == [("approval", one)]


async def test_batch_views_exclude_foreign_removed_and_nontext_peer_records(tmp_path, monkeypatch):
    async with api(tmp_path, parent=[assignment({}, {}, {}), ModelTurn("Done")], child=[ModelTurn("Checked")]) as (
            client, c, models, sid):
        rid = (await client.post(f"/sessions/{sid}/runs", json={"text": "Check", "subagents": "auto"})).json()["id"]
        assert (await c.wait(rid, timeout=8)).status == "completed"
        ticket = c.tasks.subagent_ticket(rid)
        first, second, later = ticket["workers"]
        first.update(state="cancelled", batch=1)
        later["batch"] = 2
        ticket["batch_count"] = 2
        note = {"id": "note_1", "from_worker_id": first["id"], "to_worker_id": second["id"],
                "text": "Check the source.", "created_at": 123.5}
        ticket["peer_messages"] = [
            {**note, "nested": {"artifact_id": "forged"}}, note,
            {**note, "id": "note_2", "to_worker_id": "elsewhere"},
            {**note, "id": "note_3", "text": {"content": "not a message"}},
            {**note, "id": "note_4", "text": "password=secret-fixture"},
            {**note, "id": "note_5", "to_worker_id": later["id"]},
            {**note, "id": "note_6", "text": "x" * 501},
        ]
        monkeypatch.setattr(c.tasks, "subagent_ticket", lambda _: copy.deepcopy(ticket))
        counts = [len(m.calls) for m in models]
        for removed in (False, True):
            first["removed"] = removed
            view = (await client.get(f"/runs/{rid}")).json()["subagent_ticket"]
            detail = (await client.get(f"/runs/{rid}/subagents")).json()
            for data in (view, detail):
                assert data["batch_count"] == 2 and [w["batch"] for w in data["workers"]] == [1, 1, 2]
                assert data["peer_messages"] == ([] if removed else [note])
        assert counts == [len(m.calls) for m in models]
