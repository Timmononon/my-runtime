"""Supervised private copies, with real queue, policy, ledger and Windows launches."""
import asyncio
import hashlib
import json
import os
import sys
import threading
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_subagent_batches import configure, extra
from test_subagent_runtime import delegate, evidence, runtime
from test_subagent_workflows_runtime import submit

from aster.api.subagents import SubagentOptions, supervised_detail
from aster.domain import ModelTurn, ToolCall
from aster.engine import FakeModel
from aster.platform.processes import ProcessSupervisor
from aster.sandbox.native import native_probe
from aster.state import StateError
from aster.tasks import workspaces as copies
from aster.tools.files import build_file_tools
from aster.tools.process import ProcessTool


def call(name, op, **args):
    return ModelTurn(tool_calls=[ToolCall(name, op, args)])


def project(tmp_path):
    folder = tmp_path / "工作区"
    folder.mkdir()
    (folder / "source.txt").write_text("original")
    (folder / "nested").mkdir()
    (folder / "nested" / "also.txt").write_text("nested")
    (folder / "nested" / ".env.dev").write_text("fixture only")
    (folder / "nested" / "sample.txt").write_text("ghp_" + "x" * 40)
    (folder / ".git").mkdir()
    (folder / ".git" / "config").write_text("ignored")
    (folder / "dist").mkdir()
    (folder / "dist" / "large.dll").write_bytes(b"ignored")
    (folder / "credentials.yaml").write_text("test: true")
    return folder


@pytest.mark.parametrize("daemon", [False, True])
async def test_copy_scope_and_receipt_survive_verification_without_changing_the_source(tmp_path, daemon):
    root = project(tmp_path)
    source = root / "source.txt"
    plan = delegate("Read source and deliver", role="worker")
    plan.tool_calls[0].arguments["workers"][0].update(required_reads=[str(source)],
                                                      required_writes=[str(root / "review.txt")])
    parent = FakeModel([plan, ModelTurn("Proposals only")])
    reader = FakeModel([ModelTurn("Receipts verified")])
    child = FakeModel([
        call("input", "file_read", path="source.txt"),
        call("write", "file_write", path="review.txt", content="pending"),
        ModelTurn("Delivered review.txt"),
    ])
    seen = []

    def factory(settings):
        if not (binding := settings.get("_local_task")):
            return parent
        if binding.get("is_verifier"):
            return reader
        copy = Path(settings["cwd"])
        assert copy.is_relative_to(root / ".aster" / "work")
        assert sorted(file.name for file in copy.iterdir()) == ["nested", "source.txt"]
        assert {p.name for p in (copy / "nested").iterdir()} == {"also.txt"}
        assert (copy / "source.txt").read_text() == "original"
        assert not source.samefile(copy / "source.txt")
        assert binding["workspace_strategy"] == "isolated"
        seen.append(copy)
        return child

    async with runtime(tmp_path, factory, tools=build_file_tools(), approved=["task_delegate", "file_write"]) as c:
        if daemon:
            await c.tasks.start()
        rid = (await submit(c, root, "work", workspace_strategy="isolated", verify=True))["id"]
        result = await c.wait(rid, timeout=20)
        details = supervised_detail(c, rid)
        assert result.status == "completed" and details["state"] == "completed", (result, details)
        worker, verifier = details["workers"]
        assert worker["workspace_strategy"] == "isolated" and worker["workspace_state"] == "sealed"
        assert verifier["workspace_strategy"] == "read-only"
        assert "workspace_strategy" in reader.calls[0]["messages"][-1].content
        assert worker["evidence"]["file_read_count"] == 1 and not worker["evidence"]["gaps"]
        assert worker["required_writes"] == [str(root / "review.txt")]
        copy, = seen
        assert source.read_text() == "original" and not (root / "review.txt").exists()
        # Only files verified to be the unmodified Runtime-created copies are reclaimed.
        assert not (copy / "source.txt").exists() and (copy / "review.txt").read_text() == "pending"
        assert evidence(parent.calls[-1]["messages"])["workers"][0]["application"] == "not_applied"
        assert "workspace_strategy" not in c.store.tool_executions(rid)[0]["arguments"]


@pytest.mark.parametrize("value", [None, "", "host", [], 1, True])
async def test_only_owner_selects_strategy(tmp_path, value):
    async with runtime(tmp_path, lambda _: pytest.fail("No model request")) as c:
        with pytest.raises(ValidationError):
            SubagentOptions(workspace_strategy=value)
        with pytest.raises(ValueError):
            await submit(c, tmp_path / "workspace", "work", workspace_strategy=value)
        assert not c.tasks.list_tickets()


