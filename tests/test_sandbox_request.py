"""Offline CLI and HTTP ceilings, request identity, and same-turn delegation."""
import asyncio
import json

import httpx
import pytest

from aster import cli
from aster.api import create_app
from aster.domain import ModelTurn, ToolCall
from aster.engine import FakeModel
from aster.service import RunCoordinator
from aster.state import StateError

TOKEN = "local-offline-sandbox-cli-token-with-adequate-length"
READ_ONLY = {"mode": "read-only", "network_access": False}
FULL = {"mode": "danger-full-access", "network_access": True}


def runtime(tmp_path, factory=None):
    root = tmp_path / "state"
    root.mkdir()
    (root / "config.yaml").write_text(json.dumps({"sandbox": FULL}))
    return RunCoordinator(root, tools=[], browser_enabled=False,
                          model_factory=factory or (lambda _: FakeModel([ModelTurn("done")])))


def arguments(root, *args):
    return cli.parser().parse_args(["--data-dir", str(root), "run", "--cwd", str(root.parent / "work"), *args])


async def test_http_only_accepts_offline_ceilings_and_rejects_rebinding_without_a_new_run(tmp_path):
    c = runtime(tmp_path)
    try:
        sid = c.create_session(tmp_path / "work")["id"]
        url = f"/sessions/{sid}/runs"
        app = create_app(c, token=TOKEN, manage_lifecycle=False)
        before = (c.data_dir / "config.yaml").read_bytes()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:8765",
                                     headers={"Authorization": "Bearer " + TOKEN}) as client:
            for invalid in [{"sandbox_mode": x} for x in ("danger-full-access", None, {}, 1, "private-fixture")] + [
                {"sandbox": FULL}, {"network_access": True}, {"overrides": {"sandbox": FULL}},
            ]:
                response = await client.post(url, json={"text": "test", **invalid})
                assert response.status_code == 422 and "private-fixture" not in response.text
            assert not c.store.list_runs(sid)
            for key, request, expected in [
                ("normal", {}, FULL),
                ("readonly", {"sandbox_mode": "read-only"}, READ_ONLY),
                ("offline", {"sandbox_mode": "workspace-write"}, {"mode": "workspace-write", "network_access": False}),
            ]:
                payload = {"text": "test", "request_id": key, **request}
                reply = await client.post(url, json=payload)
                assert reply.status_code == 202, reply.text
                rid = reply.json()["id"]
                assert (await c.wait(rid, timeout=6)).status == "completed"
                snapshot = c.store.run_request(rid)
                assert snapshot["snapshot"]["sandbox"] == expected
                assert (await client.post(url, json=payload)).json()["id"] == rid
                different = {"text": "test", "request_id": key, **({} if request else {"sandbox_mode": "read-only"})}
                assert (await client.post(url, json=different)).status_code == 409
                assert c.store.run_request(rid) == snapshot
            assert len(c.store.list_runs(sid)) == 3 and (c.data_dir / "config.yaml").read_bytes() == before
    finally:
        await c.close()


async def test_scope_intersection_and_internal_snapshot_immutability(tmp_path):
    c = runtime(tmp_path)
    try:
        sid = c.create_session(tmp_path / "work")["id"]
        agent = c.data_dir / "agents" / "default"
        agent.mkdir(parents=True)
        (agent / "config.yaml").write_text("sandbox: {mode: read-only, network_access: true}")
        run = await c.submit(sid, "work", sandbox_mode="workspace-write")
        assert (await c.wait(run["id"], timeout=5)).status == "completed"
        assert c.store.run_request(run["id"])["snapshot"]["sandbox"] == READ_ONLY
        capture = c.capture_automation_execution(sid)
        with pytest.raises(ValueError, match="captured execution"):
            await c.submit(sid, "invalid", sandbox_mode="read-only", execution_snapshot=capture)
        with pytest.raises(ValueError, match="sandbox_mode"):
            await c.submit(sid, "invalid", sandbox_mode="danger-full-access")
        with pytest.raises(ValueError, match="sandbox bindings"):
            await c.submit(sid, "invalid", overrides={"sandbox_mode": "read-only"})
        assert len(c.store.list_runs(sid)) == 1
    finally:
        await c.close()


