"""Supervision views, role restrictions and non-replayable human actions."""
import asyncio

import httpx
from test_subagent_api import RAW_CHILD, TOKEN, api, delegate
from test_subagent_runtime import runtime, start

from aster.api import create_app
from aster.domain import ModelTurn, ToolCall, ToolResult, ToolSpec
from aster.engine import FakeModel


async def test_receipt_distinguishes_granted_uploads_without_creating_artifact_links(tmp_path, monkeypatch):
    parent, child = [delegate("reader"), ModelTurn("Compared")], []
    async with api(tmp_path, parent=parent, child=child) as (client, c, models, sid):
        files = [c.attachments.register_bytes(sid, "same.txt", value)
                 for value in (b"first", b"second", b"unassigned", b"not shared")]
        ids = [file["attachment_id"] for file in files]
        parent[0].tool_calls[0].arguments["workers"][0].update(attachments=ids[:2], required_reads=ids[:2])
        child.extend([ModelTurn(tool_calls=[ToolCall(f"read-{i}", "file_read", {"path": file["path"]})
                                            for i, file in enumerate(files[:2])]),
                      ModelTurn("same.txt:1")])
        body = {"text": "Compare", "attachments": ids, "subagents": "review",
                "subagent_options": {"share_attachments": ids[:3]}}
        rid = (await client.post(f"/sessions/{sid}/runs", json=body)).json()["id"]
        assert (await c.wait(rid, timeout=8)).status == "completed"
        url = f"/runs/{rid}/subagents"
        item, = (await client.get(url)).json()["workers"]
        assert item["shared_files"] == [f"same.txt（{aid}）" for aid in ids[:2]]
        records = item["evidence"]["records"]
        assert {row["attachment_id"]: row["sha256"] for row in records} == {
            file["attachment_id"]: file["sha256"] for file in files[:2]}
        assert all(row["path"] == "same.txt" and "artifact_id" not in row for row in records)
        assert not item["artifacts"] and any("same.txt" in gap for gap in item["gaps"])

        # A stale or inconsistent receipt must not advertise another assignment's
        # attachment, an unshared upload or a removed worker's previous grants.
        stale = c.tasks.subagent_detail(rid)
        raw, = stale["workers"]
        raw["attachments"].append(ids[3])
        raw["evidence"]["records"].extend({"attachment_id": aid, "path": "same.txt"} for aid in ids[2:])
        monkeypatch.setattr(c.tasks, "subagent_detail", lambda _: stale)
        view, = (await client.get(url)).json()["workers"]
        assert all("attachment_id" not in row for row in view["evidence"]["records"][-2:])
        assert view["shared_files"] == item["shared_files"]
        raw["removed"] = True
        removed, = (await client.get(url)).json()["workers"]
        assert "shared_files" not in removed
        assert all("attachment_id" not in row for row in removed["evidence"]["records"])
        assert len(models) == 2


