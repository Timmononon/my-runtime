"""The chat panel reads bounded, worker-only observations from the original ledgers."""
import asyncio
import json

import pytest
from test_subagent_api import UNKNOWN_COST, api, delegate

from aster.domain import ModelTurn, ToolCall, Usage
from aster.engine import telemetry

PRIVATE = "fixture-private-material"


def metered(*, text="", call=None):
    return ModelTurn(text, tool_calls=[call] if call else [],
                     usage=Usage(input_tokens=20, output_tokens=5, raw={"private": PRIVATE}))


async def submit(client, sid, *, verify=False):
    response = await client.post(f"/sessions/{sid}/runs", json={
        "text": "Review", "subagents": "auto", "subagent_options": {"verify": verify},
    })
    assert response.status_code == 202, response.text
    return response.json()["id"]


async def test_panel_counts_every_batch_verifier_and_tool_once_without_the_parent(tmp_path):
    second = delegate("reader")
    second.tool_calls[0].id = "follow-on"
    parent = [delegate("reader"), second, metered(text="Parent summary")]
    path = tmp_path / "workspace" / (PRIVATE + ".txt")
    child = [metered(call=ToolCall("read-" + PRIVATE, "file_read", {"path": str(path)})), metered(text=PRIVATE)]
    async with api(tmp_path, parent=parent, child=child) as (client, c, models, sid):
        path.write_text(PRIVATE, encoding="utf-8")
        rid = await submit(client, sid, verify=True)
        assert (await c.wait(rid, timeout=15)).status == "completed"
        uri = f"/runs/{rid}/subagents"
        assert (await client.get(uri, headers={"Authorization": ""})).status_code == 401
        before = [len(m.calls) for m in models]
        view = (await client.get(uri)).json()
        assert [w["batch"] for w in view["workers"]] == [1, 1, 2, 2]
        assert [w["is_verifier"] for w in view["workers"]] == [False, True, False, True]
        assert view["worker_usage"] == {
            "model_requests": 8, "tool_calls": 4, "input_tokens": 160, "output_tokens": 40,
            "cost_estimate": {"status": "estimated", "amount": "0.00024", "currency": "USD"},
        }
        for row in view["workers"]:
            activity = row["activity"]
            assert not row["activity_truncated"]
            assert [event["type"] for event in activity] == [
                "run.started", "model.request", "model.finished", "tool.started", "tool.finished",
                "model.request", "model.finished", "run.finished",
            ]
            assert PRIVATE not in json.dumps(activity)
            assert [a["event_id"] for a in activity] == sorted(a["event_id"] for a in activity)
            assert all(a["at"] > 0 for a in activity)
            assert activity[3]["name"] == activity[4]["name"] == "file_read"
            assert activity[4]["duration_ms"] >= 0 and activity[4]["is_error"] is False
            assert activity[4]["outcome"] == "known" and activity[-1]["status"] == "completed"
            assert "pricing_version" not in row["cost_estimate"]
        assert (await client.get(uri)).json() == view
        light = (await client.get(f"/runs/{rid}")).json()["subagent_ticket"]
        assert "worker_usage" not in light and all("activity" not in w for w in light["workers"])
        assert before == [len(m.calls) for m in models]
        await c.change_session_lifecycle(view["workers"][0]["session_id"], "delete")
        after = (await client.get(uri)).json()
        deleted = after["workers"][0]
        assert deleted["removed"] and not deleted["activity"] and not deleted["activity_truncated"]
        assert after["worker_usage"]["cost_estimate"] == UNKNOWN_COST
        assert all(after["worker_usage"][key] is None for key in (
            "input_tokens", "output_tokens", "model_requests", "tool_calls"))
        assert after["workers"][1]["activity"] == view["workers"][1]["activity"]