async def test_read_only_ceiling_never_creates_copy_inside_project(tmp_path):
    root = project(tmp_path)
    parent = FakeModel([delegate("Check", role="worker"), ModelTurn("Checked")])
    child = FakeModel([ModelTurn("Done")])
    async with runtime(tmp_path, lambda cfg: child if cfg.get("_local_task") else parent) as c:
        configure(c, sandbox={"mode": "read-only"})
        rid = (await submit(c, root, "work", workspace_strategy="isolated"))["id"]
        assert (await c.wait(rid, timeout=10)).status == "completed"
        worker, = c.tasks.get_ticket(c.tasks.subagent_ticket(rid)["id"])["workers"]
        assert worker["workspace_strategy"] == "read-only"
        assert Path(worker["cwd"]).is_relative_to(c.data_dir)
        assert not (root / ".aster").exists()


@pytest.mark.parametrize("reason", ["large", "count", "total", "secret", "links", "replaced"])
async def test_refuse_incomplete_or_preoccupied_copies_before_worker_dispatch(tmp_path, monkeypatch, reason):
    root = project(tmp_path)
    plan = delegate("Complete", role="worker")
    if reason == "large":
        monkeypatch.setattr(copies, "MAX_FILE_BYTES", 3)
    elif reason == "count":
        monkeypatch.setattr(copies, "MAX_FILES", 1)
    elif reason == "total":
        monkeypatch.setattr(copies, "MAX_TOTAL_BYTES", 9)
    elif reason == "secret":
        plan.tool_calls[0].arguments["workers"][0]["required_reads"] = ["nested/sample.txt"]
    elif reason == "links":
        os.link(root / "credentials.yaml", root / "link.txt")
        plan.tool_calls[0].arguments["workers"][0]["required_reads"] = ["link.txt"]
    parent = FakeModel([plan, ModelTurn("No changes")])

    def factory(settings):
        if settings.get("_local_task"):
            pytest.fail("An unsafe or incomplete project copy must not start")
        return parent

    async with runtime(tmp_path, factory, tools=build_file_tools()) as c:
        if reason == "replaced":
            stage = c.tasks.copies._stage

            def occupy(sid, snapshot, stop):
                preexisting = Path(snapshot["cwd"])
                preexisting.mkdir(parents=True)
                (preexisting / "user.txt").write_text("keep me")
                return stage(sid, snapshot, stop)

            monkeypatch.setattr(c.tasks.copies, "_stage", occupy)
        rid = (await submit(c, root, "work", workspace_strategy="isolated"))["id"]
        await c.wait(rid, timeout=14)
        ticket = c.tasks.subagent_ticket(rid)
        worker, = ticket["workers"]
        assert worker["state"] == "failed" and worker["workspace_state"] == "failed" and not worker["run_id"]
        assert worker["failure_reason"] in copies.COPY_ERRORS
        assert not c.store.list_runs(worker["session_id"])
        assert not (Path(worker["cwd"]) / "source.txt").exists()
        if reason == "replaced":
            assert (Path(worker["cwd"]) / "user.txt").read_text() == "keep me"


async def test_new_batch_never_sees_previous_copy_or_changes_original(tmp_path):
    root = project(tmp_path)
    parent = FakeModel([delegate("First", role="worker"), extra("Second", role="worker"),
                        ModelTurn("Review separately")])
    workers = []

    def factory(settings):
        if not settings.get("_local_task"):
            return parent
        cwd = Path(settings["cwd"])
        assert (cwd / "source.txt").read_text() == "original"
        assert not (cwd / "generated.txt").exists()
        workers.append(cwd)
        return FakeModel([call("output", "file_write", path="generated.txt", content=cwd.name),
                          ModelTurn("Ready")])

    async with runtime(tmp_path, factory, tools=build_file_tools(), approved=["task_delegate", "file_write"]) as c:
        rid = (await submit(c, root, "auto", workspace_strategy="isolated"))["id"]
        result = await c.wait(rid, timeout=19)
        ticket = c.tasks.subagent_ticket(rid)
        assert result.status == "completed" and ticket["state"] == "completed", (result, ticket)
        assert [w["workspace_state"] for w in ticket["workers"]] == ["sealed", "sealed"]
        assert len(set(workers)) == 2 and all((f / "generated.txt").read_text() == f.name for f in workers)
        assert not (root / "generated.txt").exists()
        choices = c.changes.list_changes(rid)
        ids = [row["id"] for row in choices["changes"]]
        assert len(ids) == 2
        with pytest.raises(StateError):
            await c.changes.decide(rid, "apply", choices["revision"], ids)
        assert not (root / "generated.txt").exists()
        first = next(row for row in choices["changes"] if row["worker_id"] == workers[0].name)
        view = await c.changes.decide(rid, "apply", choices["revision"], [first["id"]])
        assert (root / "generated.txt").read_text() == workers[0].name
        assert any(row["state"] == "conflict" and row["worker_id"] == workers[1].name
                   for row in view["changes"])
        assert c.tasks.subagent_detail(rid)["state"] == "completed"


