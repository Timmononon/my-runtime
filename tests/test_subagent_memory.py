"""Optional memory uses the same supervised-turn budget without copying child evidence."""
import json

import pytest
from test_auto_memory_runtime import facts, result, runtime, submit_and_drain
from test_subagent_runtime import delegate

from aster.domain import ModelTurn, Usage
from aster.engine import FakeModel


def settings(limit, **limits):
    return {"permissions": {"auto_approve_tools": ["task_delegate"]},
            "runtime": {"max_model_requests": limit, **limits}}


def factory(*, unknown=None, final_tokens=20):
    def model(snapshot):
        if snapshot.get("_local_task"):
            usage = Usage(input_tokens=None if unknown == "child" else 490, output_tokens=10)
            return FakeModel([ModelTurn("PRIVATE_CHILD_EVIDENCE", usage=usage)])
        proposal = delegate("PRIVATE_ASSIGNMENT")
        proposal.usage = Usage(input_tokens=5, output_tokens=5)
        answer = ModelTurn("Findings", usage=Usage(input_tokens=final_tokens,
                                                      output_tokens=None if unknown == "parent" else 10))
        return FakeModel([proposal, answer])
    return model


@pytest.mark.parametrize(("limit", "gate_count", "extraction_count"), [(3, 0, 0), (4, 1, 0), (5, 1, 1), (10, 1, 1)])
async def test_shared_request_limit_keeps_completed_turn_and_human_evidence(tmp_path, limit, gate_count, extraction_count):
    async with runtime(tmp_path, config=settings(limit), main_factory=factory()) as (c, gates, extracts):
        session = c.create_session(tmp_path)
        run = await submit_and_drain(c, session, subagents="review")
        assert run["status"] == "completed" and run["answer"] == "Findings"
        assert len(gates) == gate_count and len(extracts) == extraction_count
        _, children = c.tasks.subagent_usage_runs(run["id"])
        assert sum(c.store.run_budget(rid)["model_requests"] for rid in [run["id"], *children]) == (
            3 + gate_count + extraction_count)
        assert "PRIVATE_" not in json.dumps([gates, extracts])
        assert result(c, run)["saved"] == extraction_count
        if extraction_count:
            assert facts(c, session).recall()["facts"][0]["value"] == "Windows"
        else:
            assert result(c, run)["reason"] == "budget"


@pytest.mark.parametrize("unknown", ["parent", "child"])
async def test_missing_token_measurements_never_become_free_capture(tmp_path, unknown):
    async with runtime(tmp_path, config=settings(8), main_factory=factory(unknown=unknown)) as (c, gates, extracts):
        run = await submit_and_drain(c, c.create_session(tmp_path), subagents="review")
        assert run["status"] == "completed" and not gates and not extracts
        assert result(c, run)["reason"] == "budget"
        _, children = c.tasks.subagent_usage_runs(run["id"])
        assert any(row.get("input_tokens") is None or row.get("output_tokens") is None
                   for rid in [run["id"], *children] for row in c.store.usage(rid))


@pytest.mark.parametrize(("final_tokens", "gate_count"), [(3500, 1), (3600, 0)])
async def test_worker_tokens_count_toward_gate_and_extraction_limits(tmp_path, final_tokens, gate_count):
    async with runtime(tmp_path, config=settings(9, max_total_tokens=4096),
                       main_factory=factory(final_tokens=final_tokens)) as (c, gates, extracts):
        run = await submit_and_drain(c, c.create_session(tmp_path), subagents="review")
        assert run["status"] == "completed"
        assert len(gates) == gate_count and not extracts
        assert result(c, run)["reason"] == "budget"


@pytest.mark.parametrize("missing", ["budget", "receipt", "binding"])
async def test_child_proof_disappearing_during_gate_stops_extraction(tmp_path, missing, monkeypatch):
    async def drop_proof(coordinator, body):
        child = coordinator.tasks.list_tickets()[0]["workers"][0]["run_id"]
        if missing == "binding":
            monkeypatch.setattr(coordinator.tasks, "subagent_usage_runs", lambda _: (1, None))
        else:
            with coordinator.store.transaction() as db:
                if missing == "budget":
                    db.execute("DELETE FROM run_budgets WHERE run_id=?", (child,))
                else:
                    db.execute("DELETE FROM usage WHERE run_id=?", (child,))

    async with runtime(tmp_path, config=settings(8), main_factory=factory(), gate_handler=drop_proof) as (c, gates, extracts):
        session = c.create_session(tmp_path)
        run = await submit_and_drain(c, session, subagents="review")
        assert run["status"] == "completed" and len(gates) == 1 and not extracts
        assert result(c, run)["status"] == "skipped"
        assert facts(c, session).recall()["no_data"]
