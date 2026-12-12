"""Offline human choices, narrow worker actions and evidence boundaries."""
import asyncio
import json
from pathlib import Path

import pytest
from test_subagent_evidence import assignment, call
from test_subagent_runtime import evidence, runtime

from aster.domain import ModelTurn, Usage
from aster.engine import FakeModel, telemetry
from aster.state import StateError
from aster.tasks.evidence import validate_write_targets
from aster.tools.files import build_file_tools


async def wait_for_question(c):
    async with asyncio.timeout(5):
        while not (requests := c.store.pending_requests()):
            await asyncio.sleep(0.01)
    request, = requests
    assert request["kind"] == "question"
    return request


async def test_steer_replaces_withdrawn_question_without_a_spurious_missing_source(tmp_path):
    parent = FakeModel([assignment({"role": "worker"}), ModelTurn("Combined")])
    ask = call("question", "ask_user_question", question="Which product?")
    ask.usage = Usage(input_tokens=23, output_tokens=8)
    child = FakeModel([ask, ModelTurn("Done", usage=Usage(input_tokens=12, output_tokens=5))])
    async with runtime(tmp_path, lambda s: child if s.get("_local_task") else parent) as c:
        run = await c.submit(c.create_session(tmp_path / "work")["id"], "Inspect", subagents="work")
        rid = run["id"]
        pending = await wait_for_question(c)
        ticket = c.tasks.subagent_detail(rid)
        worker, = ticket["workers"]
        assert worker["can_steer"] and worker["can_cancel"]
        await asyncio.sleep(0.03)
        action = (rid, worker["id"], "Check product B exclusively", "suggestion", ticket["revision"])
        with pytest.raises(StateError):
            await c.tasks.steer_subagent(*action[:-1], ticket["revision"] + 1)
        await c.tasks.steer_subagent(*action)
        await c.tasks.steer_subagent(*action)
        with pytest.raises(StateError, match="changed"):
            await c.tasks.cancel_subagent(rid, worker["id"], ticket["revision"])
        with pytest.raises(StateError):
            await c.tasks.steer_subagent(rid, worker["id"], "Other", *action[-2:])
        assert (await c.wait(rid, timeout=6)).status == "completed"
        assert c.store.get_pending(pending["id"])["state"] == "cancelled"
        assert [m.content for m in child.calls[-1]["messages"]].count(action[2]) == 1
        final = c.tasks.subagent_detail(rid)
        done, = final["workers"]
        assert not done["can_steer"] and done["can_followup"] and done["gaps"] == []
        with pytest.raises(StateError):
            await c.tasks.steer_subagent(rid, done["id"], "Another", "new", final["revision"])
        with pytest.raises(StateError):
            await c.tasks.cancel_subagent(rid, done["id"], final["revision"])
        assert evidence(parent.calls[-1]["messages"])["workers"][0]["evidence"]["gaps"] == []
        report = telemetry.performance(c.store, rid, data_dir=c.data_dir)
        info, = report["subagent_workers"]
        assert info["model_requests"] == 2 and info["tool_calls"] == 1
        assert (info["input_tokens"], info["output_tokens"]) == (35, 13)
        assert info["waiting_seconds"] > 0 and info["execution_seconds"] > 0
        assert (info["waiting_seconds"] + info["execution_seconds"] + info["queued_seconds"]
                == pytest.approx(info["elapsed_seconds"], abs=0.001))
        assert report["subagent_wall_seconds"] == final["wall_seconds"] >= info["elapsed_seconds"]
        assert action[2] not in json.dumps(report)
        await c.change_session_lifecycle(worker["session_id"], "delete")
        removed, = c.tasks.subagent_detail(rid)["workers"]
        assert not removed["answer"] and not removed["can_followup"] and removed["removed"]
        assert "Done" not in c.tasks.subagent_ticket(rid)["summary"]


