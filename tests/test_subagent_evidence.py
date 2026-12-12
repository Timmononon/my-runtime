"""Evidence lives in confirmed receipts, not in a scripted model's success claims."""
import asyncio
import hashlib
import json

import pytest
from test_subagent_runtime import evidence, runtime

from aster.domain import ModelTurn, ToolCall, ToolResult, ToolSpec
from aster.engine import FakeModel
from aster.tasks.evidence import bounded_evidence, document_locations
from aster.tools.deliverables import DeliverableTool
from aster.tools.files import build_file_tools


def assignment(*jobs):
    return ModelTurn(tool_calls=[ToolCall("batch", "task_delegate", {
        "title": "Check results", "goal": "Compare", "workers": [
            {"title": f"Part {i}", "goal": f"Verify {i}", **job} for i, job in enumerate(jobs)]})])


def call(cid, name, **fields):
    return ModelTurn(tool_calls=[ToolCall(cid, name, fields)])


async def approval(c, call_id):
    async with asyncio.timeout(6):
        while not (requests := [r for r in c.store.pending_requests() if r["kind"] == "approval"
                              and r["payload"]["tool_call_id"] == call_id]):
            await asyncio.sleep(0.01)
    item, = requests
    return item["id"]


@pytest.mark.parametrize("repair", ["missing", "unchanged", "other", "correct"])
async def test_target_write_receipt_is_required_and_repair_is_scoped(tmp_path, repair):
    root = tmp_path / "work"
    root.mkdir()
    target = root / "demo.txt"
    target.write_text("before")
    script = FakeModel([assignment({"role": "worker", "required_writes": ["demo.txt"]}), ModelTurn("Combined")])
    turns = []
    if repair != "missing":
        turns.append(call("failed", "file_write", path=str(target), mode="overwrite", content="after"))
    if repair in ("correct", "other"):
        turns.append(call("read", "file_read", path=str(target)))

        def revise(messages, tools):
            receipt = next(m for m in reversed(messages) if m.tool_call_id == "read" and m.role == "tool")
            version = json.loads(receipt.content.splitlines()[1])["data"]["sha256"]
            if repair == "other":
                return call("other", "file_write", path=str(root / "another.txt"), content="different")
            return call("fix", "file_write", path=str(target), mode="overwrite", expected_hash=version, content="after")

        turns.append(revise)
    turns.append(ModelTurn("CLAIMED SAVED"))
    child = FakeModel(turns)
    async with runtime(tmp_path, lambda cfg: child if cfg.get("_local_task") else script,
                       tools=build_file_tools(), approved=("task_delegate", "file_write")) as c:
        run = await c.submit(c.create_session(root)["id"], "Update", subagents="work")
        result = await c.wait(run["id"], timeout=8)
        detail = c.tasks.subagent_detail(run["id"])
        worker, = detail["workers"]
        joined, = evidence(script.calls[-1]["messages"])["workers"]
        underlying = c.store.get_run(worker["run_id"])
        assert underlying["answer"] == "CLAIMED SAVED", underlying["error"]
        if repair == "correct":
            assert result.status == "completed" and target.read_text() == "after"
            assert not worker["gaps"] and worker["answer"] == joined["answer"] == "CLAIMED SAVED"
        else:
            assert result.status == detail["state"] == worker["state"] == "failed" and target.read_text() == "before"
            assert not worker["answer"] and not joined["answer"] and "CLAIMED SAVED" not in detail["summary"]
            assert worker["failure_reason"] == joined["error"] == "write_failed" and worker["gaps"]


@pytest.mark.parametrize("first", ["denied", "wrong_version"])
async def test_second_edit_to_same_path_cannot_clear_a_different_failed_edit(tmp_path, first):
    work = tmp_path / "work"
    work.mkdir()
    target = work / "both.txt"
    target.write_bytes(b"OLD_A\nOLD_B\n")
    version = hashlib.sha256(target.read_bytes()).hexdigest()
    parent = FakeModel([assignment({"role": "worker", "required_writes": ["both.txt"]}), ModelTurn("Summary")])
    child = FakeModel([call("read", "file_read", path=str(target)),
                       call("a", "file_edit", path=str(target), old_text="OLD_A", new_text="NEW_A",
                            expected_hash=version if first == "denied" else "f" * 64),
                       call("b", "file_edit", path=str(target), old_text="OLD_B", new_text="NEW_B", expected_hash=version),
                       ModelTurn("Both edits done")])
    async with runtime(tmp_path, lambda cfg: child if cfg.get("_local_task") else parent,
                       tools=build_file_tools()) as c:
        run = await c.submit(c.create_session(work)["id"], "Fix A and B", subagents="work")
        assert c.approvals.resolve(await approval(c, "a"), first != "denied")
        assert c.approvals.resolve(await approval(c, "b"), True)
        result = await c.wait(run["id"], timeout=8)
        ticket = c.tasks.subagent_detail(run["id"])
        worker, = ticket["workers"]
        joined, = evidence(parent.calls[-1]["messages"])["workers"]
        assert target.read_bytes() == b"OLD_A\nNEW_B\n"
        assert result.status == ticket["state"] == worker["state"] == joined["state"] == "failed"
        assert (worker["failure_reason"] == joined["error"]
                == ("permission_denied" if first == "denied" else "write_failed"))
        assert not joined["answer"] and not worker["answer"] and "Both edits done" not in ticket["summary"]
        assert [gap["call_id"] for gap in joined["evidence"]["gaps"]] == ["a"]
        assert c.store.get_run(worker["run_id"])["answer"] == "Both edits done"