async def test_live_requests_waits_and_errors_do_not_expose_dialogue(tmp_path):
    entered, release = asyncio.Event(), asyncio.Event()

    async def answering(messages, tools):
        entered.set()
        await release.wait()
        return metered(call=ToolCall("private-ask", "ask_user_question", {"question": PRIVATE}))

    child = [answering, metered(call=ToolCall("private-save", "file_write", {"path": "safe.txt", "content": PRIVATE})),
             metered(text="Complete")]
    async with api(tmp_path, parent=[delegate("worker"), metered(text="Summary")], child=child) as (client, c, models, sid):
        rid = await submit(client, sid)
        uri = f"/runs/{rid}/subagents"
        await asyncio.wait_for(entered.wait(), 8)
        running = (await client.get(uri)).json()
        assert running["workers"][0]["activity"][-1]["type"] == "model.request"
        assert running["worker_usage"]["model_requests"] == 1
        assert running["worker_usage"]["input_tokens"] is None and running["worker_usage"]["cost_estimate"] == UNKNOWN_COST
        assert len(models[-1].calls) == 1
        release.set()
        for kind in ("question", "approval"):
            async with asyncio.timeout(8):
                while not (requests := c.store.pending_requests()):
                    await asyncio.sleep(0.02)
            request, = requests
            assert request["kind"] == kind
            pending = (await client.get(uri)).json()
            event = pending["workers"][0]["activity"][-1]
            assert event["type"] == f"{kind}.waiting"
            assert set(event) == {"type", "event_id", "at"}
            assert PRIVATE not in json.dumps(pending["workers"][0]["activity"])
            if kind == "question":
                assert c.questions.resolve(request["id"], "User answer")
            else:
                assert c.approvals.resolve(request["id"], True)
        assert (await c.wait(rid, timeout=8)).status == "completed"
        final = (await client.get(uri)).json()
        activity = final["workers"][0]["activity"]
        assert PRIVATE not in json.dumps(activity) and "User answer" not in json.dumps(activity)
        assert [a["name"] for a in activity if a["type"] == "tool.finished"] == ["ask_user_question", "file_write"]
        assert final["worker_usage"]["input_tokens"] == 60 and final["worker_usage"]["tool_calls"] == 2


async def test_waiting_verifier_has_no_invented_activity_or_charge(tmp_path):
    entered, release = asyncio.Event(), asyncio.Event()

    async def worker(messages, tools):
        entered.set()
        await release.wait()
        return metered(text="Checked")

    async with api(tmp_path, parent=[delegate("reader"), metered(text="Summary")], child=[worker]) as (client, c, _, sid):
        rid = await submit(client, sid, verify=True)
        await asyncio.wait_for(entered.wait(), 8)
        uri = f"/runs/{rid}/subagents"
        view = (await client.get(uri)).json()
        active, queued = view["workers"]
        assert active["activity"] and queued["state"] == "queued" and queued["is_verifier"]
        assert not queued["activity"] and not queued["activity_truncated"] and queued["run_id"] is None
        assert queued["model_requests"] is None and view["worker_usage"]["model_requests"] is None
        assert view["worker_usage"]["cost_estimate"] == UNKNOWN_COST
        release.set()
        assert (await c.wait(rid, timeout=8)).status == "completed"
        done = (await client.get(uri)).json()
        assert done["worker_usage"]["model_requests"] == 2


async def test_failed_read_and_interrupted_model_keep_real_outcomes_without_arguments(tmp_path):
    entered, release = asyncio.Event(), asyncio.Event()

    async def wait(messages, tools):
        entered.set()
        await release.wait()
        return metered(text="Unexpected")

    child = [metered(call=ToolCall("private-call", "file_read", {"path": PRIVATE})), wait]
    async with api(tmp_path, parent=[delegate("reader")], child=child) as (client, c, _, sid):
        rid = await submit(client, sid)
        await asyncio.wait_for(entered.wait(), 8)
        uri = f"/runs/{rid}/subagents"
        item, = (await client.get(uri)).json()["workers"]
        event, = [e for e in item["activity"] if e["type"] == "tool.finished"]
        assert event["is_error"] and event["name"] == "file_read"
        assert PRIVATE not in json.dumps(item["activity"]) and "private-call" not in json.dumps(item["activity"])
        assert c.cancel(rid)
        assert (await c.wait(rid, timeout=8)).status == "cancelled"
        final, = (await client.get(uri)).json()["workers"]
        assert final["activity"][-2]["type"] == "model.finished"
        assert final["activity"][-2]["outcome"] == "cancelled"
        assert final["activity"][-1]["status"] == "cancelled"