async def test_independent_writer_cannot_use_an_explicit_host_path(tmp_path):
    root = project(tmp_path)
    parent = FakeModel([delegate("Inspect", role="worker"), ModelTurn("Blocked")])
    child = FakeModel([call("bad", "file_write", path=str(root / "host.txt"), content="forbidden"),
                       ModelTurn("Unverified")])
    async with runtime(tmp_path, lambda cfg: child if cfg.get("_local_task") else parent,
                       tools=build_file_tools(), approved=["task_delegate", "file_write"]) as c:
        rid = (await submit(c, root, "work", workspace_strategy="isolated"))["id"]
        await c.wait(rid, timeout=10)
        worker, = c.tasks.subagent_ticket(rid)["workers"]
        assert worker["state"] == "failed" and worker["workspace_state"] == "aborted"
        assert not (root / "host.txt").exists()
        assert not (Path(worker["cwd"]) / "source.txt").exists()


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Windows MXC integration")
async def test_native_writers_can_edit_the_same_file_only_inside_their_own_copies(tmp_path):
    if not native_probe()["available"]:
        pytest.skip("Windows ProcessContainer is unavailable")
    root = project(tmp_path)
    source = root / "source.txt"
    parent = FakeModel([delegate("Python", "PowerShell", role="worker"), ModelTurn("Review conflicts")])
    supervisor = ProcessSupervisor()

    def factory(settings):
        binding = settings.get("_local_task")
        if not binding:
            return parent
        me = Path(settings["cwd"])

        def act(messages, tools):
            if messages[-1].content == "PowerShell":
                return call("ps", "shell_exec", backend="powershell51",
                            script="Set-Content -LiteralPath 'source.txt' -Value 'powershell'")
            ticket = c.tasks.get_ticket(binding["ticket_id"])
            other = next(Path(w["cwd"]) for w in ticket["workers"] if w["id"] != me.name)
            script = """
from pathlib import Path
import sys
assert Path("source.txt").read_text()=="original"
for path in sys.argv[1:]:
    try:
        Path(path).write_text("forbidden")
    except PermissionError:
        continue
    raise AssertionError("unexpected write grant")
Path("source.txt").write_text("python")
"""
            return call("py", "process_exec", executable=sys.executable, argv=[
                "-I", "-B", "-c", script, str(source), str(other / "source.txt")
            ])

        return FakeModel([act, ModelTurn("Pending")])

    try:
        async with runtime(tmp_path, factory, tools=[ProcessTool(supervisor), ProcessTool(supervisor, shell=True)],
                           approved=["task_delegate", "shell_exec", "process_exec"], capacity=1) as c:
            configure(c, sandbox={"mode": "danger-full-access"})
            rid = (await submit(c, root, "work", workspace_strategy="isolated"))["id"]
            result = await c.wait(rid, timeout=55)
            ticket = c.tasks.subagent_ticket(rid)
            assert result.status == "completed" and ticket["state"] == "completed", (result, ticket)
            assert source.read_text() == "original"
            assert {(Path(worker["cwd"]) / "source.txt").read_text().strip()
                    for worker in ticket["workers"]} == {"python", "powershell"}
            for worker in ticket["workers"]:
                receipt, = c.store.tool_executions(worker["run_id"])
                assert receipt["result"]["data"]["sandbox"] == {
                    "mode": "workspace-write", "backend": "mxc", "network_access": False,
                }
    finally:
        await supervisor.close()


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Windows MXC integration")
async def test_linked_project_script_nested_output_review_apply_and_restore(tmp_path):
    if not native_probe()["available"]:
        pytest.skip("Windows ProcessContainer is unavailable")
    root = tmp_path / "linked"
    root.mkdir()
    gitdir = tmp_path / "outside" / "worktrees" / "linked"
    gitdir.mkdir(parents=True)
    (gitdir / "config").write_text("ignored")
    marker = f"gitdir: {gitdir}\n"
    (root / ".git").write_text(marker)
    target = "out/new/score.txt"
    plan = delegate("Generate", role="worker")
    plan.tool_calls[0].arguments["workers"][0]["required_writes"] = [target]
    parent = FakeModel([plan, ModelTurn("Awaiting review")])
    worker = FakeModel([
        call("job", "process_exec", executable=sys.executable, argv=["-I", "-B", "-c",
             ("from pathlib import Path\n"
             "assert not Path('.git').is_file()\n"
             "Path('out/new').mkdir(parents=True)\n"
             "Path('out/new/score.txt').write_bytes(b'42\\r\\n')")]),
        ModelTurn("Proposed"),
    ])
    reader = FakeModel([ModelTurn("Verified supplied receipts")])

    def factory(settings):
        if binding := settings.get("_local_task"):
            return reader if binding.get("is_verifier") else worker
        return parent

    supervisor = ProcessSupervisor()
    try:
        async with runtime(tmp_path, factory, tools=[ProcessTool(supervisor)],
                           approved=["task_delegate", "process_exec"]) as c:
            rid = (await submit(c, root, "work", workspace_strategy="isolated", verify=True))["id"]
            result = await c.wait(rid, timeout=45)
            ticket = c.tasks.subagent_detail(rid)
            assert ticket["state"] == "completed" and result.status == "completed", (ticket, result)
            assert target in reader.calls[0]["messages"][-1].content and not (root / "out").exists()
            assert (root / ".git").read_text() == marker
            assert (gitdir / "config").read_text() == "ignored"
            view = c.changes.list_changes(rid)
            entry, = view["changes"]
            assert entry["path"] == target and entry["state"] == "ready"
            assert "42" in json.dumps(c.changes.detail(rid, entry["id"]))
            applied = await c.changes.decide(rid, "apply", view["revision"], [entry["id"]])
            assert (root / target).read_bytes() == b"42\r\n"
            undo, = [row for row in applied["changes"] if row["action"] == "restore"]
            await c.changes.decide(rid, "restore", applied["revision"], [undo["id"]])
            assert not (root / target).exists() and (root / ".git").read_text() == marker
            assert c.tasks.subagent_detail(rid)["state"] == "completed"
    finally:
        await supervisor.close()