async def test_single_cancel_keeps_sibling_but_does_not_start_automatic_verification(tmp_path):
    parent = FakeModel([assignment({"role": "worker"}, {}), ModelTurn("Partial")])
    asked = FakeModel([call("ask", "ask_user_question", question="Choose")])
    sibling = FakeModel([ModelTurn("Other findings")])
    verifier = FakeModel([ModelTurn("Should never start")])

    def factory(s):
        if not (binding := s.get("_local_task")):
            return parent
        return verifier if binding["is_verifier"] else (asked if binding["role"] == "worker" else sibling)

    async with runtime(tmp_path, factory) as c:
        run = await c.submit(c.create_session(tmp_path / "work")["id"], "Inspect", subagents="work",
                             subagent_options={"verify": True})
        rid = run["id"]
        await wait_for_question(c)
        ticket = c.tasks.subagent_detail(rid)
        target = ticket["workers"][0]["id"]
        with pytest.raises(StateError):
            await c.tasks.cancel_subagent(rid, target, ticket["revision"] + 1)
        # A delayed scheduler projection can land between confirmation and POST.
        # Progress events must not invalidate a human command on a live sibling.
        async with asyncio.timeout(4):
            while c.tasks.subagent_detail(rid)["workers"][1]["state"] != "completed":
                await asyncio.sleep(0.01)
        c.tasks._save_projection(ticket["id"])
        assert c.tasks.subagent_detail(rid)["revision"] == ticket["revision"]
        assert any(e["type"] == "task.updated" and e["payload"]["state"] == "waiting"
                   for e in c.store.events(run_id=rid))
        await c.tasks.cancel_subagent(rid, target, ticket["revision"])
        assert (await c.wait(rid, timeout=6)).status == "failed"
        children = evidence(parent.calls[-1]["messages"])["workers"]
        assert [w["state"] for w in children] == ["cancelled", "completed", "cancelled"]
        assert children[1]["answer"] == "Other findings"
        assert not verifier.calls and not c.store.pending_requests()


async def test_worker_direction_rechecks_authority_and_normal_tasks_keep_progress_revisions(tmp_path):
    parent = FakeModel([assignment({"role": "worker"}), ModelTurn("Combined")])
    worker = FakeModel([call("question", "ask_user_question", question="What next?")])
    async with runtime(tmp_path, lambda s: worker if s.get("_local_task") else parent) as c:
        ordinary = c.tasks.create_ticket(c.create_session(tmp_path / "normal")["id"], "Background", "Verify")
        c.tasks._save_projection(ordinary["id"])
        assert c.tasks.get_ticket(ordinary["id"])["revision"] == ordinary["revision"] + 1
        rid = (await c.submit(c.create_session(tmp_path / "work")["id"], "Check", subagents="work"))["id"]
        await wait_for_question(c)
        ticket = c.tasks.subagent_detail(rid)
        target, = ticket["workers"]
        (c.data_dir / "config.yaml").write_text("permissions:\n  denied_tools: [file_read]\n")
        with pytest.raises(StateError):
            await c.tasks.steer_subagent(rid, target["id"], "Fresh instruction", "new", ticket["revision"])
        assert not c.store.list_mailbox(target["session_id"])
        c.cancel(rid)
        assert (await c.wait(rid, timeout=6)).status == "cancelled"


