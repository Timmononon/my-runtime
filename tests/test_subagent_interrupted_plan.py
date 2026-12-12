"""A human reconciliation may restore visibility, never dispatch authority."""
import httpx
import pytest
from test_subagent_api import TOKEN
from test_subagent_runtime import delegate, runtime, start

from aster.api import create_app
from aster.domain import ModelTurn, ToolResult
from aster.engine import FakeModel
from aster.state import StateError


async def _interrupted_delegation(tmp_path, monkeypatch):
    original, restored = tmp_path / "original", tmp_path / "restored"
    original.mkdir()
    (restored / "runtime").mkdir(parents=True)
    target = restored / "runtime" / "runtime.db"
    parent = FakeModel([delegate("Inspect"), ModelTurn("Done")])
    child = FakeModel([ModelTurn("Checked")])
    async with runtime(original, lambda s: child if s.get("_local_task") else parent) as c:
        commit = c.store.commit_tool

        def snapshot(execution_id, result):
            if result.data.get("ticket_id"):
                # The internal ticket exists. The tool itself has no receipt yet.
                c.store.backup(target)
            return commit(execution_id, result)

        monkeypatch.setattr(c.store, "commit_tool", snapshot)
        run = await start(c, tmp_path / "workspace")
        assert (await c.wait(run["id"], timeout=8)).status == "completed"
        assert target.is_file()
    return restored, run["id"], run["session_id"]


@pytest.mark.parametrize("is_error", [True, False])
async def test_interrupted_plan_remains_visible_and_inert_after_human_verification(tmp_path, monkeypatch, is_error):
    restored, rid, sid = await _interrupted_delegation(tmp_path, monkeypatch)
    models = []
    async with runtime(restored, lambda settings: models.append(settings)) as c:
        c.prepare_foreground_supervision()
        entry, = c.store.tool_executions(rid)
        assert entry["state"] == "outcome_unknown" and c.store.has_unresolved(sid)
        before = c.tasks.subagent_detail(rid)
        assert before["state"] == "cancelled" and before["workers"][0]["run_id"] is None
        transcript = c.store.history(sid)
        app = create_app(c, token=TOKEN, manage_lifecycle=False)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost",
                                    headers={"Authorization": "Bearer " + TOKEN}) as client:
            endpoint = f"/executions/{entry['id']}/reconcile"
            decision = {"content": "No child ran", "is_error": is_error, "evidence": "Inspected the task ledger"}
            assert (await client.post(endpoint, json=decision)).status_code == 200
            assert (await client.post(endpoint, json=decision)).status_code == 409
            assert not c.store.has_unresolved(sid)
            run = (await client.get(f"/runs/{rid}")).json()
            detail = (await client.get(f"/runs/{rid}/subagents")).json()
            assert run["subagent_ticket"]["id"] == detail["id"] == before["id"]
            assert run["subagent_ticket"]["state"] == detail["state"] == "cancelled"
            worker, = detail["workers"]
            assert worker["state"] == "cancelled" and worker["run_id"] is None
            assert not any(worker[k] for k in ("can_followup", "can_steer", "can_cancel"))
            assert (await client.get(f"/sessions/{sid}")).json()["subagent_turns"] == []
        receipt = c.store.tool_execution(entry["id"])
        assert receipt["state"] == "committed" and receipt["result"]["data"] == {}
        with pytest.raises(StateError):
            c.tasks._subagent_receipt(c.tasks._subagent_row(rid))
        with pytest.raises(StateError):
            await c.recover(rid)
        with pytest.raises(StateError):
            await c.tasks.retry_ticket(before["id"])
        with pytest.raises(StateError):
            await c.tasks.add_input(before["id"], "Continue")
        with pytest.raises(StateError):
            await c.submit(sid, "Follow", subagents="review",
                           subagent_options={"followup": {"run_id": rid, "worker_id": worker["id"]}})
        await c.tasks.tick(ticket_id=before["id"])
        assert c.store.history(sid) == transcript and c.store.tool_execution(entry["id"]) == receipt
        assert not c.store.pending_requests() and len(c.store.list_runs()) == 1 and not models


async def test_missing_ticket_id_without_human_verification_still_rejects_the_receipt(tmp_path, monkeypatch):
    restored, rid, _ = await _interrupted_delegation(tmp_path, monkeypatch)
    models = []
    async with runtime(restored, lambda settings: models.append(settings)) as c:
        entry, = c.store.tool_executions(rid)
        assert entry["state"] == "dispatching"
        c.store.commit_tool(entry["id"], ToolResult("No ticket ID"))
        c.prepare_foreground_supervision()
        with pytest.raises(StateError):
            c.tasks.subagent_detail(rid)
        with pytest.raises(StateError):
            await c.recover(rid)
        assert len(c.store.list_runs()) == 1 and not models
