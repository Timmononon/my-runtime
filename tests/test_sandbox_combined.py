"""Cross-feature acceptance: policy, supervised copies and authenticated review."""

import hashlib
import json
import os
import sys
from pathlib import Path

import httpx
import pytest
from test_subagent_runtime import NoCredentials, delegate, runtime

from aster import cli
from aster.api import create_app
from aster.domain import ModelTurn, ToolCall
from aster.engine import FakeModel
from aster.platform.processes import ProcessSupervisor
from aster.sandbox.native import native_probe
from aster.sandbox.paths import workspace_path
from aster.service import RunCoordinator
from aster.tools.files import build_file_tools
from aster.tools.process import ProcessTool

TOKEN = "offline-workspace-changes-review-only-test-token"


def config(c, sandbox):
    (c.data_dir / "config.yaml").write_text(json.dumps({
        "permissions": {"auto_approve_tools": ["file_write", "task_delegate", "process_exec"]},
        "sandbox": sandbox,
    }), encoding="utf-8")


def client(c):
    app = create_app(c, token=TOKEN, manage_lifecycle=False)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost:8765",
        headers={"Authorization": "Bearer " + TOKEN},
    )


def research(library):
    return {"profile": "research", "profiles": {
        "research": {"read_only": ["raw", str(library)], "read_write": ["results"], "deny": ["private"]},
        "unused": {"read_write": ["never-in-this-run"]},
    }}


def project(tmp_path):
    root, library = (tmp_path / "project").resolve(), (tmp_path / "reference").resolve()
    for path in (root / "results", root / "raw", root / "private", library):
        path.mkdir(parents=True)
    (root / "results" / "score.txt").write_bytes(b"baseline\n")
    (root / "raw" / "source.txt").write_bytes(b"123")
    (library / "index.txt").write_bytes(b"456")
    (root / "private" / "skip.txt").write_text("not for workers")
    return root, library


async def test_prior_full_run_never_turns_review_into_unrestricted_writes(tmp_path):
    root, _ = project(tmp_path)
    async with runtime(tmp_path, lambda settings: FakeModel([ModelTurn("ok")])) as c:
        config(c, {"mode": "danger-full-access"})
        sid = c.create_session(root)["id"]
        rid = (await c.submit(sid, "read settings"))["id"]
        assert (await c.wait(rid, timeout=10)).status == "completed"
        initial = c.store.run_request(rid)
        restricted = c.sandbox_for_changes(rid)
        assert restricted.mode == "workspace-write" and not restricted.network_access
        with pytest.raises(PermissionError):
            workspace_path(restricted, str(c.data_dir / "config.yaml"), root, must_exist=True, write=True)
        config(c, {"mode": "read-only"})
        assert c.sandbox_for_changes(rid).mode == "read-only"
        config(c, {"mode": "danger-full-access"})
        restricted_run = (await c.submit(sid, "review", sandbox_mode="read-only"))["id"]
        assert (await c.wait(restricted_run, timeout=10)).status == "completed"
        assert c.sandbox_for_changes(restricted_run).mode == "read-only"
        assert c.store.run_request(rid) == initial