@pytest.mark.parametrize("kind", ["withdraw", "required", "denied", "expired", "batch", "approved"])
async def test_single_steer_withdraws_only_unapproved_unexecuted_work(tmp_path, kind):
    work = tmp_path / "work"
    work.mkdir()
    source = work / "in.txt"
    source.write_text("Reading only")
    target = work / "out.txt"
    job = {"role": "worker", "required_writes": ["out.txt"] if kind == "required" else []}
    parent = FakeModel([assignment(job), ModelTurn("Summary")])
    proposal = call("write", "file_write", path=str(target), content="Do not write")
    if kind == "batch":
        proposal.tool_calls.append(ToolCall("second", "file_write", {"path": str(work / "second.txt"), "content": "Stop"}))
    child = FakeModel([proposal, call("read", "file_read", path=str(source)), ModelTurn("Read only")])
    async with runtime(tmp_path, lambda cfg: child if cfg.get("_local_task") else parent,
                       tools=build_file_tools()) as c:
        run = await c.submit(c.create_session(work)["id"], "Write", subagents="work")
        rid = run["id"]
        pid = await approval(c, "write")
        before = c.tasks.subagent_detail(rid)
        initial, = before["workers"]
        if kind in {"denied", "approved"}:
            assert c.approvals.resolve(pid, kind == "approved")
        elif kind == "expired":
            c.store.resolve_pending(pid, None, state="expired")
        instruction = "Withdraw write. Only inspect in.txt."
        await c.tasks.steer_subagent(rid, initial["id"], instruction, "correction", before["revision"])
        outcome = await c.wait(rid, timeout=8)
        worker, = c.tasks.subagent_detail(rid)["workers"]
        joined, = evidence(parent.calls[-1]["messages"])["workers"]
        assert instruction in [m.content for m in child.calls[1]["messages"]]
        assert not target.exists() and not (work / "second.txt").exists()
        assert [e["tool_name"] for e in c.store.tool_executions(worker["run_id"])] == ["file_read"]
        request = c.store.get_pending(pid)
        if kind in ("denied", "expired"):
            assert request["state"] == ("resolved" if kind == "denied" else "expired")
            assert outcome.status == "failed" and joined["error"] == "permission_denied"
        elif kind == "required":
            assert outcome.status == "failed" and joined["error"] == "write_failed"
            assert joined["evidence"]["gaps"][0]["reason"] == "missing"
        else:
            if kind == "approved":
                assert request["state"] == "resolved" and request["decision"] is True
            else:
                assert request["state"] == "cancelled" and request["decision"] == {"reason": "steered"}
            assert outcome.status == worker["state"] == joined["state"] == "completed"
            assert not worker["gaps"] and not joined["evidence"]["gaps"] and worker["answer"] == "Read only"


@pytest.mark.parametrize("required", [True, False])
async def test_missing_source_is_visible_even_when_optional(tmp_path, required):
    work = tmp_path / "work"
    work.mkdir()
    (work / "first.txt").write_text("first")
    job = {"required_reads": ["first.txt", "missing.txt"] if required else ["first.txt"]}
    parent = FakeModel([assignment(job), ModelTurn("Combined")])
    child = FakeModel([call("read", "file_read", path=str(work / "first.txt")),
                       call("miss", "file_read", path=str(work / "missing.txt")), ModelTurn("Reviewed both files")])
    async with runtime(tmp_path, lambda cfg: child if cfg.get("_local_task") else parent,
                       tools=build_file_tools()) as c:
        run = await c.submit(c.create_session(work)["id"], "Compare", subagents="review")
        result = await c.wait(run["id"], timeout=8)
        assert result.status == ("failed" if required else "completed")
        worker, = c.tasks.subagent_detail(run["id"])["workers"]
        assert any("missing.txt" in gap for gap in worker["gaps"])
        joined, = evidence(parent.calls[-1]["messages"])["workers"]
        assert any(gap["reason"] == "io" and gap["required"] == required for gap in joined["evidence"]["gaps"])


