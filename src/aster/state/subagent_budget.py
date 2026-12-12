"""Atomic subagent charging against the original, per-run execution ledgers.

Every query here runs in the same SQLite transaction as the ordinary counter
increment. A pending provider request has already paid its request charge;
unknown token counts remain unknown in usage and only the known floor is used.
"""
from __future__ import annotations

import json
import time

from aster.state.store import ACTIVE, BudgetExceeded, DeadlineExceeded


class ShareInUse(BudgetExceeded):
    """A sibling still holds its initial allocation. Only wait at a safe boundary."""


def pool_binding(db, rid):
    row = db.execute(
        "SELECT b.binding_json,b.retired FROM runs r JOIN local_task_bindings b ON b.session_id=r.session_id "
        "WHERE r.id=?", (rid,)).fetchone()
    if row is None:
        return None
    binding = json.loads(row["binding_json"])
    if not binding.get("subagent_mode") or "shared_budget" not in binding:
        return None
    if row["retired"]:
        raise BudgetExceeded("Supervised assignment retired")
    return binding


def deadline(db, rid, fallback):
    binding = pool_binding(db, rid)
    if binding is None:
        return fallback
    parent = db.execute("SELECT deadline_at FROM run_budgets WHERE run_id=?",
                        (binding["parent_run_id"],)).fetchone()
    if not parent:
        raise BudgetExceeded("Missing supervisor deadline")
    return min(parent["deadline_at"], fallback)


def _known_tokens(db, rid, expected):
    rows = db.execute(
        "SELECT json_extract(usage_json,'$.input_tokens'),json_extract(usage_json,'$.output_tokens') "
        "FROM usage WHERE run_id=?", (rid,)).fetchall()
    if len(rows) != expected:
        raise BudgetExceeded("Incomplete subagent usage ledger")
    return sum(value for row in rows for value in row if type(value) is int and value >= 0)


def check_reservation(db, rid, field, amount, waiting):
    """Enforce both the group's total and each live sibling's protected share."""
    binding = pool_binding(db, rid)
    parent_id = binding["parent_run_id"] if binding else rid
    ticket = db.execute(
        "SELECT t.id,t.cancel_requested,r.status,r.config_json,b.deadline_at,b.iterations,b.model_requests,b.tool_calls "
        "FROM local_task_tickets t JOIN runs r ON r.id=t.parent_run_id LEFT JOIN run_budgets b ON b.run_id=r.id "
        "WHERE t.origin='subagent' AND t.parent_run_id=?", (parent_id,)).fetchone()
    if not ticket:
        if binding:
            raise BudgetExceeded("Missing subagent ticket")
        return
    if binding and (ticket["id"] != binding["ticket_id"] or ticket["status"] != "running"
                    or ticket["cancel_requested"]):
        raise BudgetExceeded("Subagent assignment stopped")
    if not ticket["deadline_at"] or time.time() >= ticket["deadline_at"]:
        raise DeadlineExceeded("The supervising turn deadline has expired")
    limits = json.loads(ticket["config_json"])
    workers = db.execute(
        "SELECT w.id,w.run_id,w.state,r.status,r.request_id,b.started_at,b.iterations,b.model_requests,b.tool_calls,"
        "a.binding_json,a.retired FROM local_task_workers w "
        "LEFT JOIN runs r ON r.id=w.run_id AND r.session_id=w.session_id "
        "LEFT JOIN run_budgets b ON b.run_id=r.id LEFT JOIN local_task_bindings a ON a.session_id=w.session_id "
        "WHERE w.ticket_id=?", (ticket["id"],)).fetchall()
    if not workers or (binding and not any(row["run_id"] == rid for row in workers)):
        raise BudgetExceeded("Missing subagent assignment")
    used = reserved = deferred = tokens = 0
    key = "max_" + field
    for worker in workers:
        child = worker["run_id"]
        if not worker["binding_json"] or worker["retired"]:
            raise BudgetExceeded("Incomplete subagent bindings")
        marker = json.loads(worker["binding_json"])
        earlier = binding and marker.get("batch", 1) < binding.get("batch", 1)
        if (marker.get("parent_run_id") != parent_id or marker.get("ticket_id") != ticket["id"]
                or marker.get("worker_id") != worker["id"]
                or child and worker["request_id"] != f"local-task:{worker['id']}:0"
                or earlier and worker["status"] != "completed"
                or binding and not earlier and (marker.get("batch", 1) != binding.get("batch", 1)
                                                 or marker.get("shared_budget") != binding["shared_budget"])):
            raise BudgetExceeded("Invalid subagent charge identity")
        if worker["started_at"] is None:
            if worker["status"] in (*ACTIVE, "completed") or (
                    child and db.execute("SELECT 1 FROM usage WHERE run_id=?", (child,)).fetchone()):
                raise BudgetExceeded("Missing subagent budget")
        else:
            used += worker[field]
            tokens += _known_tokens(db, child, worker["model_requests"])
        active = worker["status"] in (*ACTIVE, "queued") or not child and worker["state"] == "queued"
        if binding and child != rid and active and child not in waiting:
            share = max(0, marker["initial_budget"][key] - (worker[field] or 0))
            if marker.get("is_verifier") and not child:
                deferred += share  # A verifier cannot run until all producers finish.
            else:
                reserved += share
    remaining = limits[key] - ticket[field]
    token_cap = limits["max_total_tokens"] - _known_tokens(db, parent_id, ticket["model_requests"])
    if binding:
        # A frozen source may have narrowed the run's policy before admission.
        # Its allowance already excludes the parent's use and one final response.
        remaining = min(remaining - int(field != "tool_calls"), binding["shared_budget"][key])
        token_cap = min(token_cap, binding["shared_budget"]["max_total_tokens"])
    if used + amount + deferred > remaining or tokens >= token_cap:
        raise BudgetExceeded("Shared subagent execution budget exhausted")
    if used + amount + deferred + reserved > remaining:
        raise ShareInUse("Another subagent still owns this allocation")