async def test_custom_profile_is_pinned_at_submit_and_cannot_grant_another_role(tmp_path):
    profile = {"id": "audit", "name": "Audit", "description": "Inspect units", "role": "reader",
               "instructions": "Report with the original units.", "model": "local-audit", "reasoning_effort": "low"}
    assignment_data = {"profile": "audit"}
    parent = FakeModel([assignment(assignment_data), ModelTurn("Summary")])
    child = FakeModel([ModelTurn("Finding")])
    async with runtime(tmp_path, lambda s: child if s.get("_local_task") else parent) as c:
        sid = c.create_session(tmp_path / "work")["id"]
        catalog = c.tasks.subagent_profiles()
        assert len(catalog["profiles"]) == 7 and all(p["builtin"] for p in catalog["profiles"])
        for extra in ({"id": "explorer"}, {"provider_id": "unapproved"}, {"instructions": "password=not-for-output"}):
            with pytest.raises(ValueError):
                c.tasks.update_subagent_profiles(catalog["revision"], [{**profile, **extra}])
        current = c.tasks.update_subagent_profiles(catalog["revision"], [profile])
        with pytest.raises(StateError):
            c.tasks.update_subagent_profiles(catalog["revision"], [])
        with pytest.raises(ValueError, match="absent"):
            await c.submit(sid, "Inspect", subagents="review", subagent_options={"profiles": ["audit"]})
        cfg = c.providers.get("deepseek")
        c.providers.update("deepseek", expected_revision=cfg["revision"],
                           models=[*cfg["models"], {"id": "local-audit", "effort_levels": ["low"]}])
        run = await c.submit(sid, "Inspect", subagents="review", subagent_options={"profiles": ["audit"]},
                             provider_id="deepseek", model="deepseek-flash", reasoning_effort="high")
        c.tasks.update_subagent_profiles(current["revision"], [])
        assert (await c.wait(run["id"], timeout=6)).status == "completed"
        assert profile["instructions"] in child.calls[0]["system"]
        result, = c.tasks.subagent_detail(run["id"])["workers"]
        assert (result["model"], result["reasoning_effort"]) == ("local-audit", "low")
        assert c.store.run_request(result["run_id"])["snapshot"]["_provider"]["id"] == "deepseek"
        assert c.store.run_request(run["id"])["selection"]["model"] == "deepseek-flash"
        with pytest.raises(ValueError):
            await c.submit(sid, "Cannot reuse", subagents="review", subagent_options={"profiles": ["audit"]})


@pytest.mark.parametrize("case", ["missing_grant", "elevate", "same_file", "attachment", "tamper"])
async def test_unauthorized_or_conflicting_assignments_never_start(tmp_path, case):
    parent = FakeModel([])
    async with runtime(tmp_path, lambda s: parent) as c:
        work = tmp_path / "work"
        sid = c.create_session(work)["id"]
        record = c.attachments.register_bytes(sid, "input.txt", b"one")
        aid = record["attachment_id"]
        options = {"profiles": ["explorer"]}
        if case == "same_file":
            jobs = [{"role": "worker", "required_writes": ["notes/../summary.md"]},
                    {"role": "worker", "required_writes": [str(work / "SuMMary.md")]}]
            with pytest.raises(ValueError):
                validate_write_targets(jobs, work)
        elif case in ("attachment", "tamper"):
            jobs = [{"attachments": [aid]}]
            if case == "tamper":
                options["share_attachments"] = [aid]
        else:
            jobs = [{"role": "worker", "profile": "explorer" if case == "elevate" else "coder"}]

        def plan(messages, tools):
            if case == "tamper":
                Path(record["path"]).write_bytes(b"two")
            return assignment(*jobs)

        parent.turns.append(plan)
        run = await c.submit(sid, "Check", attachments=[aid], subagents="work", subagent_options=options)
        assert (await c.wait(run["id"], timeout=6)).status == "failed"
        assert len(parent.calls) == 1 and not c.tasks.list_tickets() and len(c.store.list_runs()) == 1