@pytest.mark.parametrize("field", ["currency", "pricing_version", "missing_version", "missing_receipt", "missing_budget"])
async def test_missing_and_mixed_usage_remains_unknown(tmp_path, field, monkeypatch):
    async with api(tmp_path, parent=[delegate("reader", "reader"), ModelTurn("Combined")],
                   child=[metered(text="Checked")]) as (client, c, _, sid):
        rid = await submit(client, sid)
        assert (await c.wait(rid, timeout=10)).status == "completed"
        child = c.tasks.subagent_ticket(rid)["workers"][1]["run_id"]
        if field in {"missing_receipt", "missing_budget"}:
            with c.store.transaction() as db:
                db.execute("DELETE FROM usage WHERE run_id=?" if field == "missing_receipt"
                           else "DELETE FROM run_budgets WHERE run_id=?", (child,))
        else:
            price = telemetry.cost_estimate

            def changed(store, run, data_dir):
                result = price(store, run, data_dir)
                if run["id"] == child:
                    if field == "missing_version":
                        result.pop("pricing_version")
                    else:
                        result.update({"currency": "CNY"} if field == "currency" else {"pricing_version": "changed"})
                return result

            monkeypatch.setattr(telemetry, "cost_estimate", changed)
        data = (await client.get(f"/runs/{rid}/subagents")).json()["worker_usage"]
        assert data["cost_estimate"] == UNKNOWN_COST
        if field in {"missing_receipt", "missing_budget"}:
            assert data["input_tokens"] is data["output_tokens"] is data["model_requests"] is None
        else:
            assert data["input_tokens"] == 40 and data["output_tokens"] == 10 and data["model_requests"] == 2


async def test_tail_is_bounded_and_rejects_unbound_tool_events_and_cross_session_rows(tmp_path, monkeypatch):
    async with api(tmp_path, parent=[delegate("reader", "reader"), ModelTurn("Summary")],
                   child=[metered(text="Checked")]) as (client, c, models, sid):
        rid = await submit(client, sid)
        assert (await c.wait(rid, timeout=10)).status == "completed"
        first, second = c.tasks.subagent_ticket(rid)["workers"]
        ids = first["session_id"], first["run_id"]
        with c.store.transaction() as db:
            tail = [c.store._event(db, *ids, "model.retry", {"attempt": n, "category": PRIVATE})["event_id"]
                    for n in range(25)]
            for kind in ("tool.started", "tool.finished", "question.waiting", "model.request"):
                c.store._event(db, *ids, kind, {"tool_call_id": "bogus", "name": "forged", "request_id": PRIVATE})
            c.store._event(db, second["session_id"], first["run_id"], "model.retry", {})
            c.store._event(db, *ids, "model.text.delta", {"text": PRIVATE})
        monkeypatch.setattr(c.store, "events", lambda **kw: pytest.fail("Panel must not scan the whole event stream"))
        one, two = (await client.get(f"/runs/{rid}/subagents")).json()["workers"]
        assert one["activity_truncated"] and [e["event_id"] for e in one["activity"]] == tail[-24:]
        assert all(set(e) == {"event_id", "at", "type"} for e in one["activity"])
        assert not two["activity_truncated"] and not any(e["type"] == "model.retry" for e in two["activity"])
        assert [len(m.calls) for m in models] == [2, 1, 1]
