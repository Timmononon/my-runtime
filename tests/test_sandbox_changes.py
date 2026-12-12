"""File history end to end, using local models, real ledgers and disposable projects."""
import asyncio
import hashlib
import json
import os
import sys
import zipfile
from pathlib import Path

import httpx
import pytest
from test_subagent_runtime import delegate, runtime
from test_subagent_workflows_runtime import submit

from aster.api import create_app
from aster.changes.files import preview
from aster.changes.filters import contains_secret, protected_path
from aster.domain import ModelTurn, ToolCall
from aster.engine import FakeModel
from aster.platform.processes import ProcessSupervisor
from aster.sandbox.native import native_probe
from aster.state import StateError
from aster.tools.files import build_file_tools
from aster.tools.process import ProcessTool

TOKEN = "local-fake-review-token-for-offline-tests-only"


def call(name, op="file_write", **args):
    return ModelTurn(tool_calls=[ToolCall(name, op, args)])


def client(c):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(c, token=TOKEN, manage_lifecycle=False)),
        base_url="http://localhost:8765", headers={"Authorization": "Bearer " + TOKEN})


def version(value):
    return hashlib.sha256(value.encode()).hexdigest()


def selection(view, *ids):
    return {"revision": view["revision"], "change_ids": list(ids or [item["id"] for item in view["changes"]])}


async def run(c, project):
    session = c.create_session(project)
    rid = (await c.submit(session["id"], "Make local edits"))["id"]
    assert (await c.wait(rid, timeout=20)).status == "completed"
    return session["id"], rid


