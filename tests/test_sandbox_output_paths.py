"""Windows output paths must be chosen before a command can have effects."""
import asyncio
import base64
import os
import sys
import uuid
from pathlib import Path

import pytest

from aster.domain import ToolCall, ToolContext
from aster.engine.dispatcher import Dispatcher
from aster.maintenance import backup_bundle, resolve_artifact, restore_bundle
from aster.platform import filesystem
from aster.platform.processes import ProcessSupervisor, _output_artifact
from aster.policy import PermissionPolicy
from aster.sandbox import SandboxPolicy, native
from aster.state import Store
from aster.tools.process import ProcessTool
from aster.tools.registry import Registry

pytestmark = [pytest.mark.windows, pytest.mark.skipif(os.name != "nt", reason="Windows path lengths")]


def units(path):
    return len(str(path).encode("utf-16-le")) // 2


def directory(root, size):
    # Python's code-point count still fits at 218 while UTF-16 needs a short name.
    path = root / ("🗂" * 5 + "x" * (size - units(root) - 11))
    assert units(path) == size
    return path


@pytest.fixture
def paths(tmp_path, monkeypatch):
    # Exercise the same branch on CI machines that opted into Win32 long paths.
    if not filesystem._legacy_win32_paths():
        monkeypatch.setattr(filesystem, "_legacy_win32_paths", lambda: True)
    root = tmp_path.resolve()
    work, state = root / "project", root / "state"
    work.mkdir()
    state.mkdir()
    return work, state


@pytest.mark.parametrize("size", [215, 216, 218, 225, 226, 232, 233])
def test_utf16_boundary_and_unabridged_registry_identity(paths, size):
    _, state = paths
    parent = directory(state / "artifacts", size)
    slot = _output_artifact(parent, "stdout")
    if size == 233:
        assert slot is None
        return
    path, identity = slot
    assert path.parent == parent and units(path) < 260
    legacy = parent / f"{identity}-stdout.txt"
    assert uuid.UUID(identity).hex == identity and len(identity) == 32
    if size <= 215:
        assert path == legacy
    else:
        token = base64.urlsafe_b64encode(uuid.UUID(identity).bytes).decode().rstrip("=")
        assert path.name == (f"{token}-stdout.txt" if size <= 225 else f"{token}.txt")
    if size == 218:
        assert len(str(legacy)) < 260 and units(legacy) == 262 and units(path) == 252


def test_no_rename_when_long_paths_are_supported(paths, monkeypatch):
    _, state = paths
    monkeypatch.setattr(filesystem, "_legacy_win32_paths", lambda: False)
    path, identity = _output_artifact(directory(state, 218), "stderr")
    assert path.name == f"{identity}-stderr.txt"


