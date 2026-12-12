"""Terminal supervision uses the same receipts and human controls locally and over HTTP."""
import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest

from aster import cli
from aster.api import create_app
from aster.domain import ModelTurn, ToolCall, ToolResult, ToolSpec, Usage
from aster.engine import FakeModel
from aster.service import RunCoordinator


class NoCredentials:
    def get(self, *args, **kwargs):
        return None

    def resolve(self, reference):
        raise ValueError("Offline tests")


class WriteProbe:
    spec = ToolSpec("write_probe", "Confirm offline operation", {"type": "object"}, risk="write")

    def __init__(self):
        self.receipts = []

    async def execute(self, arguments, context):
        self.receipts.append(context.run_id)
        return ToolResult("Recorded")


def plan(role="worker"):
    return ModelTurn("HIDDEN_DELEGATION_TEXT", tool_calls=[ToolCall("dispatch", "task_delegate", {
        "title": "Team", "goal": "Verify", "workers": [{"title": "Check", "goal": "Inspect", "role": role}],
    })])


@asynccontextmanager
async def runtime(tmp_path, monkeypatch, remote, *, role="worker", question="Which label?"):
    tool = WriteProbe()
    models = [FakeModel([plan(role), ModelTurn("FINAL")]), FakeModel([ModelTurn("NORMAL")])]
    child = FakeModel([
        ModelTurn(tool_calls=[ToolCall("ask", "ask_user_question", {"question": question})]),
        ModelTurn(tool_calls=[ToolCall("act", "write_probe", {"value": 1})]),
        ModelTurn("HIDDEN_WORKER_ANSWER"),
    ] if role == "worker" else [ModelTurn("HIDDEN_WORKER_ANSWER")])

    def factory(settings):
        return child if settings.get("_local_task") else models.pop(0)

    state = tmp_path / "state"
    c = RunCoordinator(state, tools=[tool], model_factory=factory, credentials=NoCredentials(),
                       max_parallel_runs=1, browser_enabled=False)
    if remote:
        token = "offline-cli-test-bearer-token-of-sufficient-length"
        app = create_app(c, token=token, manage_lifecycle=False)
        client = httpx.AsyncClient
        monkeypatch.setattr(cli, "load_api_token", lambda _: token)
        monkeypatch.setattr(cli.httpx, "AsyncClient", lambda **kw: client(transport=httpx.ASGITransport(app=app), **kw))

    async def run(*args):
        parsed = cli.parser().parse_args(["--data-dir", str(state), "run", "--cwd", str(tmp_path / "root"), *args])
        async with asyncio.timeout(10):
            if remote:
                return await cli._remote_work(parsed, {"host": "127.0.0.1", "port": 8799})
            return await cli._local_work(parsed, c)

    try:
        yield run, c, tool, child
    finally:
        await c.close()


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("decision", ["approve", "deny_parent", "deny_worker"])
async def test_cli_human_controls_are_bound_to_ticket_and_json_is_clean(tmp_path, monkeypatch, capsys, remote, decision):
    answers = iter(["n"] if decision == "deny_parent" else ["y", "blue", "y" if decision == "approve" else ""])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    async with runtime(tmp_path, monkeypatch, remote) as (run, c, tool, child):
        code = await run("--subagents", "work", "--json", "Inspect")
        printed = capsys.readouterr()
        data = json.loads(printed.out)
        assert "HIDDEN" not in printed.out + printed.err
        assert data["status"] == ("completed" if decision == "approve" else "failed")
        assert code == (0 if decision == "approve" else 2)
        assert printed.err.count("task_delegate") == 1
        assert c.store.pending_requests() == []
        assert len(tool.receipts) == int(decision == "approve")
        if decision != "deny_parent":
            assert printed.err.count("Which label?") == printed.err.count("write_probe") == 1
            assert "blue" in child.calls[1]["messages"][-1].content
            assert data["text"] == "FINAL"
        else:
            assert c.tasks.list_tickets() == [] and not child.calls