async def test_isolation_choice_and_profile_bound_to_request_and_not_echoed_in_run_detail(tmp_path):
    root, library = project(tmp_path)
    async with runtime(tmp_path, lambda settings: FakeModel([ModelTurn("done")])) as c:
        config(c, research(library))
        sid = c.create_session(root)["id"]
        async with client(c) as api:
            abilities = (await api.get("/capabilities")).json()["capabilities"]
            assert {"sandbox_profiles_v1", "workspace_changes_v1", "isolated_workspaces_v1"} <= set(abilities)
            url = f"/sessions/{sid}/runs"
            opts = {"workspace_strategy": "isolated"}
            body = {"subagents": "auto", "subagent_options": opts, "request_id": "copies", "text": "read"}
            for invalid in (None, 123, False, "private", {}, "read-only"):
                assert (await api.post(url, json={**body, "subagent_options": {
                    "workspace_strategy": invalid}})).status_code == 422
            result = await api.post(url, json=body)
            assert result.status_code == 202, result.text
            rid = result.json()["id"]
            assert (await c.wait(rid, timeout=10)).status == "completed"
            assert (await api.post(url, json=body)).json()["id"] == rid
            assert (await api.post(url, json={**body, "subagent_options": {
                "workspace_strategy": "shared"}})).status_code == 409
            run = (await api.get(f"/runs/{rid}")).json()
            assert run["subagent_options"]["workspace_strategy"] == "isolated"
            assert run["subagent_sandbox"] == {
                "mode": "workspace-write", "network_access": False, "profile": "research",
            }
            captured = c.store.run_request(rid)["snapshot"]["sandbox"]
            assert "never-in-this-run" not in json.dumps(captured)
            assert "profiles" not in captured and "directories" in captured
            config(c, {})
            with pytest.raises(PermissionError):
                c.sandbox_for_changes(rid)
            assert c.store.run_request(rid)["snapshot"]["sandbox"] == captured


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Actual Windows MXC integration")
async def test_research_profile_real_isolated_command_then_operator_apply_and_byte_exact_restore(tmp_path):
    if not native_probe()["available"]:
        pytest.skip("Requires Windows MXC")
    root, library = project(tmp_path)
    original = root / "results" / "score.txt"
    user_plan = delegate("compute score", role="worker")
    parent = FakeModel([user_plan, ModelTurn("Review the proposed score.")])
    program = r"""
from pathlib import Path
import sys
assert Path("raw/source.txt").read_bytes() == b"123"
assert (Path(sys.argv[1]) / "index.txt").read_bytes() == b"456"
assert not Path("private/skip.txt").exists()
for path in (Path("raw/source.txt"), Path(sys.argv[1]) / "index.txt", Path(sys.argv[2])):
    try:
        path.write_bytes(b"out of scope")
    except PermissionError:
        continue
    raise AssertionError("unexpected write")
Path("results/score.txt").write_bytes(b"updated\r\n")
"""
    process = ToolCall("generate", "process_exec", {"executable": sys.executable,
        "argv": ["-I", "-B", "-c", program, str(library), str(original)]})
    worker = FakeModel([ModelTurn(tool_calls=[process]), ModelTurn("proposal ready")])
    supervisor = ProcessSupervisor()
    try:
        async with runtime(tmp_path, lambda s: worker if s.get("_local_task") else parent,
                           tools=[ProcessTool(supervisor), *build_file_tools()]) as c:
            config(c, research(library))
            sid = c.create_session(root)["id"]
            rid = (await c.submit(sid, "compute", subagents="work",
                                   subagent_options={"workspace_strategy": "isolated"}))["id"]
            assert (await c.wait(rid, timeout=50)).status == "completed"
            ticket = c.tasks.subagent_ticket(rid)
            assert ticket["state"] == "completed", ticket["summary"]
            assigned, = ticket["workers"]
            assert assigned.get("workspace_state") == "sealed"
            execution, = c.store.tool_executions(assigned["run_id"])
            assert execution["result"]["data"]["sandbox"]["backend"] == "mxc"
            assert execution["result"]["data"]["exit_code"] == 0
            assert original.read_bytes() == b"baseline\n"
            assert (root / "raw" / "source.txt").read_bytes() == b"123"
            assert (library / "index.txt").read_bytes() == b"456"
            with pytest.raises(PermissionError):
                c.sandbox_for_changes(assigned["run_id"])
            messages = c.store.history_records(sid)
            frozen = c.store.run_request(rid)
            listing = c.changes.list_changes(rid)
            assert listing["changes"], listing
        # Reopen with no live worker or model. The proposal stays bound to this run.
        c = RunCoordinator(tmp_path / "runtime", tools=[], browser_enabled=False, credentials=NoCredentials(),
                           model_factory=lambda _: pytest.fail("Review must not call a model"))
        try:
            async with client(c) as api:
                url = f"/runs/{rid}/changes"
                view = (await api.get(url)).json()
                assert view == listing
                proposal, = view["changes"]
                assert Path(proposal["path"]) == Path("results/score.txt")
                assert proposal["action"] == "apply" and proposal["state"] == "ready"
                decision = {"change_ids": [proposal["id"]], "revision": view["revision"]}
                response = await api.post(url + "/apply", json=decision)
                assert response.status_code == 200, response.text
                assert original.read_bytes() == b"updated\r\n"
                assert (await api.post(url + "/apply", json=decision)).status_code == 409
                changes = response.json()
                item, = [x for x in changes["changes"] if x["action"] == "restore"]
                undo = {"change_ids": [item["id"]], "revision": changes["revision"]}
                assert (await api.post(url + "/restore", json=undo)).status_code == 200
                assert original.read_bytes() == b"baseline\n"
                assert c.store.history_records(sid) == messages and c.store.run_request(rid) == frozen
        finally:
            await c.close()
    finally:
        await supervisor.close()


