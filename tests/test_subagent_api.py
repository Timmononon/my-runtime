"""Loopback contract, human waits and content-free same-turn cost reporting."""
import asyncio
import json
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from aster.api import create_app
from aster.domain import ModelTurn, ToolCall, Usage
from aster.engine import FakeModel, telemetry
from aster.service import RunCoordinator
from aster.tools.files import build_file_tools

TOKEN = "subagent-local-offline-token-at-least-32-characters"
RAW_CHILD = "private child findings stay out of parent progress"
RAW_TITLE = "private assignment title"
UNKNOWN_COST = {"status": "unknown", "currency": None, "amount": None}


class NoCredentials:
    def get(self, *args, **kwargs):
        return None

    def resolve(self, reference):
        raise ValueError("Offline test")


def delegate(*roles):
    return ModelTurn(tool_calls=[ToolCall("batch", "task_delegate", {
        "title": "Compare evidence", "goal": "Summarize", "workers": [
            {"title": RAW_TITLE, "goal": f"Assess item {index}", "role": role}
            for index, role in enumerate(roles)],
    })], usage=Usage(input_tokens=15, output_tokens=5))


@asynccontextmanager
async def api(tmp_path, *, parent, child=None, auto_delegate=True):
    models = []

    def factory(settings):
        model = FakeModel(child if settings.get("_local_task") else parent)
        model.model = "fixture"
        models.append(model)
        return model

    c = RunCoordinator(tmp_path / "state", tools=build_file_tools(), credentials=NoCredentials(),
                       browser_enabled=False, model_factory=factory)
    try:
        if auto_delegate:
            (c.data_dir / "config.yaml").write_text("permissions:\n  auto_approve_tools: [task_delegate]\n")
        (c.data_dir / "prices.yaml").write_text(json.dumps({
            "version": "offline", "currency": "USD",
            "models": {"fixture": {"per_million": {"input_uncached": 1, "input_cached": 1, "output": 2}}},
        }), encoding="utf-8")
        app = create_app(c, token=TOKEN, manage_lifecycle=False)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost",
                                    headers={"Authorization": "Bearer " + TOKEN}) as client:
            session = await client.post("/sessions", json={"cwd": str(tmp_path / "workspace")})
            assert session.status_code == 201
            yield client, c, models, session.json()["id"]
    finally:
        await c.close()


async def test_api_subagent_opt_in_is_per_turn_and_requires_attended_scope(tmp_path):
    async with api(tmp_path, parent=[ModelTurn("Ordinary answer")]) as (client, c, models, sid):
        assert "subagents_v1" in (await client.get("/capabilities")).json()["capabilities"]
        submit = f"/sessions/{sid}/runs"
        for fields in ({"subagents": "automatic"}, {"subagents": True}, {"subagents": "review", "unattended": True},
                       {"subagents": "work", "execution_snapshot": {"permissions": "denied"}},
                       {"subagent_mode": "work"}, {"subagents": None}):
            response = await client.post(submit, json={"text": "check", **fields})
            assert response.status_code == 422, response.text
        side = (await client.post(f"/sessions/{sid}/side-chat", json={})).json()
        response = await client.post(f"/sessions/{side['id']}/runs", json={"text": "check", "subagents": "review"})
        assert response.status_code == 422 and not c.store.list_runs() and not models
        for opts in ({}, {"subagents": "off"}):
            run = (await client.post(submit, json={"text": "check", **opts})).json()
            rid = run["id"]
            assert (await c.wait(rid, timeout=5)).status == "completed"
            view = (await client.get(f"/runs/{rid}")).json()
            assert "subagents" not in view and "subagent_ticket" not in view
            assert "subagent_summary" not in (await client.get(f"/runs/{rid}/performance")).json()
        assert len(models) == 2 and c.tasks.list_tickets() == []


