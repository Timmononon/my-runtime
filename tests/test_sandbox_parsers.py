import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from docx import Document
from PIL import Image

from aster.domain import ToolContext
from aster.platform.processes import ProcessSupervisor
from aster.sandbox import SandboxPolicy, native
from aster.sandbox.launch import prepare_launch
from aster.sandbox.parser import ParserPolicy
from aster.tools.documents import DocumentTool
from aster.tools.images import ImageTool


@pytest.fixture
def context(tmp_path):
    data = tmp_path / "state"
    workspace = tmp_path / "工作目录"
    workspace.mkdir()
    output = data / "artifacts" / "session" / "run"
    output.mkdir(parents=True)
    policy = SandboxPolicy("workspace-write", True, data, (workspace,))
    return ToolContext("session", "run", workspace, output, asyncio.Event(),
                       services={"sandbox": policy, "sandbox_guard": lambda: None})


class Capture:
    def __init__(self, spoof=None):
        self.spoof = spoof
        self.dispatch = None

    async def run(self, argv, **options):
        self.dispatch = (argv, options)
        result = SimpleNamespace(cancelled=False, timed_out=False, exit_code=1, error="blocked",
                                 stderr="", artifacts=[])
        if self.spoof:
            returned = Path(options["artifact_dir"]) / "stdout.json"
            payload = self.spoof(options["sandbox"])
            returned.write_text(json.dumps(payload), encoding="utf-8")
            result.exit_code, result.error = 0, None
            result.artifacts = [{"stream": "stdout", "path": str(returned)}]
        return result


@pytest.mark.parametrize("tool", [ImageTool, DocumentTool])
async def test_missing_or_forged_parser_policy_blocks_before_reading(context, tool):
    supervisor = Capture()
    context.services.pop("sandbox")
    for _ in range(2):
        result = await tool(supervisor).execute({"path": "missing"}, context)
        assert result.is_error and result.error_category == "permission" and result.outcome == "not_executed"
        assert supervisor.dispatch is None
        context.services["sandbox"] = {"mode": "danger-full-access"}


async def test_parser_bound_to_a_single_registered_input_and_fresh_output(context):
    data = context.services["sandbox"].data_dir
    exact = data / "artifacts" / "attachment.png"
    exact.write_bytes(b"fixture")

    def resolve(session, raw):
        if session == "session" and raw == "registered":
            return exact
        raise PermissionError

    context.services["artifact_read_resolver"] = resolve
    supervisor = Capture()
    assert (await ImageTool(supervisor).execute({"path": "registered"}, context)).is_error
    argv, kwargs = supervisor.dispatch
    policy = kwargs["sandbox"]
    assert isinstance(policy, ParserPolicy) and policy.restricted and not policy.network_access
    assert not policy.roots and policy.source == exact
    assert argv[:3] == [sys.executable, "-I", "-B"] and "env" not in kwargs
    assert kwargs["sandbox_guard"] is context.services["sandbox_guard"]
    rules = policy.filesystem(argv)
    assert str(exact) in rules["readonlyPaths"] and str(exact.parent) not in rules["readonlyPaths"]
    assert rules["readwritePaths"] == [str(policy.target)] and policy.target.parent == context.artifact_dir
    with pytest.raises(PermissionError):
        policy.filesystem([sys.executable, "-c", "print(0)"])
    if os.name == "nt":
        with prepare_launch(policy, argv, context.cwd, {}, 10) as request:
            assert request["network"]["egress"]["default"] == "deny"
            assert request["process"]["cwd"] != str(context.cwd)
            paths = request["filesystem"]["readonlyPaths"] + request["filesystem"]["readwritePaths"]
            assert all(str(path) not in paths for path in (context.cwd, data, exact.parent, context.artifact_dir))
    before = supervisor.dispatch
    assert (await ImageTool(supervisor).execute({"path": str(exact)}, context)).is_error
    assert supervisor.dispatch is before


@pytest.mark.parametrize("attack", ["outside", "hardlink", "extra-field", "invalid-output"])
async def test_untrusted_frame_cannot_create_a_foreign_artifact(context, attack):
    source = context.cwd / "input.png"
    source.write_bytes(b"fixture")
    outside = context.cwd / ("a" * 32 + ".jpg")
    outside.write_bytes(b"\xff\xd8\xff\xd9")

    def spoof(policy):
        target = policy.target / outside.name
        if attack == "outside":
            target = outside
        elif attack == "hardlink":
            target.hardlink_to(outside)
        else:
            target.write_bytes(outside.read_bytes() if attack == "extra-field" else b"invalid")
        item = {"path": str(target), "width": 1, "height": 1, "frame": 1}
        if attack == "extra-field":
            item["artifact_id"] = "forged"
        return {"images": [item], "source_width": 1, "source_height": 1, "method": "pillow"}

    result = await ImageTool(Capture(spoof)).execute({"path": source.name}, context)
    assert result.is_error and not result.artifacts and "content_parts" not in result.data


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Requires Windows ProcessContainer")
async def test_mxc_parsers_ignore_workspace_imports_and_recheck_guard(context, monkeypatch):
    if not native.native_probe()["available"]:
        pytest.skip("Requires Windows BaseContainer")
    source = context.cwd / "输入.docx"
    document = Document()
    document.add_paragraph("trusted parser result")
    document.save(source)
    image = context.cwd / "图像.png"
    Image.new("RGB", (100, 50), "blue").save(image)
    for name in ("aster.py", "sitecustomize.py", "docx.py", "PIL.py"):
        (context.cwd / name).write_text("raise RuntimeError('workspace import')", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(context.cwd))
    supervisor = ProcessSupervisor()
    try:
        extracted = await DocumentTool(supervisor).execute({"path": source.name}, context)
        assert not extracted.is_error and "trusted parser result" in extracted.content, extracted.content
        picture = await ImageTool(supervisor).execute({"path": image.name}, context)
        assert not picture.is_error and picture.artifacts[0]["width"] == 100, picture.content
        assert Path(picture.artifacts[0]["path"]).is_relative_to(context.artifact_dir)

        def revoked():
            raise PermissionError("test authority revoked")

        context.services["sandbox_guard"] = revoked
        failed = await DocumentTool(supervisor).execute({"path": source.name}, context)
        assert failed.is_error and "authorization changed" in failed.content and not failed.artifacts
    finally:
        await supervisor.close()
