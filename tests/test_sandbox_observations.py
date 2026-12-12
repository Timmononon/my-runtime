"""Revocation must cover fresh bytes requested by history continuity, including asynchronous reads."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from aster.domain import Message, ModelTurn, ToolCall, ToolContext
from aster.engine import FakeModel
from aster.engine.observations import ObservationManager
from aster.service import RunCoordinator
from aster.tools.files import build_file_tools


@pytest.mark.parametrize("change", ["unchanged", "mode", "denied", "skill", "worker", "during_read"])
async def test_observation_cache_and_refresh_respect_live_authority(tmp_path, monkeypatch, change):
    data, workspace = tmp_path / "state", tmp_path / "workspace"
    data.mkdir()
    config = data / "config.yaml"
    config.write_text("sandbox: {mode: danger-full-access}")
    model = FakeModel([ModelTurn("record")])
    c = RunCoordinator(data, tools=build_file_tools(), model_factory=lambda _: model)
    try:
        sid = c.create_session(workspace)["id"]
        run = await c.submit(sid, "test")
        assert (await c.wait(run["id"], timeout=5)).status == "completed"
        before = c.store.history(sid)
        _, services, _ = await c._build_engine(run, c.store.run_request(run["id"]))
        ctx = ToolContext(sid, run["id"], workspace, data / "artifacts", asyncio.Event(), services=services)
        observer = ObservationManager(c.store, ctx)
        file = workspace / "credentials.yaml"
        file.write_text("synthetic-original")
        call = ToolCall("read", "file_read", {"path": str(file)})
        result = await services["registry"].get("file_read").execute(call.arguments, ctx)
        assert not result.is_error
        record = observer.record(call, result)
        observer.observe_visible([Message("tool", result.content, tool_call_id=call.id,
                                          metadata={"file_observation": record})])
        if change == "mode":
            config.write_text("sandbox: {mode: read-only}")
        elif change == "denied":
            config.write_text("sandbox: {mode: danger-full-access}\npermissions: {denied_tools: [file_read]}")
        elif change == "skill":
            services["skill_scope"] = SimpleNamespace(check_tool=lambda _: False)
        elif change == "worker":
            services["task_guard"] = lambda: None
        elif change == "during_read":
            original = Path.read_bytes

            def revoke(path):
                content = original(path)
                if path == file:
                    config.write_text("sandbox: {mode: read-only}")
                return content

            monkeypatch.setattr(Path, "read_bytes", revoke)
        cached = await observer.cached(call)
        if change == "during_read":
            config.write_text("sandbox: {mode: danger-full-access}")
        file.write_text("synthetic-new-sentinel")
        restored = await observer.restore([])
        if change == "unchanged":
            assert cached and cached.data["deduplicated"]
            assert len(restored) == 1 and "synthetic-new-sentinel" in restored[0].content
        else:
            assert cached is None and not restored
        assert c.store.history(sid) == before
    finally:
        await c.close()