async def test_approval_question_and_write_belong_to_the_exact_turn_and_worker(tmp_path):
    child = [ModelTurn(tool_calls=[ToolCall("ask", "ask_user_question", {"question": "Use example?"})]),
             ModelTurn(tool_calls=[ToolCall("write", "file_write", {"path": "verified.txt", "content": "ok"})]),
             ModelTurn(RAW_CHILD)]
    async with api(tmp_path, parent=[delegate("worker"), ModelTurn("Summary")], child=child,
                   auto_delegate=False) as (client, c, models, sid):
        body = {"text": "Inspect", "subagents": "work", "request_id": "one-transaction"}
        submit = f"/sessions/{sid}/runs"
        denied = await client.post(submit, json=body, headers={"Authorization": ""})
        assert denied.status_code == 401 and not models
        rid = (await client.post(submit, json=body)).json()["id"]
        url = f"/runs/{rid}"

        async def pending(kind, *, parent=False):
            async with asyncio.timeout(8):
                while True:
                    current = (await client.get(url)).json()
                    assert current["subagents"] == "work"
                    if parent:
                        assert current["subagent_ticket"] is None
                        requests = current["pending_requests"]
                    else:
                        workers = (current["subagent_ticket"] or {}).get("workers", [])
                        requests = workers[0]["pending_requests"] if workers else []
                    if requests and requests[0]["kind"] == kind:
                        return requests[0], current
                    await asyncio.sleep(0.02)

        approval, _ = await pending("approval", parent=True)
        assert approval["payload"]["tool_name"] == "task_delegate" and c.tasks.list_tickets() == []
        assert approval["payload"]["risk"] == "execute"
        response = await client.post(f"/approvals/{approval['id']}/decision", json={"approved": True})
        assert response.json() == {"accepted": True}
        question, view = await pending("question")
        assert question["payload"]["question"] == "Use example?" and view["pending_requests"] == []
        ticket = view["subagent_ticket"]
        assert ticket["parent_run_id"] == rid and ticket["source_session_id"] == sid
        worker, = ticket["workers"]
        assert not {"goal", "cwd", "answer", "error", "snapshot"} & worker.keys()
        assert set(question) == {"id", "kind", "state", "payload"}
        assert (await client.post(submit, json=body)).json()["id"] == rid
        assert len(models) == 2 and len(c.tasks.list_tickets()) == 1
        for action, payload in [("inputs", {"text": "more"}), ("retry", {})]:
            response = await client.post(f"/tasks/{ticket['id']}/{action}", json=payload)
            assert response.status_code == 409
        response = await client.post(f"/sessions/{worker['session_id']}/runs", json=body)
        assert response.status_code == 422
        assert (await client.delete(f"/sessions/{worker['session_id']}?permanent=true")).status_code == 409
        response = await client.post(f"/questions/{question['id']}/answer", json={"answer": "yes"})
        assert response.json() == {"accepted": True}
        write, _ = await pending("approval")
        assert write["payload"]["tool_name"] == "file_write"
        assert write["payload"]["risk"] == "write"
        assert c.store.get_pending(write["id"])["run_id"] == worker["run_id"]
        path = Path(c.store.get_session(worker["session_id"])["cwd"]) / "verified.txt"
        assert not path.exists()
        response = await client.post(f"/approvals/{write['id']}/decision", json={"approved": True})
        assert response.json() == {"accepted": True}
        assert (await c.wait(rid, timeout=8)).status == "completed"
        assert path.read_text() == "ok" and len(c.store.list_runs()) == 2
        call_counts = [len(m.calls) for m in models]
        for _ in range(2):
            detail = await client.get(url)
            assert RAW_CHILD not in detail.text
            assert detail.json()["subagent_ticket"]["workers"][0]["pending_requests"] == []
            performance = await client.get(url + "/performance")
            assert RAW_CHILD not in performance.text and RAW_TITLE not in performance.text
            assert performance.json()["subagent_summary"]["cost_estimate"] == UNKNOWN_COST
        assert call_counts == [len(m.calls) for m in models] == [2, 3]


async def test_review_reader_approval_preserves_explicit_read_classification(tmp_path):
    source = tmp_path / "workspace" / "numbers.txt"
    child = [ModelTurn(tool_calls=[ToolCall("read", "file_read", {"path": str(source)})]), ModelTurn("Found twelve")]
    async with api(tmp_path, parent=[delegate("reader"), ModelTurn("Summary")], child=child) as (client, c, _, sid):
        source.write_text("12")
        (c.data_dir / "config.yaml").write_text(
            "permissions:\n  auto_approve_tools: [task_delegate]\n  ask_tools: [file_read]\n")
        rid = (await client.post(f"/sessions/{sid}/runs", json={"text": "Verify", "subagents": "review"})).json()["id"]
        async with asyncio.timeout(8):
            while not c.store.pending_requests():
                await asyncio.sleep(0.02)
        parent = (await client.get(f"/runs/{rid}")).json()
        worker, = parent["subagent_ticket"]["workers"]
        approval, = worker["pending_requests"]
        assert worker["role"] == "reader" and approval["kind"] == "approval"
        assert approval["payload"]["tool_name"] == "file_read" and approval["payload"]["risk"] == "read"
        assert c.store.tool_executions(worker["run_id"]) == []
        response = await client.post(f"/approvals/{approval['id']}/decision", json={"approved": True})
        assert response.json() == {"accepted": True}
        assert (await c.wait(rid, timeout=8)).status == "completed"
        receipt, = c.store.tool_executions(worker["run_id"])
        assert receipt["risk"] == "read" and not receipt["result"]["is_error"]