@pytest.mark.parametrize("remote", [False, True])
async def test_cli_all_turns_inherit_limit_while_only_the_first_delegates(tmp_path, monkeypatch, capsys, remote):
    delegation = ToolCall("delegate", "task_delegate", {
        "title": "Verify", "goal": "inspect", "workers": [{"title": "writer", "goal": "inspect", "role": "worker"}]})
    models = iter([FakeModel([ModelTurn(tool_calls=[delegation]), ModelTurn("summary")]), FakeModel([ModelTurn("next")])])
    c = runtime(tmp_path, lambda settings: FakeModel([ModelTurn("child")]) if settings.get("_local_task")
                else next(models))
    answers = iter(("first", "y", "second", "/exit"))
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    args = arguments(c.data_dir, "--sandbox", "read-only", "--subagents", "work", "--no-stream")
    try:
        if remote:
            app = create_app(c, token=TOKEN, manage_lifecycle=False)
            client = httpx.AsyncClient
            monkeypatch.setattr(cli, "load_api_token", lambda _: TOKEN)
            monkeypatch.setattr(cli.httpx, "AsyncClient", lambda **kw: client(transport=httpx.ASGITransport(app=app), **kw))
            op = cli._remote_work(args, {"host": "127.0.0.1", "port": 8765})
        else:
            op = cli._local_work(args, c)
        assert await asyncio.wait_for(op, timeout=12) == 0
        assert capsys.readouterr().out.splitlines() == ["summary", "next"]
        ticket, = c.tasks.list_tickets()
        worker, = c.tasks.get_ticket(ticket["id"])["workers"]
        assert worker["role"] == "worker"
        assert c.store.run_request(worker["run_id"])["snapshot"]["sandbox"] == READ_ONLY
        second, first = (c.store.run_request(r["id"]) for r in c.store.list_runs(ticket["source_session_id"]))
        assert first["subagents"] == "work" and "subagents" not in second
        assert all(item["snapshot"]["sandbox"] == READ_ONLY for item in (first, second))
        assert json.loads((c.data_dir / "config.yaml").read_text()) == {"sandbox": FULL}
    finally:
        await c.close()


async def test_old_daemon_never_submits_or_retries_without_sandbox(tmp_path, monkeypatch):
    calls = []

    def handle(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json={"capabilities": ["runs_v1"]})

    client = httpx.AsyncClient
    monkeypatch.setattr(cli, "load_api_token", lambda _: TOKEN)
    monkeypatch.setattr(cli.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr("aster.maintenance.service_status", lambda _: {
        "running": True, "kind": "daemon", "host": "127.0.0.1", "port": 8765})
    monkeypatch.setattr(cli, "RunCoordinator", lambda *_: pytest.fail("No local fallback allowed"))
    with pytest.raises(RuntimeError, match="does not support --sandbox"):
        await cli._foreground(arguments(tmp_path, "--sandbox", "read-only", "test"))
    assert calls == [("GET", "/capabilities")]


async def test_queued_full_access_is_not_started_by_a_same_id_read_only_retry(tmp_path, monkeypatch):
    c = runtime(tmp_path, lambda _: pytest.fail("A queued unrestricted run was resumed"))
    sid = c.create_session(tmp_path / "work")["id"]
    c._ensure_worker = lambda _: None
    try:
        original = await c.submit(sid, "existing", request_id="same")
        with pytest.raises(StateError, match="different sandbox"):
            await c.submit(sid, "retry", request_id="same", sandbox_mode="read-only")
    finally:
        await c.close()
    monkeypatch.setattr(cli, "RunCoordinator", lambda path: RunCoordinator(
        path, tools=[], model_factory=lambda _: pytest.fail("No queued work expected")))
    with pytest.raises(RuntimeError, match="existing active or queued"):
        await cli._foreground(arguments(tmp_path / "state", "--session", sid, "--request-id", "same",
                                        "--sandbox", "read-only", "retry"))
    verify = RunCoordinator(tmp_path / "state", tools=[])
    try:
        assert verify.store.get_run(original["id"])["status"] == "queued"
        assert not verify.store.history(sid)
    finally:
        await verify.close()


async def test_console_approval_shows_validated_scope_only(monkeypatch, capsys):
    decisions = []
    monkeypatch.setattr("builtins.input", lambda _: "n")
    sink = cli.ConsoleSink(approve=lambda rid, allow: decisions.append(allow), answer=lambda *_: None)
    await sink("approval.waiting", {"tool_name": "shell_exec", "arguments": {}, "request_id": "decision",
                                    "sandbox": {**READ_ONLY, "diagnostics": "private-fixture"}})
    output = capsys.readouterr()
    assert decisions == [False] and not output.out and "private-fixture" not in output.err
    assert "read-only" in output.err and "command networking disabled" in output.err