@pytest.mark.parametrize("action", ["cancel", "revoke"])
async def test_suspended_copy_rechecks_live_authority_and_never_reruns(tmp_path, monkeypatch, action):
    root = project(tmp_path)
    parent = FakeModel([delegate("Must not start", role="worker"), ModelTurn("Stopped")])
    children = []
    staged, resume = threading.Event(), threading.Event()

    def factory(settings):
        if not settings.get("_local_task"):
            return parent
        children.append(settings["cwd"])
        return FakeModel([ModelTurn("Unexpected")])

    async with runtime(tmp_path, factory) as c:
        begin = c.changes.begin_isolation

        def hold(*args):
            begin(*args)
            staged.set()
            assert resume.wait(12)

        monkeypatch.setattr(c.changes, "begin_isolation", hold)
        rid = (await submit(c, root, "work", workspace_strategy="isolated"))["id"]
        try:
            assert await asyncio.to_thread(staged.wait, 8)
            before = c.tasks.subagent_ticket(rid)
            worker, = before["workers"]
            assert worker["workspace_state"] == "preparing" and worker["state"] == "queued"
            if action == "cancel":
                await c.tasks.cancel_subagent(rid, worker["id"], expected_revision=before["revision"])
            else:
                configure(c, sandbox={"mode": "read-only"})
        finally:
            resume.set()
        await c.wait(rid, timeout=18)
        assert not children and not c.store.list_runs(worker["session_id"])
        assert not (Path(worker["cwd"]) / "source.txt").exists()
        await c.tasks.start()
        await c.tasks.tick(ticket_id=before["id"])
        assert not children and not c.store.list_runs(worker["session_id"])
        with c.store._lock:
            assert not c.store.connection.execute("SELECT 1 FROM workspace_copy_files").fetchone()