@pytest.mark.parametrize("remote", [False, True])
async def test_interactive_flag_and_request_identity_apply_once(tmp_path, monkeypatch, capsys, remote):
    answers = iter(["First", "y", "Next", "/exit"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    async with runtime(tmp_path, monkeypatch, remote, role="reader") as (run, c, _tool, _child):
        assert await run("--subagents", "review", "--request-id", "once", "--no-stream") == 0
        assert capsys.readouterr().out.splitlines() == ["FINAL", "NORMAL"]
        source = c.tasks.list_tickets()[0]["source_session_id"]
        prior = c.store.list_runs(source)
        assert len(prior) == 2
        assert c.store.run_request(prior[1]["id"])["subagents"] == "review"
        assert "subagents" not in c.store.run_request(prior[0]["id"])
        assert prior[0]["request_id"] != "once"


def test_unattended_rejected_before_opening_the_runtime(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "RunCoordinator", lambda _: pytest.fail("Unexpected Runtime"))
    assert cli.main(["--data-dir", str(tmp_path), "run", "--subagents", "work", "--unattended", "Inspect"]) == 2
    assert "--unattended" in capsys.readouterr().err


async def test_foreground_lease_settles_stale_parent_without_running_unrelated_jobs(tmp_path, monkeypatch, capsys):
    state = tmp_path / "runtime"
    old = RunCoordinator(state, tools=[], credentials=NoCredentials(), model_factory=lambda s: FakeModel([]))
    try:
        sid = old.create_session(tmp_path / "work")["id"]
        abandoned, _ = old.store.create_run(sid, request_payload={"subagents": "work"})
        other = old.create_session(tmp_path / "other")["id"]
        unrelated = old.tasks.create_ticket(other, "Other", "Leave queued")
        old._ensure_worker = lambda _: None
        queued = await old.submit(sid, "Review", subagents="review", request_id="stable")
    finally:
        await old.close()
    parent = FakeModel([plan("reader"), ModelTurn("Fresh")])
    child = FakeModel([ModelTurn("Evidence")])

    def factory(path):
        coordinator = RunCoordinator(path, tools=[], credentials=NoCredentials(), browser_enabled=False,
                                     model_factory=lambda s: child if s.get("_local_task") else parent)
        coordinator.start = lambda: pytest.fail("Unexpected daemon lifecycle")
        return coordinator

    monkeypatch.setattr(cli, "RunCoordinator", factory)
    monkeypatch.setattr("builtins.input", lambda _: "y")
    args = cli.parser().parse_args(["--data-dir", str(state), "run", "--session", sid,
                                    "--request-id", "stable", "--subagents", "review", "--json", "Review"])
    assert await asyncio.wait_for(cli._foreground(args), 8) == 0
    assert json.loads(capsys.readouterr().out)["run_id"] == queued["id"]
    verify = factory(state)
    try:
        assert verify.store.get_run(abandoned["id"])["status"] == "failed"
        assert verify.tasks.get_ticket(unrelated["id"])["state"] == "queued"
        assert len(parent.calls) == 2 and len(child.calls) == 1
    finally:
        await verify.close()


@pytest.mark.parametrize("state", ["running", "queued", "different_mode"])
async def test_foreground_never_drives_a_different_pending_run(tmp_path, monkeypatch, state):
    async with runtime(tmp_path, monkeypatch, False, role="reader") as (run, c, _tool, child):
        sid = c.create_session(tmp_path / "workspace")["id"]
        old, _ = c.store.create_run(sid, initial_status="running" if state == "running" else "queued",
                                    request_id="same" if state == "different_mode" else "other",
                                    request_payload={"subagents": "work"})
        with pytest.raises(RuntimeError, match="existing active or queued"):
            await run("--session", sid, "--request-id", "same", "--subagents", "review", "Inspect")
        assert c.store.list_runs(sid) == [old] and not child.calls


async def test_performance_after_shutdown_uses_the_same_prices_as_the_daemon(tmp_path, monkeypatch, capsys):
    state = tmp_path / "runtime"

    def factory(settings):
        turns = [ModelTurn("Child", usage=Usage(input_tokens=100, output_tokens=20))]
        if not settings.get("_local_task"):
            first = plan("reader")
            first.usage = Usage(input_tokens=15, output_tokens=5)
            turns = [first, ModelTurn("Final", usage=Usage(input_tokens=25, output_tokens=10))]
        model = FakeModel(turns)
        model.model = "offline"
        return model

    c = RunCoordinator(state, credentials=NoCredentials(), tools=[], model_factory=factory)
    try:
        (state / "config.yaml").write_text("permissions:\n  auto_approve_tools: [task_delegate]\n")
        (state / "prices.yaml").write_text(json.dumps({
            "version": "test", "currency": "USD",
            "models": {"offline": {"per_million": {"input_uncached": 1, "input_cached": 1, "output": 2}}},
        }))
        sid = c.create_session(tmp_path / "work")["id"]
        rid = (await c.submit(sid, "Review", subagents="review"))["id"]
        assert (await c.wait(rid, timeout=8)).status == "completed"
        token = "offline-cli-performance-token-32-characters"
        app = create_app(c, token=token, manage_lifecycle=False)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost",
                                    headers={"Authorization": "Bearer " + token}) as client:
            expected = (await client.get(f"/runs/{rid}/performance")).json()["subagent_summary"]
    finally:
        await c.close()

    def offline(path):
        local = RunCoordinator(path, tools=[], credentials=NoCredentials(),
                               model_factory=lambda _: pytest.fail("Performance must not call a model"))
        local.start = lambda: pytest.fail("A management read started background services")
        return local

    monkeypatch.setattr(cli, "RunCoordinator", offline)
    args = cli.parser().parse_args(["--data-dir", str(state), "performance", rid])
    assert await cli._foreground(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["subagent_summary"] == expected
    assert expected["cost_estimate"] == {"amount": "0.000210", "currency": "USD", "status": "estimated"}


async def test_terminal_and_rebound_requests_never_receive_an_answer(monkeypatch):
    approvals = []
    sink = cli.ConsoleSink(approve=lambda rid, value: approvals.append((rid, value)), answer=None)
    request = {"kind": "approval", "state": "pending", "id": "once", "payload": {"tool_name": "probe"}}
    worker = {"state": "waiting", "id": "w", "run_id": "r", "session_id": "s", "role": "worker",
              "pending_requests": [request]}
    ticket = {"id": "t", "source_session_id": "origin", "parent_run_id": "parent", "state": "waiting",
              "workers": [worker]}
    run = {"status": "running", "id": "parent", "session_id": "origin", "subagents": "work",
           "subagent_ticket": ticket, "answer": "", "error": None}
    observations = iter([run, {**run, "subagent_ticket": {**ticket, "parent_run_id": "other"}},
                         {**run, "status": "cancelled"}])

    async def fetch(rid):
        return next(observations)

    monkeypatch.setattr("builtins.input", lambda _: "y")
    result = await cli._wait_supervised(fetch, sink, "origin", "parent", "work")
    assert result["status"] == "cancelled"
    assert approvals == []


@pytest.mark.parametrize("remote", [False, True])
async def test_sensitive_question_cancels_without_printing(tmp_path, monkeypatch, capsys, remote):
    monkeypatch.setattr("builtins.input", lambda _: "y")
    async with runtime(tmp_path, monkeypatch, remote, question="password=private-fixture") as (run, c, tool, _child):
        with pytest.raises(cli.SensitivePrompt):
            await run("--subagents", "work", "--json", "Inspect")
        output = capsys.readouterr()
        assert "private-fixture" not in output.out + output.err
        assert not tool.receipts
        assert (await c.wait(c.tasks.list_tickets()[0]["parent_run_id"], timeout=3)).status == "cancelled"