@pytest.mark.parametrize(("backend", "size"), [("python", 218), ("powershell51", 232)])
async def test_real_mxc_compact_artifacts_can_be_downloaded_and_restored(paths, backend, size):
    if not native.native_probe()["available"]:
        pytest.skip("Windows ProcessContainer is not available")
    work, state = paths
    outputs = directory(state / "artifacts", size)
    store = Store(state / "runtime.db")
    supervisor = ProcessSupervisor()
    sid = store.create_session(work)["id"]
    rid = store.create_run(sid)[0]["id"]
    sandbox = SandboxPolicy("workspace-write", False, state, (work,))
    ctx = ToolContext(sid, rid, work, outputs, asyncio.Event(), services={"sandbox": sandbox})
    tool = ProcessTool(supervisor, shell=backend != "python")
    if backend == "python":
        arguments = {"executable": sys.executable, "argv": ["-I", "-B", "-c",
                     "import sys;sys.stdout.write('output-ok');sys.stderr.write('error-ok')"]}
    else:
        arguments = {"backend": backend,
                     "script": "[Console]::Out.Write('output-ok'); [Console]::Error.Write('error-ok')"}
    dispatcher = Dispatcher(Registry([tool]), store, PermissionPolicy(allowed_tools={tool.spec.name}))
    try:
        result, = await dispatcher.execute([ToolCall("command", tool.spec.name, arguments)], ctx)
        assert not result.is_error and result.outcome == "known", result.content
        assert result.data["pid"] and result.data["exit_code"] == 0
        records = result.artifacts
        assert [item["stream"] for item in records] == ["stdout", "stderr"]
        assert len({record["artifact_id"] for record in records}) == 2
        for item, expected in zip(records, [b"output-ok", b"error-ok"], strict=True):
            record_id, original = item["artifact_id"], item["path"]
            actual = resolve_artifact(state, artifact_id=record_id, path=original)
            assert actual.parent == outputs and units(actual) < 260
            assert record_id not in actual.name and len(record_id) == 32
            assert item["session_id"] == sid and item["run_id"] == rid
            assert item["mime_type"] == "text/plain" and not item["truncated"]
            assert expected in actual.read_bytes()
            assert item["total_bytes"] == item["size"] == actual.stat().st_size
    finally:
        await supervisor.close()
        store.close()
    restored = state.parent / "r"
    bundle = backup_bundle(state, state.parent / "artifacts.zip")
    assert restore_bundle(bundle, restored)["artifacts"] == 2
    for item in records:
        actual = resolve_artifact(restored, artifact_id=item["artifact_id"], path=item["path"])
        assert actual.is_relative_to(restored / "artifacts")
        assert actual.read_bytes() == Path(item["path"]).read_bytes()


@pytest.mark.parametrize("restricted", [False, True])
async def test_reject_before_any_launch_if_even_compact_name_exceeds_limit(paths, restricted, monkeypatch):
    work, state = paths
    dest = directory(state / "artifacts", 233)
    supervisor = ProcessSupervisor()
    sandbox = SandboxPolicy("workspace-write" if restricted else "danger-full-access",
                            not restricted, state, (work,))
    monkeypatch.setattr(native, "spawn", lambda *a, **kw: pytest.fail("Must reject before MXC launch"))
    guards = []
    try:
        result = await supervisor.run([sys.executable, "-c", "open('ran', 'w')"], cwd=work, sandbox=sandbox,
                                      artifact_dir=dest, sandbox_guard=lambda: guards.append("launch"))
    finally:
        await supervisor.close()
    assert result.not_executed and not result.unknown and not result.artifacts
    assert result.pid is None and result.exit_code is None and not guards
    assert "output path is too long" in result.error and str(state) not in result.error
    assert not (work / "ran").exists() and not dest.exists()


async def test_memory_only_output_does_not_require_a_usable_disk_path(paths):
    work, state = paths
    supervisor = ProcessSupervisor()
    try:
        result = await supervisor.run([sys.executable, "-I", "-B", "-c", "print('in memory')"], cwd=work,
                                      artifact_dir=directory(state, 270), persist_output=False)
    finally:
        await supervisor.close()
    assert result.exit_code == 0 and not result.error and result.stdout.strip() == "in memory"
    assert not result.artifacts


async def test_shortened_output_path_never_overwrites_an_existing_file(paths, monkeypatch):
    work, state = paths
    dest = directory(state / "artifacts", 218)
    dest.mkdir(parents=True)
    first, second = uuid.uuid4(), uuid.uuid4()
    ids = iter((first, first, second))
    monkeypatch.setattr(uuid, "uuid4", lambda: next(ids))
    occupied, _ = _output_artifact(dest, "stdout")
    occupied.write_bytes(b"keep")
    supervisor = ProcessSupervisor()
    try:
        result = await supervisor.run([sys.executable, "-I", "-c", "print('new')"], cwd=work, artifact_dir=dest)
    finally:
        await supervisor.close()
    assert occupied.read_bytes() == b"keep" and result.error
    assert all(record["path"] != str(occupied) for record in result.artifacts)