async def test_auto_choices_revision_and_scope_are_not_model_grants(tmp_path):
    async with api(tmp_path, parent=[ModelTurn("direct")]) as (client, c, models, sid):
        caps = (await client.get("/capabilities")).json()["capabilities"]
        assert {"subagent_details_v1", "subagent_workflows_v2"} <= set(caps)
        url = "/subagents/profiles"
        initial = (await client.get(url)).json()
        assert len(initial["profiles"]) == 7 and all(p["builtin"] for p in initial["profiles"])
        assert (await client.get(url, headers={"Authorization": ""})).status_code == 401
        profile = {"id": "verify_time", "role": "reader", "name": "Verify", "description": "Check hours",
                   "instructions": "Only read the approved hours."}
        change = {"expected_revision": initial["revision"], "profiles": [profile]}
        for update in ({"expected_revision": True}, {"profiles": [{**profile, "builtin": True}]},
                       {"profiles": [{**profile, "id": "researcher"}]}, {"profiles": [{**profile, "provider": "bogus"}]}):
            assert (await client.patch(url, json={**change, **update})).status_code == 422
        saved = (await client.patch(url, json=change)).json()
        assert saved["profiles"][-1]["id"] == "verify_time"
        assert (await client.patch(url, json=change)).status_code == 409
        submit = f"/sessions/{sid}/runs"
        body = {"text": "inspect", "subagents": "auto"}
        for options in ({"profiles": ["missing"]}, {"share_attachments": ["not_current"]},
                        {"attachment_snapshots": {}}, {"edit_plan": 1}, {"followup": None}, {"verify": "yes"}):
            invalid = await client.post(submit, json={**body, "subagent_options": options})
            assert invalid.status_code == 422, invalid.text
        assert not models and not c.store.list_runs()
        opts = {"profiles": ["verify_time"], "verify": True}
        assert (await client.post(submit, json={"text": "plain", "subagent_options": opts})).status_code == 422
        rid = (await client.post(submit, json={**body, "subagent_options": opts})).json()["id"]
        assert (await c.wait(rid, timeout=6)).status == "completed"
        data = (await client.get(f"/runs/{rid}")).json()
        assert data["subagents"] == "auto" and data["subagent_ticket"] is None and data["answer"] == "direct"
        choice, = data["subagent_choices"]["profiles"]
        assert choice["id"] == "verify_time" and "instructions" not in choice and "profile_snapshots" not in data["subagent_options"]
        assert (await client.get(f"/runs/{rid}/subagents")).status_code == 404
        assert (await client.get(f"/sessions/{sid}")).json()["subagent_turns"] == []
        assert len(models) == 1 and not c.tasks.list_tickets()
        clean = await client.patch(url, json={"expected_revision": saved["revision"], "profiles": []})
        assert clean.json()["profiles"] == initial["profiles"]


async def test_approval_revision_cannot_expand_scope_history_returns_only_receipts(tmp_path):
    path = tmp_path / "workspace" / "schedule.txt"
    child = [ModelTurn(tool_calls=[ToolCall("read", "file_read", {"path": str(path)})]),
             ModelTurn("Verified schedule.txt:L4 but not schedule.txt:L80")]
    async with api(tmp_path, parent=[delegate("reader"), ModelTurn("Done")], child=child) as (client, c, models, sid):
        path.write_text("one\ntwo\nthree\nfour\nfive\nsix\nseven\n", encoding="utf-8")
        body = {"text": "inspect", "subagents": "review", "subagent_options": {"profiles": ["researcher"], "edit_plan": True}}
        rid = (await client.post(f"/sessions/{sid}/runs", json=body)).json()["id"]
        async with asyncio.timeout(5):
            while not c.store.pending_requests():
                await asyncio.sleep(0.02)
        pending, = (await client.get(f"/runs/{rid}")).json()["pending_requests"]
        assert pending["payload"]["editable"] and pending["payload"]["subagent_mode"] == "review"
        url = f"/approvals/{pending['id']}/decision"
        worker = {"title": "Corrected", "goal": "Read original", "role": "reader",
                  "profile": "researcher", "required_reads": ["schedule.txt"], "weight": 3}
        plan = {"title": "Approved", "goal": "Compare", "workers": [worker]}
        for extra in ({"weight": True}, {"weight": 101}, {"role": "worker"}, {"profile": "explorer"},
                      {"attachments": ["unselected"]}, {"model": "foreign"}, {"required_writes": ["unexpected"]}):
            invalid = {**plan, "workers": [{**worker, **extra}]}
            response = await client.post(url, json={"approved": True, "subagent_plan": invalid})
            assert response.status_code == 422, response.text
        assert (await client.post(url, json={"approved": False, "subagent_plan": plan})).status_code == 422
        assert not c.tasks.list_tickets() and len(models) == 1
        decision = {"approved": True, "subagent_plan": plan}
        assert (await client.post(url, json=decision)).json() == {"accepted": True}
        assert (await c.wait(rid, timeout=8)).status == "completed"
        assert (await client.post(url, json=decision)).status_code == 409
        detail_url = f"/runs/{rid}/subagents"
        assert (await client.get(detail_url, headers={"Authorization": ""})).status_code == 401
        detail = (await client.get(detail_url)).json()
        assert detail["title"] == "Approved" and detail["wall_seconds"] >= 0
        row, = detail["workers"]
        assert row["title"] == "Corrected" and row["profile"] == "researcher" and row["weight"] == 3
        assert "pending_requests" not in row and row["can_followup"] and not row["can_steer"]
        assert row["model_requests"] == 2 and row["tool_calls"] == 1 and row["input_tokens"] is None
        record, = row["evidence"]["records"]
        assert record["excerpt_start_line"] == 4 and record["excerpt"].startswith("4: four") and record["omitted_lines"] == 4
        gap, = row["evidence"]["gaps"]
        assert gap["line"] == 80 and gap["reason"] == "unverified_reference" and "80" in row["gaps"][0]
        history, = (await client.get(f"/sessions/{sid}")).json()["subagent_turns"]
        assert history == {"run_id": rid, "tool_call_id": "batch", "ticket_id": detail["id"]}
        session_url = f"/sessions/{row['session_id']}"
        binding = (await client.get(session_url)).json()["local_task"]
        assert binding["parent_run_id"] == rid and binding["source_session_id"] == sid and not binding["retired"]
        stale = f"{detail_url}/{row['id']}"
        revision = {"expected_revision": detail["revision"]}
        assert (await client.post(stale + "/cancel", json=revision)).status_code == 409
        assert (await client.post(stale + "/steer", json={**revision, "text": "late", "request_id": "x"})).status_code == 409
        assert (await client.delete(f"/sessions/{sid}?permanent=true")).status_code == 200
        retired = (await client.get(session_url)).json()["local_task"]
        assert retired["retired"] and "source_session_id" not in retired and "parent_run_id" not in retired
        assert (await client.get(detail_url)).status_code == 404
        assert len(models) == 2


