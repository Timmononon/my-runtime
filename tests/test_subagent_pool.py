"""Shared budgets retain durable receipts while idle allocations can be borrowed."""
import asyncio

import pytest
from test_subagent_runtime import delegate, runtime, start

from aster.domain import ModelTurn, ToolCall, Usage
from aster.engine import FakeModel
from aster.tools.files import build_file_tools


def turns(count):
    return [ModelTurn(tool_calls=[ToolCall(f"inspect{n}", "glob", {"path": ".", "pattern": str(n)})])
            for n in range(count - 1)] + [ModelTurn("Checked")]


@pytest.mark.parametrize(("cap", "counts", "weights", "capacity"), [
    (7, (2, 3), (1, 1), 2), (6, (1, 3), (1, 1), 2), (6, (3, 1), (1, 1), 1),
    (7, (1, 4), (1, 3), 1), (7, (4, 1), (1, 3), 2),
])
async def test_uneven_work_can_use_the_remainder_and_returned_shares(tmp_path, cap, counts, weights, capacity):
    plan = delegate("A", "B")
    for worker, weight in zip(plan.tool_calls[0].arguments["workers"], weights, strict=True):
        worker["weight"] = weight
    parent = FakeModel([plan, ModelTurn("Complete")])
    children = iter(FakeModel(turns(count)) for count in counts)
    async with runtime(tmp_path, lambda s: next(children) if s.get("_local_task") else parent,
                       capacity=capacity, tools=build_file_tools(), max_model_requests=cap,
                       max_iterations=cap, max_tool_calls=cap - 3) as c:
        run = await start(c, tmp_path / "work")
        rid = run["id"]
        result = await c.wait(rid, timeout=8)
        assert result.status == "completed", (result, c.tasks.subagent_ticket(rid))
        ticket = c.tasks.subagent_ticket(rid)
        supervisor = c.store.run_budget(rid)
        budgets = [c.store.run_budget(w["run_id"]) for w in ticket["workers"]]
        assert [b["model_requests"] for b in budgets] == list(counts)
        assert sum(b["iterations"] for b in budgets) + supervisor["iterations"] == cap
        assert sum(b["tool_calls"] for b in budgets) + supervisor["tool_calls"] == cap - 3
        assert all(b["deadline_at"] <= supervisor["deadline_at"] for b in budgets)
        assert supervisor["model_requests"] == 2 and not c.store._share_waiters
        assert c._capacity._value == capacity
        for w, weight in zip(ticket["workers"], weights, strict=True):
            binding = c.tasks.worker_binding(w["session_id"])
            assert binding["budget_weight"] == weight
            assert binding["initial_budget"]["max_model_requests"] == 1 + (cap - 4) * weight // sum(weights)


async def test_concurrent_requests_pay_in_flight_and_leave_one_for_synthesis(tmp_path):
    parent = FakeModel([delegate("A", "B"), ModelTurn("Partial")])
    entered, release = [], asyncio.Event()

    async def initial(messages, tools):
        entered.append(messages[-1].content)
        if len(entered) == 2:
            release.set()
        await asyncio.wait_for(release.wait(), 4)
        return turns(2)[0]

    def factory(settings):
        return FakeModel([initial, ModelTurn("Done")]) if settings.get("_local_task") else parent

    async with runtime(tmp_path, factory, capacity=2, tools=build_file_tools(), max_model_requests=5) as c:
        run = await start(c, tmp_path / "work")
        rid = run["id"]
        result = await c.wait(rid, timeout=8)
        assert result.status == "failed" and len(parent.calls) == 2
        ids = [rid, *(w["run_id"] for w in c.tasks.subagent_ticket(rid)["workers"])]
        assert sorted(c.store.run_budget(i)["model_requests"] for i in ids) == [1, 2, 2]
        assert sum(len(c.store.usage(i)) for i in ids) == 5


async def test_token_floor_accounts_for_a_completed_sibling(tmp_path):
    parent = FakeModel([delegate("A", "B"), ModelTurn("Partial")])
    children = iter([FakeModel([ModelTurn("Done", usage=Usage(input_tokens=3100, output_tokens=50))]),
                     FakeModel([ModelTurn("Done", usage=Usage(input_tokens=3100, output_tokens=50))])])
    async with runtime(tmp_path, lambda s: next(children) if s.get("_local_task") else parent,
                       max_total_tokens=4500) as c:
        run = await start(c, tmp_path / "work")
        await c.wait(run["id"], timeout=8)
        ticket = c.tasks.subagent_ticket(run["id"])
        assert [len(c.store.usage(w["run_id"])) for w in ticket["workers"]] == [1, 0]
        assert ticket["state"] == "failed"