async def test_original_preimage_diff_selective_restore_and_reopen(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    original = project / "input.txt"
    original.write_bytes(b"first")
    model = FakeModel([
        call("1", "file_edit", path="input.txt", expected_hash=version("first"), old_text="first",
             new_text="second"),
        call("2", path="input.txt", expected_hash=version("second"), mode="overwrite", content="third"),
        call("3", path="new.txt", content="output"), ModelTurn("done"),
    ])
    async with runtime(tmp_path, lambda _: model, tools=build_file_tools(),
                       approved=["file_write", "file_edit"]) as c:
        sid, rid = await run(c, project)
        assert c.changes.has_record(rid)
        assert c.changes.recorded_runs(sid) == [rid]
        assert original.read_bytes() == b"third"
        history = c.store.history_records(sid)
        budget = c.store.run_budget(rid)
    async with runtime(tmp_path, lambda _: pytest.fail("reviews must not invoke a model")) as c, client(c) as api:
        route = f"/runs/{rid}/changes"
        assert (await api.get(f"/sessions/{sid}")).json()["change_runs"] == [rid]
        view = (await api.get(route)).json()
        modified, added = view["changes"]
        assert (modified["kind"], added["kind"]) == ("modified", "added")
        assert modified["state"] == added["state"] == "ready"
        detail = (await api.get(route + "/" + modified["id"])).json()
        assert "-first" in detail["diff"] and "+third" in detail["diff"] and "second" not in detail["diff"]
        assert detail["revision"] == view["revision"]
        assert (await api.get(route + "/missing")).status_code == 404
        partial = selection(view, modified["id"])
        assert (await api.post(route + "/restore", json={**partial, "path": "not-authority"})).status_code == 422
        assert (await api.post(route + "/apply", json=partial)).status_code == 409
        first = await api.post(route + "/restore", json=partial)
        assert first.status_code == 200, first.text
        assert original.read_bytes() == b"first" and (project / "new.txt").read_bytes() == b"output"
        assert first.json()["changes"][0]["state"] == "restored"
        assert (await api.post(route + "/restore", json=partial)).status_code == 409
        last = await api.post(route + "/restore", json=selection(first.json(), added["id"]))
        assert last.status_code == 200 and not (project / "new.txt").exists()
        assert c.store.history_records(sid) == history
        assert c.store.run_budget(rid) == budget
        ops = [e for e in c.store.tool_executions(rid) if e["tool_name"] == "operator_workspace_restore"]
        assert len(ops) == 2 and all(not e["replay_safe"] and e["state"] == "committed" for e in ops)
        assert c.store.get_run(rid)["status"] == "completed"
        await c.change_session_lifecycle(sid, "delete")
        assert not c.changes.has_record(rid)
        assert (await api.get(route)).status_code == 404
        assert original.read_bytes() == b"first"


async def test_archive_binary_diff_later_user_edit_and_revocation(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    with zipfile.ZipFile(project / "input.zip", "w") as archive:
        archive.writestr("a.bin", b"\x00\xfe")
        archive.writestr("b.txt", b"OK")
    model = FakeModel([call("1", "archive_extract", path="input.zip", destination="output"), ModelTurn("ok")])
    async with runtime(tmp_path, lambda _: model, tools=build_file_tools(), approved=["archive_extract"]) as c:
        _, rid = await run(c, project)
        view = c.changes.list_changes(rid)
        first, second = view["changes"]
        detail = c.changes.detail(rid, first["id"])
        assert detail["binary"] and detail["diff"] is None and not detail["truncated"]
        manual = project / second["path"]
        manual.write_bytes(b"user edit")
        with pytest.raises(StateError):
            await c.changes.decide(rid, "restore", **selection(view))
        assert (project / first["path"]).read_bytes() == b"\x00\xfe" and manual.read_bytes() == b"user edit"
        current = c.changes.list_changes(rid)
        assert current["changes"][1]["state"] == "conflict"
        (c.data_dir / "config.yaml").write_text("sandbox:\n  mode: read-only\n")
        revoked = c.changes.list_changes(rid)
        assert all(item["state"] == "blocked" for item in revoked["changes"])
        with pytest.raises(PermissionError):
            await c.changes.decide(rid, "restore", **selection(revoked))
        assert manual.read_bytes() == b"user edit"


async def test_two_real_proposals_one_target_select_then_restore(tmp_path):
    project = tmp_path / "project"
    out = project / "result.txt"
    parent = FakeModel([delegate("first", "second", role="worker"), ModelTurn("review")])
    authors = []

    def factory(settings):
        if not (binding := settings.get("_local_task")):
            return parent
        authors.append(binding["worker_id"])
        return FakeModel([call("new", path="result.txt", content=binding["worker_id"]), ModelTurn("ready")])

    async with runtime(tmp_path, factory, capacity=3, tools=build_file_tools(),
                       approved=["task_delegate", "file_write"]) as c:
        rid = (await submit(c, project, "work", workspace_strategy="isolated"))["id"]
        assert (await c.wait(rid, timeout=20)).status == "completed"
        view = c.changes.list_changes(rid)
        assert not out.exists() and len(authors) == 2
        one, two = view["changes"]
        assert {one["worker_id"], two["worker_id"]} == set(authors)
        assert {one["worker_title"], two["worker_title"]} == {"Reader 0", "Reader 1"}
        assert one["state"] == two["state"] == "ready"
        assert one["action"] == two["action"] == "apply"
        with pytest.raises(StateError):
            await c.changes.decide(rid, "apply", **selection(view))
        assert not out.exists()
        live = await c.changes.decide(rid, "apply", **selection(view, one["id"]))
        assert out.read_text() == one["worker_id"]
        assert next(item for item in live["changes"] if item["id"] == two["id"])["state"] == "conflict"
        undo, = [item for item in live["changes"] if item["action"] == "restore"]
        await c.changes.decide(rid, "restore", **selection(live, undo["id"]))
        assert not out.exists()


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Real Windows ProcessContainer")
@pytest.mark.parametrize("shell", [False, True])
async def test_command_tree_add_modify_delete_and_byte_exact_restore(tmp_path, shell):
    if not native_probe()["available"]:
        pytest.skip("Windows MXC is unavailable")
    project = tmp_path / "project"
    nested = project / "folder" / "sub"
    nested.mkdir(parents=True)
    (nested / "deleted.txt").write_bytes(b"gone\r\n\r\n")
    (project / "edit.txt").write_bytes(b"before\r\n")
    if shell:
        turn = call("exec", "shell_exec", backend="powershell51", script=(
            "Set-Content -NoNewline -LiteralPath 'edit.txt' -Value 'after';"
            "Set-Content -NoNewline -LiteralPath 'new.txt' -Value 'new';"
            "[System.IO.File]::Delete('folder/sub/deleted.txt');"
            "[System.IO.Directory]::Delete('folder/sub');"
            "[System.IO.Directory]::Delete('folder')"))
    else:
        program = ("from pathlib import Path; Path('edit.txt').write_bytes(b'after'); Path('new.txt').touch();"
                   "Path('folder/sub/deleted.txt').unlink(); Path('folder/sub').rmdir(); Path('folder').rmdir()")
        turn = call("exec", "process_exec", executable=sys.executable, argv=["-I", "-B", "-c", program])
    model = FakeModel([turn, ModelTurn("ready")])
    supervisor = ProcessSupervisor()
    try:
        async with runtime(tmp_path, lambda _: model, tools=[ProcessTool(supervisor, shell=shell)],
                           approved=[turn.tool_calls[0].name]) as c:
            _, rid = await run(c, project)
            result = c.store.tool_executions(rid)[0]["result"]
            assert not result["is_error"], result["content"]
            assert not nested.exists() and (project / "new.txt").exists(), list(project.iterdir())
            view = c.changes.list_changes(rid)
            assert {item["kind"] for item in view["changes"]} == {"added", "modified", "deleted"}
            assert any("其他程序" in warning for warning in view["warnings"])
            await c.changes.decide(rid, "restore", **selection(view))
            assert (nested / "deleted.txt").read_bytes() == b"gone\r\n\r\n"
            assert (project / "edit.txt").read_bytes() == b"before\r\n"
            assert not (project / "new.txt").exists()
    finally:
        await supervisor.close()


async def test_new_nested_path_copied_at_sealing_and_later_user_edit_is_never_overwritten(tmp_path):
    project = tmp_path / "project"
    parent = FakeModel([delegate("first", role="worker"), ModelTurn("ready")])
    child = FakeModel([call("out", path="nested/deeper/new.txt", content="edited"), ModelTurn("ready")])
    async with runtime(tmp_path, lambda cfg: child if cfg.get("_local_task") else parent,
                       tools=build_file_tools(), approved=["task_delegate", "file_write"]) as c:
        rid = (await submit(c, project, "work", workspace_strategy="isolated"))["id"]
        assert (await c.wait(rid, timeout=20)).status == "completed"
        view = c.changes.list_changes(rid)
        proposal, = view["changes"]
        item = project / proposal["path"]
        assert not item.parent.exists()
        worker = c.tasks.subagent_ticket(rid)["workers"][0]
        (Path(worker["cwd"]) / proposal["path"]).write_bytes(b"not reviewed")
        accepted = await c.changes.decide(rid, "apply", **selection(view))
        assert item.read_bytes() == b"edited"
        undo, = [change for change in accepted["changes"] if change["action"] == "restore"]
        item.write_bytes(b"user amendment")
        with pytest.raises(StateError):
            await c.changes.decide(rid, "restore", **selection(accepted, undo["id"]))
        assert item.read_bytes() == b"user amendment"


def test_profile_capture_visits_only_the_writable_cuts(tmp_path, monkeypatch):
    from aster.changes.files import scan
    from aster.sandbox.policy import SandboxPolicy
    project, data, external = tmp_path / "project", tmp_path / "state", tmp_path / "external"
    private = project / "results" / "reference"
    allowed = private / "derived"
    for directory in (project / "raw", external, allowed, project / "results" / "denied"):
        directory.mkdir(parents=True)
    (project / "results" / "ok.txt").write_bytes(b"1")
    (allowed / "ok.txt").write_bytes(b"2")
    (private / "private.dat").write_bytes(b"should never be scanned")
    rules = {"read_only": ["raw", "results/reference", str(external)],
             "read_write": ["results", "results/reference/derived"], "deny": ["results/denied"]}
    scope = SandboxPolicy("workspace-write", False, data, (project, external), workspace=project,
                          profile="research", directories=rules)
    visited = []
    real = os.scandir

    def inspect(path):
        visited.append(Path(path))
        return real(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", inspect)
        result = scan(scope)
    assert result.files == {project / "results" / "ok.txt": b"1", allowed / "ok.txt": b"2"}
    assert visited == [project / "results", allowed]


@pytest.mark.parametrize("name", ["nested/.env.development", "private-key.pem", "user/credentials.yaml",
                                  ".git/HEAD", "secret.txt", ".aster/work/record", "../foreign",
                                  "token.json", "cache.db", "dir/.ssh/id_rsa"])
def test_exclusion_at_any_depth(name):
    assert protected_path(name)


def test_bounded_previews_and_content_heuristics():
    assert contains_secret(b"secret = ghp_" + b"A" * 40)
    assert contains_secret(b"-----BEGIN " + b"RSA PRIVATE KEY-----")
    assert contains_secret(b"api_key: " + b"Z" * 32)
    assert not contains_secret(b'print("No credentials here")')
    assert not protected_path("research/output.txt")
    text = preview("result.txt", None, b"line\n" * 40_000)
    assert text["truncated"] and len(text["diff"]) <= 64_000


async def test_size_limited_or_sensitive_files_are_skipped_without_breaking_tool(tmp_path, monkeypatch):
    from aster.changes import capture
    project = tmp_path / "project"
    fake_key = "ghp_" + "A" * 38
    model = FakeModel([call("a", path="report.txt", content=fake_key),
                       call("b", path="ordinary.txt", content="X" * 500),
                       call("c", path="small.txt", content="OK"), ModelTurn("done")])
    monkeypatch.setattr(capture, "MAX_FILE_BYTES", 200)
    async with runtime(tmp_path, lambda _: model, tools=build_file_tools(), approved=["file_write"]) as c:
        _, rid = await run(c, project)
        assert (project / "report.txt").read_text() == fake_key
        view = c.changes.list_changes(rid)
        assert [item["path"] for item in view["changes"]] == ["small.txt"] and view["warnings"]
        assert "report" not in str(view) and fake_key not in str(view)
        assert not c.store.connection.execute("SELECT * FROM workspace_change_stage").fetchall()


async def test_user_change_between_two_tools_is_preserved_on_restore(tmp_path):
    project = tmp_path / "project"
    path = project / "work.txt"

    def edit(messages, tools):
        path.write_bytes(b"human")
        return call("update", path="work.txt", mode="overwrite", expected_hash=version("human"),
                    content="new")

    model = FakeModel([call("new", path="work.txt", content="one"), edit, ModelTurn("done")])
    async with runtime(tmp_path, lambda _: model, tools=build_file_tools(), approved=["file_write"]) as c:
        _, rid = await run(c, project)
        view = c.changes.list_changes(rid)
        assert view["warnings"] and {it["state"] for it in view["changes"]} == {"blocked", "ready"}
        ready, = [it for it in view["changes"] if it["state"] == "ready"]
        await c.changes.decide(rid, "restore", **selection(view, ready["id"]))
        assert path.read_bytes() == b"human"


async def test_partial_review_failure_remains_unknown_and_prevents_any_replay(tmp_path, monkeypatch):
    from aster.changes import service
    project = tmp_path / "project"
    model = FakeModel([call(str(i), path=f"{i}.txt", content="keep") for i in range(3)] + [ModelTurn("done")])
    real = service._publish
    seen = []

    def interrupted(path, expected, data):
        seen.append(path.name)
        real(path, expected, data)
        if len(seen) == 2:
            raise OSError("synthetic lost acknowledgement")

    monkeypatch.setattr(service, "_publish", interrupted)
    async with runtime(tmp_path, lambda _: model, tools=build_file_tools(), approved=["file_write"]) as c:
        sid, rid = await run(c, project)
        view = c.changes.list_changes(rid)
        with pytest.raises(StateError):
            await c.changes.decide(rid, "restore", **selection(view))
        assert seen == ["0.txt", "1.txt"] and (project / "2.txt").exists()
        operation = c.store.tool_executions(rid)[-1]
        assert operation["state"] == "outcome_unknown" and operation["result"]["data"] == {"completed": 1}
        assert c.store.has_unresolved(sid)
    async with runtime(tmp_path, lambda _: pytest.fail("must not call a model")) as c:
        assert c.store.has_unresolved(sid)
        after = c.changes.list_changes(rid)
        assert [it["state"] for it in after["changes"]] == ["restored", "unknown", "blocked"]
        for request in (view, after):
            with pytest.raises(StateError):
                await c.changes.decide(rid, "restore", **selection(request))
        assert seen == ["0.txt", "1.txt"] and (project / "2.txt").exists()


async def test_unacknowledged_operator_intent_survives_shutdown_as_unknown(tmp_path):
    project = tmp_path / "project"
    model = FakeModel([call("new", path="first.txt", content="saved"), ModelTurn("done")])
    async with runtime(tmp_path, lambda _: model, tools=build_file_tools(), approved=["file_write"]) as c:
        sid, rid = await run(c, project)
        view = c.changes.list_changes(rid)
        pending = c.store.prepare_tool(sid, rid, ToolCall("operator_fixture", "operator_workspace_restore",
                                                        selection(view)), risk="write", replay_safe=False)
        c.store.mark_dispatching(pending["id"])
    async with runtime(tmp_path, lambda _: pytest.fail("must not call a model")) as c:
        assert c.store.tool_execution(pending["id"])["state"] == "outcome_unknown"
        assert c.changes.list_changes(rid)["changes"][0]["state"] == "blocked"
        assert (project / "first.txt").read_text() == "saved"


async def test_concurrent_decisions_same_revision_have_only_one_effect(tmp_path):
    project = tmp_path / "project"
    model = FakeModel([call("new", path="first.txt", content="saved"), ModelTurn("done")])
    async with runtime(tmp_path, lambda _: model, tools=build_file_tools(), approved=["file_write"]) as c:
        _, rid = await run(c, project)
        view = c.changes.list_changes(rid)
        replies = await asyncio.gather(*(c.changes.decide(rid, "restore", **selection(view)) for _ in range(2)),
                                       return_exceptions=True)
        assert sorted(type(reply).__name__ for reply in replies) == ["SessionBusy", "dict"]
        assert not (project / "first.txt").exists()
        ledger = [entry for entry in c.store.tool_executions(rid) if entry["tool_name"].startswith("operator_")]
        assert len(ledger) == 1 and ledger[0]["state"] == "committed"


async def test_tampered_checkpoint_and_user_hardlink_rejected(tmp_path):
    project = tmp_path / "project"
    model = FakeModel([call("new", path="first.txt", content="saved"), ModelTurn("done")])
    async with runtime(tmp_path, lambda _: model, tools=build_file_tools(), approved=["file_write"]) as c:
        _, rid = await run(c, project)
        view = c.changes.list_changes(rid)
        target, peer = project / "first.txt", tmp_path / "manual.txt"
        os.link(target, peer)
        with pytest.raises(StateError):
            await c.changes.decide(rid, "restore", **selection(view))
        assert target.read_text() == peer.read_text() == "saved"
        peer.unlink()
        with c.store.transaction() as db:
            db.execute("UPDATE workspace_changes SET changed=? WHERE run_id=?", (b"other", rid))
        with pytest.raises(StateError):
            await c.changes.decide(rid, "restore", **selection(view))
        assert target.read_text() == "saved"


async def test_profile_additional_root_checkpoint_and_revocation(tmp_path):
    project = tmp_path / "project"
    output = tmp_path / "external"
    output.mkdir()
    report = output / "report.txt"
    model = FakeModel([call("first", path=str(report), content="saved"), ModelTurn("done")])
    async with runtime(tmp_path, lambda _: model, tools=build_file_tools(), approved=["file_write"]) as c:
        settings = {"permissions": {"auto_approve_tools": ["file_write"]},
                    "sandbox": {"profile": "reports", "profiles": {"reports": {"read_write": [str(output)]}}}}
        (c.data_dir / "config.yaml").write_text(json.dumps(settings))
        _, rid = await run(c, project)
        view = c.changes.list_changes(rid)
        assert view["changes"][0]["path"] == str(report)
        (c.data_dir / "config.yaml").write_text("{}")
        with pytest.raises(PermissionError):
            await c.changes.decide(rid, "restore", **selection(view))
        assert report.read_bytes() == b"saved"


async def test_manual_save_during_temporary_flush_does_not_replace_it(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    path = project / "score.txt"
    path.write_bytes(b"original")
    model = FakeModel([
        call("1", path="score.txt", mode="overwrite", expected_hash=version("original"), content="proposed"),
        ModelTurn("done"),
    ])
    async with runtime(tmp_path, lambda _: model, tools=build_file_tools(), approved=["file_write"]) as c:
        sid, rid = await run(c, project)
        view = c.changes.list_changes(rid)
        flush = os.fsync

        def interrupt(fd):
            flush(fd)
            path.write_bytes(b"new-manual-version")

        monkeypatch.setattr(os, "fsync", interrupt)
        with pytest.raises(StateError):
            await c.changes.decide(rid, "restore", **selection(view))
        assert path.read_bytes() == b"new-manual-version"
        assert not c.store.has_unresolved(sid)
        assert c.changes.list_changes(rid)["changes"][0]["state"] == "conflict"


async def test_record_limit_is_truthful_and_ttl_does_not_roll_back_user_files(tmp_path, monkeypatch):
    from aster.changes import records
    project = tmp_path / "project"
    model = FakeModel([call("first", path="one.txt", content="item1"),
                       call("next", path="two.txt", content="item2"), ModelTurn("done")])
    monkeypatch.setattr(records, "MAX_ROWS", 1)
    async with runtime(tmp_path, lambda _: model, tools=build_file_tools(), approved=["file_write"]) as c:
        _, rid = await run(c, project)
        view = c.changes.list_changes(rid)
        assert [item["path"] for item in view["changes"]] == ["one.txt"] and view["warnings"]
        assert not c.store.connection.execute("SELECT * FROM workspace_change_stage").fetchall()
        assert all(not e["result"]["is_error"] for e in c.store.tool_executions(rid))
        with c.store.transaction() as db:
            db.execute("UPDATE runs SET updated_at=0 WHERE id=?", (rid,))
    async with runtime(tmp_path, lambda _: pytest.fail("cleanup is offline")) as c:
        assert not c.changes.has_record(rid)
        assert c.store.get_run(rid)["status"] == "completed"
        assert (project / "one.txt").read_text() == "item1" and (project / "two.txt").read_text() == "item2"


async def test_expired_or_over_budget_preimages_do_not_cross_sessions(tmp_path, monkeypatch):
    from aster.changes import records
    monkeypatch.setattr(records, "TOTAL_LIMIT", 8)
    async with runtime(tmp_path, lambda _: FakeModel([call("new", path="one.txt", content="sample"),
                                                     ModelTurn("done")]), tools=build_file_tools(),
                       approved=["file_write"]) as c:
        first, earlier = await run(c, tmp_path / "first")
        prior = c.changes.list_changes(earlier)
        second, later = await run(c, tmp_path / "second")
        assert not c.changes.recorded_runs(first) and c.changes.recorded_runs(second) == [later]
        assert not c.changes.has_record(earlier)
        with pytest.raises(StateError):
            await c.changes.decide(later, "restore", **selection(prior))
        assert (tmp_path / "first/one.txt").read_text() == (tmp_path / "second/one.txt").read_text() == "sample"


async def test_shared_worker_project_edits_are_owned_by_parent_only(tmp_path):
    project = tmp_path / "project"
    path = project / "new.txt"
    parent = FakeModel([delegate("write output", role="worker"), ModelTurn("ok")])
    child = FakeModel([call("save", path=str(path), content="inside"), ModelTurn("done")])
    async with runtime(tmp_path, lambda s: child if s.get("_local_task") else parent,
                       tools=build_file_tools(), approved=["task_delegate", "file_write"]) as c:
        rid = (await submit(c, project, "work", workspace_strategy="shared"))["id"]
        assert (await c.wait(rid, timeout=12)).status == "completed"
        worker = c.tasks.subagent_ticket(rid)["workers"][0]
        view = c.changes.list_changes(rid)
        item, = view["changes"]
        assert item["action"] == "restore" and item["worker_id"] == worker["id"]
        assert path.read_text() == "inside"
        with pytest.raises(PermissionError):
            c.changes.list_changes(worker["run_id"])
        await c.changes.decide(rid, "restore", **selection(view))
        assert not path.exists()


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Actual Windows path and file identities")
def test_scan_verifies_each_open_handle_without_rewalking_every_ancestor(tmp_path, monkeypatch):
    import _winapi

    from aster.changes import files
    from aster.sandbox import paths
    from aster.sandbox.policy import SandboxPolicy
    project, outside = tmp_path / "project", tmp_path / "other"
    project.mkdir()
    outside.mkdir()
    for idx in range(40):
        (project / f"{idx}.txt").write_bytes(b"regular")
    (outside / "a.txt").write_bytes(b"private")
    (project / "linked.txt").hardlink_to(outside / "a.txt")
    _winapi.CreateJunction(str(outside), str(project / "junction"))
    components, handles = [], []
    check_path = paths._check_local_components
    check_handle = files._validate_open_path

    def counted(path, *, must_exist):
        components.append(path)
        check_path(path, must_exist=must_exist)

    def verified(path, fd):
        handles.append(path)
        check_handle(path, fd)

    monkeypatch.setattr(paths, "_check_local_components", counted)
    monkeypatch.setattr(files, "_validate_open_path", verified)
    try:
        scope = SandboxPolicy("workspace-write", False, tmp_path / "state", (project,), workspace=project)
        tree = files.scan(scope)
        assert set(handles) == set(tree.files) == {project / f"{idx}.txt" for idx in range(40)}
        assert tree.skipped == {project / "linked.txt", project / "junction"}
        assert len(components) < 10 and project in components
        with (project / "0.txt").open("rb") as opened, pytest.raises(PermissionError):
            check_handle(project / "1.txt", opened.fileno())
    finally:
        (project / "junction").rmdir()


def test_replaced_scanned_directory_invalidates_new_ordinary_file(tmp_path):
    from aster.changes.files import _read_regular
    directory = tmp_path / "original"
    directory.mkdir()
    stamp = directory.lstat()
    directory.rename(tmp_path / "moved")
    directory.mkdir()
    child = directory / "other.txt"
    child.write_bytes(b"not authorized by the earlier walk")
    with pytest.raises(PermissionError):
        _read_regular(child, child.lstat(), parent=stamp)