async def test_substitution_of_issued_copy_directory_stops_admission(tmp_path, monkeypatch):
    root = project(tmp_path)
    parent = FakeModel([delegate("Try changing root", role="worker"), ModelTurn("No changes")])
    dispatched = []

    def factory(settings):
        if not settings.get("_local_task"):
            return parent
        dispatched.append(settings["cwd"])
        return FakeModel([ModelTurn("Unexpected")])

    async with runtime(tmp_path, factory) as c:
        original = c.tasks.copies.prepare

        async def replace(sid, snapshot):
            await original(sid, snapshot)
            path = Path(snapshot["cwd"])
            path.rename(path.with_name("displaced"))
            path.mkdir()
            (path / "source.txt").write_text("unrelated")
            with pytest.raises(StateError):
                c.tasks.copies.check(snapshot, must_exist=True)

        monkeypatch.setattr(c.tasks.copies, "prepare", replace)
        rid = (await submit(c, root, "work", workspace_strategy="isolated"))["id"]
        await c.wait(rid, timeout=15)
        worker, = c.tasks.subagent_ticket(rid)["workers"]
        assert not dispatched and worker["state"] == "failed" and not worker["run_id"]
        assert (Path(worker["cwd"]) / "source.txt").read_text() == "unrelated"
        assert (root / "source.txt").read_text() == "original"


async def test_restart_discards_stranded_baselines_without_replaying_or_publishing(tmp_path, monkeypatch):
    root = project(tmp_path)
    parent = FakeModel([delegate("Prepare", role="worker"), ModelTurn("Unverified")])
    child = FakeModel([call("output", "file_write", path="report.txt", content="survives"),
                       ModelTurn("Proposed")])

    async def lost_at_close(*args, **kwargs):
        pass

    async with runtime(tmp_path, lambda cfg: child if cfg.get("_local_task") else parent,
                       tools=build_file_tools(), approved=["task_delegate", "file_write"]) as c:
        # Reproduce the durable state immediately before sealing, after a client
        # lost the last dispatch acknowledgement. Do not stop unrelated tasks.
        monkeypatch.setattr(c.tasks.copies, "settle", lost_at_close)
        rid = (await submit(c, root, "work", workspace_strategy="isolated"))["id"]
        await c.wait(rid, timeout=12)
        worker, = c.tasks.subagent_ticket(rid)["workers"]
        assert worker["workspace_state"] == "ready"
        folder = Path(worker["cwd"])
        assert (folder / "source.txt").is_file() and (folder / "report.txt").is_file()
    async with runtime(tmp_path, lambda _: pytest.fail("No retry")) as reopened:
        await reopened.tasks.start()
        worker, = reopened.tasks.subagent_ticket(rid)["workers"]
        assert worker["workspace_state"] == "aborted"
        assert not reopened.changes.list_changes(rid)["changes"]
        assert len(reopened.store.tool_executions(worker["run_id"])) == 1
        assert not (folder / "source.txt").exists() and (root / "source.txt").read_text() == "original"
        assert (folder / "report.txt").read_text() == "survives" and not (root / "report.txt").exists()