async def test_attachment_is_scoped_to_selected_assignment_and_withheld_from_secondary_handoffs(tmp_path):
    first = FakeModel([])
    follow_plan = assignment({})
    follow_plan.tool_calls[0].id = "follow"
    follow_parent = FakeModel([follow_plan, ModelTurn("Done")])
    parents = iter([first, follow_parent])
    attached, sibling, verifier, follow_child = [FakeModel([ModelTurn("Public result")]) for _ in range(4)]
    ordinary = iter([sibling, follow_child])

    def factory(s):
        if not (binding := s.get("_local_task")):
            return next(parents)
        if binding["is_verifier"]:
            return verifier
        return attached if binding["attachment_grants"] else next(ordinary)

    async with runtime(tmp_path, factory, tools=build_file_tools()) as c:
        sid = c.create_session(tmp_path / "work")["id"]
        record = c.attachments.register_bytes(sid, "input.txt", b"private selected source")
        aid = record["attachment_id"]
        other = c.attachments.register_bytes(sid, "other.txt", b"unselected source")["attachment_id"]
        with pytest.raises(ValueError):
            await c.submit(sid, "Old upload", subagents="review", subagent_options={"share_attachments": [aid]})
        first.turns.extend([assignment({"attachments": [aid], "required_reads": [aid]}, {}), ModelTurn("Combined")])
        attached.turns[:] = [call("read", "file_read", path=record["path"]), ModelTurn("private derived result")]
        run = await c.submit(sid, "Check", attachments=[aid, other], subagents="review",
                             subagent_options={"share_attachments": [aid], "verify": True})
        rid = run["id"]
        assert (await c.wait(rid, timeout=8)).status == "completed", c.tasks.subagent_detail(rid)
        granted, unshared, review = c.tasks.subagent_detail(rid)["workers"]
        assert granted["attachments"] == [aid] and granted["file_reads"][0]["sha256"] == record["sha256"]
        assert c.attachments.list(granted["session_id"]) == [record]
        for worker in [unshared, review]:
            assert c.attachments.list(worker["session_id"]) == []
            with pytest.raises(PermissionError):
                c.attachments.resolve(worker["session_id"], aid)
        with pytest.raises(PermissionError):
            c.attachments.register_path(granted["session_id"], "missing.txt")
        follow = {"run_id": rid, "worker_id": granted["id"]}
        new = await c.submit(sid, "Check again", subagents="review", subagent_options={"followup": follow})
        outcome = await c.wait(new["id"], timeout=8)
        assert outcome.status == "completed", outcome.error
        assert "private selected source" in attached.calls[0]["messages"][-1].content
        assert "unselected source" not in str(attached.calls)
        for child in [sibling, verifier, follow_child]:
            assert "private selected source" not in str(child.calls)
            assert aid not in str(child.calls) and "private derived result" not in str(child.calls)
        assert "attachment_content_withheld" in str(verifier.calls) and "attachment_content_withheld" in str(follow_child.calls)


@pytest.mark.parametrize("qualified", [False, True])
async def test_two_selected_attachments_with_same_filename_need_distinct_citations(tmp_path, qualified):
    parent, child = FakeModel([]), FakeModel([])
    verifier = FakeModel([ModelTurn("Evidence withheld")])

    def factory(settings):
        if not (binding := settings.get("_local_task")):
            return parent
        return verifier if binding["is_verifier"] else child

    async with runtime(tmp_path, factory, tools=build_file_tools()) as c:
        sid = c.create_session(tmp_path / "work")["id"]
        ids = [c.attachments.register_bytes(sid, "cost.txt", data)["attachment_id"] for data in (b"11", b"14", b"77")]
        parent.turns.extend([assignment({"attachments": ids[:2], "required_reads": ids[:2]}), ModelTurn("Compare")])
        citation = ids[0] if qualified else "cost.txt"
        child.turns.extend([call("a", "file_read", path=ids[0]), call("b", "file_read", path=ids[1]),
                            ModelTurn(f"{citation}:1 = 11")])
        run = await c.submit(sid, "Check", attachments=ids, subagents="review",
                             subagent_options={"verify": True, "share_attachments": ids[:2]})
        assert (await c.wait(run["id"], timeout=8)).status == "completed"
        joined = evidence(parent.calls[-1]["messages"])["workers"][0]
        records = joined["evidence"]["records"]
        assert {rec["attachment_id"]: rec["excerpt"] for rec in records} == {ids[0]: "1: 11", ids[1]: "1: 14"}
        assert {r["attachment_id"] for r in joined["file_reads"]} == set(ids[:2])
        assert ids[2] not in str(joined) and not any(aid in str(verifier.calls) for aid in ids)
        if qualified:
            assert not joined["evidence"]["gaps"]
        else:
            gap, = joined["evidence"]["gaps"]
            assert gap["reason"] == "unverified_reference" and gap["path"] == "cost.txt" and gap["line"] == 1