async def test_changed_profile_blocks_review_without_leaking_cached_text(tmp_path):
    root, library = project(tmp_path)
    change = ToolCall("write", "file_write", {"path": "results/score.txt", "mode": "overwrite",
        "expected_hash": hashlib.sha256(b"baseline\n").hexdigest(), "content": "new score"})
    async with runtime(tmp_path, lambda _: FakeModel([ModelTurn(tool_calls=[change]), ModelTurn("done")]),
                       tools=build_file_tools()) as c:
        config(c, research(library))
        rid = (await c.submit(c.create_session(root)["id"], "save"))["id"]
        assert (await c.wait(rid, timeout=10)).status == "completed"
        url = f"/runs/{rid}/changes"
        async with client(c) as api:
            listing = (await api.get(url)).json()
            entry, = listing["changes"]
            assert entry["state"] == "ready"
            modified = research(library)
            modified["profiles"]["research"]["read_write"] = ["other"]
            config(c, modified)
            denied = await api.get(url + "/" + entry["id"])
            assert denied.status_code in {403, 409} and "new score" not in denied.text
            stale = await api.post(url + "/restore", json={"change_ids": [entry["id"]],
                                                           "revision": listing["revision"]})
            assert stale.status_code in {403, 409}
            assert (root / "results" / "score.txt").read_bytes() == b"new score"


def test_cli_strategy_requires_execution_mode():
    def args(*values):
        return cli.parser().parse_args(["run", "--workspace-strategy", "isolated", *values])
    for flags in ((), ("--subagents", "review")):
        with pytest.raises(ValueError, match="workspace-strategy"):
            cli._subagent_flags(args(*flags))
    assert cli._subagent_flags(args("--subagents", "work")) == {
        "subagent_options": {"workspace_strategy": "isolated"}
    }


@pytest.mark.parametrize("extra", [[], ["isolated_workspaces_v1"]])
async def test_cli_refuses_old_daemon_before_creating_a_session(tmp_path, monkeypatch, extra):
    requests = []

    def reply(request):
        requests.append(request.url.path)
        return httpx.Response(200, json={"capabilities": ["subagents_v1", "subagent_workflows_v3", *extra]})

    base_client = httpx.AsyncClient
    monkeypatch.setattr(cli, "load_api_token", lambda _: TOKEN)
    monkeypatch.setattr(cli.httpx, "AsyncClient", lambda **kw: base_client(transport=httpx.MockTransport(reply), **kw))
    args = cli.parser().parse_args(["--data-dir", str(tmp_path), "run", "--cwd", str(tmp_path),
                                    "--subagents", "auto", "--workspace-strategy", "isolated", "check"])
    with pytest.raises(RuntimeError, match="workspace-strategy"):
        await cli._remote_work(args, {"host": "127.0.0.1", "port": 8765})
    assert requests == ["/capabilities"]