def test_discard_only_runtime_owned_unchanged_files(tmp_path):
    folder = tmp_path / "temporary"
    folder.mkdir()
    stamp = copies._identity(folder.lstat())
    paths = {key: folder / key for key in ("unchanged", "replacement", "changed", "linked")}
    manifest = {}
    for name, path in paths.items():
        path.write_bytes(b"init")
        manifest[name] = (copies._identity(path.lstat()), hashlib.sha256(b"init").hexdigest())
    paths["replacement"].rename(folder / "old")
    paths["replacement"].write_bytes(b"init")
    paths["changed"].write_bytes(b"user-edited")
    outside = tmp_path / "outside"
    os.link(paths["linked"], outside)
    copies._discard_unchanged(folder, stamp, json.loads(json.dumps(manifest)))
    assert not paths["unchanged"].exists()
    assert paths["replacement"].read_bytes() == paths["linked"].read_bytes() == outside.read_bytes() == b"init"
    assert paths["changed"].read_bytes() == b"user-edited"


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Windows MXC integration")
async def test_profile_mapped_to_copy_and_external_grants_are_read_only(tmp_path):
    if not native_probe()["available"]:
        pytest.skip("Windows ProcessContainer is unavailable")
    root = project(tmp_path)
    (root / "raw").mkdir()
    (root / "raw" / "input.txt").write_text("frozen")
    (root / "output").mkdir()
    external = tmp_path / "external"
    external.mkdir()
    (external / "input.txt").write_text("external")
    parent = FakeModel([delegate("Use profile", role="worker"), ModelTurn("Review proposed output")])
    supervisor = ProcessSupervisor()
    script = """
import sys
from pathlib import Path
ext = Path(sys.argv[1])
assert (ext / "input.txt").read_text() == "external"
assert Path("raw/input.txt").read_text() == "frozen"
assert not Path("nested/also.txt").is_file()
for path in ["raw/input.txt", "new.txt", ext / "forbidden.txt"]:
    try:
        Path(path).write_text("forbidden")
    except PermissionError:
        continue
    raise AssertionError("unexpected write grant")
Path("output/result.txt").write_text("proposal")
"""
    child = FakeModel([call("script", "process_exec", executable=sys.executable,
                            argv=["-I", "-B", "-c", script, str(external)]), ModelTurn("Pending")])
    try:
        async with runtime(tmp_path, lambda cfg: child if cfg.get("_local_task") else parent,
                           tools=[ProcessTool(supervisor)], approved=["task_delegate", "process_exec"]) as c:
            configure(c, sandbox={"profile": "research", "profiles": {"research": {
                "read_only": ["."], "read_write": ["output", str(external)], "deny": ["nested"],
            }}})
            rid = (await submit(c, root, "work", workspace_strategy="isolated"))["id"]
            result = await c.wait(rid, timeout=28)
            worker, = c.tasks.subagent_ticket(rid)["workers"]
            assert result.status == "completed" and worker["state"] == "completed", (
                result, worker, c.store.tool_executions(worker["run_id"])
            )
            assert worker["workspace_state"] == "sealed"
            assert not (root / "output" / "result.txt").exists()
            assert not (external / "forbidden.txt").exists()
            assert (Path(worker["cwd"]) / "output" / "result.txt").read_text() == "proposal"
    finally:
        await supervisor.close()


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Windows MXC integration")
@pytest.mark.parametrize("case", ["new", "modified", "unchanged", "nonzero", "revoke"])
async def test_declared_command_outputs_are_proved_by_actual_copy_hashes(tmp_path, case, monkeypatch):
    if not native_probe()["available"]:
        pytest.skip("Windows ProcessContainer is unavailable")
    root = project(tmp_path)
    target = "source.txt" if case in {"modified", "unchanged"} else "created.txt"
    plan = delegate("Create output", role="worker")
    plan.tool_calls[0].arguments["workers"][0]["required_writes"] = [str(root / target)]
    parent = FakeModel([plan, ModelTurn("Pending review")])
    script = ("from pathlib import Path\n"
              "print('declared_outputs: simulated success is never evidence')\n"
              f"Path({target!r}).write_text({'original' if case == 'unchanged' else 'changed'!r})\n"
              f"raise SystemExit({2 if case == 'nonzero' else 0})\n")
    child = FakeModel([call("op", "process_exec", executable=sys.executable,
                            argv=["-I", "-B", "-c", script]), ModelTurn("Done")])
    supervisor = ProcessSupervisor()
    try:
        async with runtime(tmp_path, lambda cfg: child if cfg.get("_local_task") else parent,
                           tools=[ProcessTool(supervisor)], approved=["task_delegate", "process_exec"]) as c:
            if case == "revoke":
                execute = supervisor.run

                async def revoke_after_exit(*args, **kwargs):
                    outcome = await execute(*args, **kwargs)
                    configure(c, sandbox={"mode": "read-only"})
                    return outcome

                monkeypatch.setattr(supervisor, "run", revoke_after_exit)
            rid = (await submit(c, root, "work", workspace_strategy="isolated"))["id"]
            outcome = await c.wait(rid, timeout=40)
            worker, = c.tasks.subagent_ticket(rid)["workers"]
            receipt, = c.store.tool_executions(worker["run_id"])
            data = receipt["result"]["data"]
            assert not (root / "created.txt").exists() and (root / "source.txt").read_text() == "original"
            if case in {"new", "modified"}:
                assert outcome.status == "completed" and worker["workspace_state"] == "sealed", (outcome, worker)
                record, = supervised_detail(c, rid)["workers"][0]["evidence"]["records"]
                digest = hashlib.sha256(b"changed").hexdigest()
                assert record["outputs"] == [{"path": target, "sha256": digest}]
                assert data["declared_outputs"][0]["before_sha256"] == (
                    hashlib.sha256(b"original").hexdigest() if case == "modified" else None)
            else:
                assert not data.get("declared_outputs")
                assert worker["state"] != "completed" and worker.get("workspace_state") != "sealed"
    finally:
        await supervisor.close()