async def test_reconcile_requires_the_original_unknown_receipt_and_never_replays(tmp_path):
    calls = []

    class Unknown:
        spec = ToolSpec("local_update", "offline fault", {"type": "object"}, risk="write")

        async def execute(self, arguments, context):
            calls.append("attempt")
            return ToolResult("Uncertain", True, "interrupted", "unknown")

    parent = FakeModel([delegate("worker")])
    child = FakeModel([ModelTurn(tool_calls=[ToolCall("update", "local_update", {})]), ModelTurn(RAW_CHILD)])
    async with runtime(tmp_path, lambda s: child if s.get("_local_task") else parent,
                       tools=[Unknown()], approved=("task_delegate", "local_update")) as c:
        app = create_app(c, token=TOKEN, manage_lifecycle=False)
        run = await start(c, tmp_path / "workspace", mode="work")
        rid = run["id"]
        assert (await c.wait(rid, timeout=8)).status == "needs_reconciliation"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost",
                                    headers={"Authorization": "Bearer " + TOKEN}) as client:
            url = f"/runs/{rid}/subagents"
            worker, = (await client.get(url)).json()["workers"]
            assert not worker["answer"] and not worker["can_followup"]
            receipt, = worker["unknown_executions"]
            assert receipt["tool_name"] == "local_update" and receipt["tool_call_id"] == "update"
            check = f"/executions/{receipt['id']}/reconcile"
            selection = {"parent_run_id": rid, "run_id": worker["run_id"], "worker_id": worker["id"]}
            body = {"content": "Verified no change", "evidence": "Inspected original file", "is_error": True}
            for mismatch in ({"worker_id": "other"}, {"run_id": rid}):
                denied = await client.post(check, json={**body, "supervision": {**selection, **mismatch}})
                assert denied.status_code == 409, denied.text
            assert c.store.has_unresolved(run["session_id"])
            resolved = {**body, "supervision": selection}
            assert (await client.post(check, json=resolved)).status_code == 200
            assert (await client.post(check, json=resolved)).status_code == 409
            current, = (await client.get(url)).json()["workers"]
            assert not current["unknown_executions"] and not current["answer"]
            assert not c.store.has_unresolved(run["session_id"]) and calls == ["attempt"]
            assert len(parent.calls) == len(child.calls) == 1 and len(c.store.list_runs()) == 2