async def test_subagent_summary_preserves_parent_cost_and_counts_tickets_once(tmp_path):
    parent = [delegate("reader", "reader"), ModelTurn("Answer", usage=Usage(input_tokens=25, output_tokens=10))]
    child = [ModelTurn(RAW_CHILD, usage=Usage(input_tokens=100, output_tokens=20, raw={"private": RAW_CHILD}))]
    async with api(tmp_path, parent=parent, child=child) as (client, c, models, sid):
        body = {"text": "verify", "subagents": "review", "request_id": "repeat"}
        submit = f"/sessions/{sid}/runs"
        rid = (await client.post(submit, json=body)).json()["id"]
        assert (await c.wait(rid, timeout=8)).status == "completed"
        assert (await client.post(submit, json=body)).json()["id"] == rid
        assert len(c.store.list_runs()) == 3 and len(models) == 3
        details = (await client.get(f"/runs/{rid}")).json()
        assert details["subagents"] == "review" and RAW_CHILD not in json.dumps(details)
        url = f"/runs/{rid}/performance"
        assert (await client.get(url, headers={"Authorization": ""})).status_code == 401
        report = (await client.get(url)).json()
        assert RAW_CHILD not in json.dumps(report) and RAW_TITLE not in json.dumps(report)
        purposes = [e["purpose"] for e in report["timeline"] if e["type"] == "model.request"]
        assert purposes == ["subagent_delegation", "subagent_synthesis"]
        assert report["budget"]["model_requests"] == 2 and len(report["usage"]) == 2
        assert Decimal(report["cost_estimate"]["amount"]) == Decimal("0.000070")
        assert report["subagent_summary"] == {
            "workers": 2, "model_requests": 4, "input_tokens": 240, "output_tokens": 55,
            "cost_estimate": {"status": "estimated", "amount": "0.000350", "currency": "USD"}}
        worker = details["subagent_ticket"]["workers"][0]
        assert "subagent_summary" not in (await client.get(f"/runs/{worker['run_id']}/performance")).json()
        assert (await client.delete(f"/sessions/{worker['session_id']}?permanent=true")).status_code == 200
        summary = (await client.get(url)).json()["subagent_summary"]
        assert summary == {"workers": 2, "model_requests": None, "input_tokens": None, "output_tokens": None,
                           "cost_estimate": UNKNOWN_COST}


@pytest.mark.parametrize("missing", ["input", "receipt", "budget", "price", "currency", "version"])
async def test_incomplete_child_cost_never_appears_as_a_known_total(tmp_path, monkeypatch, missing):
    parent = [delegate("reader"), ModelTurn("Answer", usage=Usage(input_tokens=25, output_tokens=10))]
    child = [ModelTurn(RAW_CHILD, usage=Usage(input_tokens=None if missing == "input" else 100, output_tokens=20))]
    async with api(tmp_path, parent=parent, child=child) as (client, c, _, sid):
        rid = (await client.post(f"/sessions/{sid}/runs", json={"text": "check", "subagents": "review"})).json()["id"]
        assert (await c.wait(rid, timeout=8)).status == "completed"
        child_id = c.tasks.subagent_ticket(rid)["workers"][0]["run_id"]
        if missing in {"receipt", "budget"}:
            with c.store.transaction() as db:
                db.execute("DELETE FROM usage WHERE run_id=?" if missing == "receipt"
                           else "DELETE FROM run_budgets WHERE run_id=?", (child_id,))
        elif missing == "price":
            (c.data_dir / "prices.yaml").write_text("version: [bad")
        elif missing in {"currency", "version"}:
            original = telemetry.cost_estimate

            def mismatched(store, run, data_dir):
                pricing = original(store, run, data_dir)
                if run["id"] == child_id:
                    pricing.update({"currency": "EUR"} if missing == "currency" else {"pricing_version": "changed"})
                return pricing

            monkeypatch.setattr(telemetry, "cost_estimate", mismatched)
        summary = (await client.get(f"/runs/{rid}/performance")).json()["subagent_summary"]
        assert summary["cost_estimate"] == UNKNOWN_COST
        if missing in {"receipt", "budget"}:
            assert summary["model_requests"] is summary["input_tokens"] is summary["output_tokens"] is None
        else:
            assert summary["model_requests"] == 3 and summary["output_tokens"] == 35
            assert summary["input_tokens"] == (None if missing == "input" else 140)