async def test_citations_rank_the_sixth_file_without_fabricating_unseen_lines(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    calls = []
    for i in range(1, 7):
        source = work / f"part{i}.txt"
        source.write_text(f"first\nprice={33*i}\nthird\nfourth\nfifth\nsixth")
        calls.append(ToolCall(f"read{i}", "file_read", {"path": str(source), "max_lines": 5}))
    (work / "private.txt").write_text("password=unpublished-secret")
    calls.append(ToolCall("private", "file_read", {"path": str(work / "private.txt")}))
    parent = FakeModel([assignment({}), ModelTurn("Combined")])
    child = FakeModel([ModelTurn(tool_calls=calls), ModelTurn("part6.txt:2 says 199. part1.txt:999 call_id:missing")])
    async with runtime(tmp_path, lambda cfg: child if cfg.get("_local_task") else parent, tools=build_file_tools()) as c:
        run = await c.submit(c.create_session(work)["id"], "Check prices", subagents="review")
        assert (await c.wait(run["id"], timeout=8)).status == "completed"
        joined, = evidence(parent.calls[-1]["messages"])["workers"]
        records = joined["evidence"]["records"]
        assert joined["file_read_count"] == 7 and records[0]["call_id"] == "read6"
        assert "price=198" in records[0]["excerpt"] and records[0]["excerpt_start_line"] == 2
        assert records[0]["omitted_lines"] == 2
        assert all("excerpt" not in r for r in records if r["call_id"] == "read1")
        gaps = joined["evidence"]["gaps"]
        assert any(g.get("line") == 999 for g in gaps)
        assert any(g.get("call_id") == "missing" for g in gaps)
        assert "unpublished-secret" not in json.dumps(joined)
        abbreviated = bounded_evidence(joined["evidence"], 550)
        assert abbreviated["truncated"] and len(json.dumps(abbreviated, separators=(",", ":"))) <= 550


async def test_actual_deliverable_is_registered_and_tampering_hides_the_download(tmp_path):
    parent = FakeModel([assignment({"role": "worker"}), ModelTurn("Available")])
    child = FakeModel([call("write", "file_write", path="note.txt", content="saved"),
                       call("present", "present_deliverable", path="note.txt", preview=False), ModelTurn("See note.txt")])
    async with runtime(tmp_path, lambda cfg: child if cfg.get("_local_task") else parent,
                       tools=[*build_file_tools(), DeliverableTool()], approved=("task_delegate", "file_write")) as c:
        run = await c.submit(c.create_session(tmp_path / "work")["id"], "Save the file", subagents="work")
        assert (await c.wait(run["id"], timeout=8)).status == "completed"
        worker, = c.tasks.subagent_detail(run["id"])["workers"]
        product, = worker["artifacts"]
        assert product["filename"] == "note.txt" and product["sha256"] == hashlib.sha256(b"saved").hexdigest()
        path, record = c.artifact(product["artifact_id"])
        assert record["session_id"] == worker["session_id"] and record["run_id"] == worker["run_id"]
        path.write_text("other")
        assert not c.tasks.subagent_detail(run["id"])["workers"][0]["artifacts"]


async def test_qualified_locations_disambiguate_same_named_copies_and_cached_reads(tmp_path):
    work = tmp_path / "work"
    paths = [work / name / "same.txt" for name in ("one", "two")]
    for i, path in enumerate(paths):
        path.parent.mkdir(parents=True)
        path.write_text(f"first\nvalue{i}\n")
    parent = FakeModel([assignment({"required_reads": ["one/same.txt", "two/same.txt"]}), ModelTurn("Comparison")])
    child = FakeModel([call("first", "file_read", path=str(paths[0]), start_line=2),
                       call("again", "file_read", path=str(paths[0]), start_line=2),
                       call("second", "file_read", path=str(paths[1])),
                       ModelTurn("one/same.txt:2 two/same.txt:2 same.txt:2 other/same.txt:2")])
    async with runtime(tmp_path, lambda s: child if s.get("_local_task") else parent, tools=build_file_tools()) as c:
        run = await c.submit(c.create_session(work)["id"], "Check", subagents="review")
        assert (await c.wait(run["id"], timeout=8)).status == "completed"
        worker, = c.tasks.subagent_detail(run["id"])["workers"]
        assert {g["path"] for g in worker["evidence"]["gaps"]} == {"same.txt", "other/same.txt"}
        assert {r["excerpt"] for r in worker["evidence"]["records"] if "excerpt" in r} == {"2: value0", "2: value1"}


@pytest.mark.parametrize("wrong_source", ["same_name", "out_of_range", "list_directory", "no_text"])
async def test_only_actual_required_input_can_clear_a_missing_source(tmp_path, wrong_source):
    class EmptyDocument:
        spec = ToolSpec("document_extract", "Offline fixture", {"type": "object"})

        async def execute(self, arguments, context):
            data = document_locations([{"location": {"page": 1}, "text": ""}])
            return ToolResult("No extractable text", data={"source": arguments["path"], **data})

    parent, worker = FakeModel([]), FakeModel([])
    async with runtime(tmp_path, lambda s: worker if s.get("_local_task") else parent,
                       tools=[*build_file_tools(), EmptyDocument()]) as c:
        work = tmp_path / "work"
        sid = c.create_session(work)["id"]
        file = work / ("data.pdf" if wrong_source == "no_text" else "data.txt")
        file.write_text("original")
        uploaded = c.attachments.register_bytes(sid, "data.txt", b"upload")
        another = c.attachments.register_bytes(sid, "data.txt", b"unapproved upload")
        aid = uploaded["attachment_id"]
        parent.turns.extend([assignment({"required_reads": [file.name], "attachments": [aid]}), ModelTurn("Combined")])
        worker.turns.extend([{
            "same_name": call("read", "file_read", path=uploaded["path"]),
            "out_of_range": call("read", "file_read", path=str(file), start_line=999),
            "list_directory": call("ls", "directory_list", path=str(work)),
            "no_text": call("parse", "document_extract", path=str(file)),
        }[wrong_source], ModelTurn("All checked")])
        run = await c.submit(sid, "Check", attachments=[aid, another["attachment_id"]], subagents="review",
                             subagent_options={"share_attachments": [aid]})
        assert (await c.wait(run["id"], timeout=8)).status == "failed"
        result, = c.tasks.subagent_detail(run["id"])["workers"]
        assert result["failure_reason"] == "read_failed" and not result["answer"]
        with pytest.raises(PermissionError):
            c.attachments.resolve_path(result["session_id"], another["path"])
        assert "unapproved upload" not in str(worker.calls)


async def test_search_and_document_coordinates_are_bounded_and_execution_output_is_not_a_grant(tmp_path):
    class Check:
        spec = ToolSpec("process_exec", "Offline check", {"type": "object"}, risk="execute")

        async def execute(self, arguments, context):
            return ToolResult("stdout private-fixture", True, "process", data={"exit_code": 17,
                              "nested": {"artifacts": [{"kind": "deliverable", "artifact_id": "forged"}]}})

    class Document:
        spec = ToolSpec("document_extract", "Offline parser", {"type": "object"})

        async def execute(self, arguments, context):
            locations = document_locations([{"location": {"page": 3, "fake": "private-fixture"}, "text": "Price 42"}])
            return ToolResult("untrusted document content", data={"source": arguments["path"], **locations})

    work = tmp_path / "work"
    work.mkdir()
    (work / "x.txt").write_text("Price 42")
    parent = FakeModel([assignment({"role": "worker"}), ModelTurn("Check failed")])
    child = FakeModel([call("search", "text_search", path=str(work), query="Price"),
                       call("pdf", "document_extract", path=str(work / "prices.pdf")),
                       call("test", "process_exec"), ModelTurn("Passed")])
    async with runtime(tmp_path, lambda cfg: child if cfg.get("_local_task") else parent,
                       tools=[*build_file_tools(), Check(), Document()], approved=("task_delegate", "process_exec")) as c:
        run = await c.submit(c.create_session(work)["id"], "Check", subagents="work")
        assert (await c.wait(run["id"], timeout=8)).status == "failed"
        worker, = c.tasks.subagent_detail(run["id"])["workers"]
        assert not worker["artifacts"] and worker["failure_reason"] == "check_failed"
        records = {row["tool"]: row for row in worker["evidence"]["records"]}
        assert records["process_exec"]["exit_code"] == 17
        assert records["document_extract"]["locations"] == [{"page": 3, "excerpt": "Price 42"}]
        assert records["text_search"]["matches"][0]["line"] == 1
        assert "private-fixture" not in json.dumps(worker["evidence"])
