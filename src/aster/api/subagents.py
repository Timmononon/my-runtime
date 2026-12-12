"""Read-only supervision views and explicitly scoped workbench actions."""
from __future__ import annotations

import re
from collections import Counter
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from aster.state import StateError
from aster.state.store import TERMINAL
from aster.tasks.evidence import safe_text
from aster.tools.peer_messages import MAX_TEXT, PER_TICKET


class StopWorker(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=0, strict=True)


class WorkerInput(StopWorker):
    text: str = Field(min_length=1, max_length=8000)
    request_id: str = Field(min_length=1, max_length=200)


class Followup(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    run_id: str = Field(min_length=1, max_length=200)
    worker_id: str = Field(min_length=1, max_length=200)


class SubagentOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    edit_plan: bool = False
    verify: bool = False
    workspace_strategy: Literal["shared", "isolated"] = "shared"
    profiles: list[str] = Field(default_factory=list, max_length=16)
    share_attachments: list[str] = Field(default_factory=list, max_length=20)
    followup: Followup | None = None


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str
    name: str
    description: str
    instructions: str
    role: Literal["reader", "worker"]
    model: str | None = None
    reasoning_effort: str | None = None


class ProfilesPatch(StopWorker):
    profiles: list[Profile] = Field(max_length=64)


class SupervisedExecution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    parent_run_id: str = Field(min_length=1, max_length=200)
    worker_id: str = Field(min_length=1, max_length=200)
    run_id: str = Field(min_length=1, max_length=200)


def session_worker(binding):
    if not binding:
        return None
    item = {key: binding[key] for key in ("ticket_id", "worker_id", "role")}
    mode = binding.get("subagent_mode")
    if mode in ("auto", "review", "work"):
        item.update(subagent_mode=mode, retired=bool(binding["retired"]))
        if not binding["retired"]:
            item.update(source_session_id=binding["source_session_id"], parent_run_id=binding["parent_run_id"])
    return item


def session_worker_detail(coordinator, session_id, binding):
    item = session_worker(binding)
    if not item or not item.get("parent_run_id"):
        return item
    try:
        ticket = coordinator.tasks.subagent_ticket(item["parent_run_id"])
    except (KeyError, StateError):
        return item
    if (not ticket or ticket["id"] != item["ticket_id"]
            or ticket["source_session_id"] != item["source_session_id"]
            or ticket["parent_run_id"] != item["parent_run_id"]):
        return item
    for worker in ticket["workers"]:
        if (worker["state"] == "failed" and worker["id"] == item["worker_id"]
                and worker["session_id"] == session_id and worker.get("run_id") and not worker.get("removed")):
            item["failed_run_id"] = worker["run_id"]
    return item


def supervised_turns(store, session_id):
    """Use only Runtime-owned ticket bindings and completed delegation receipts."""
    with store._lock:
        rows = store.connection.execute("""
            SELECT t.id AS ticket_id, t.parent_run_id AS run_id, e.tool_call_id
            FROM local_task_tickets t
            JOIN tool_executions e ON e.run_id=t.parent_run_id AND e.session_id=t.source_session_id
                AND t.request_id='tool:' || e.id
            WHERE t.origin='subagent' AND t.source_session_id=? AND e.tool_name='task_delegate'
              AND e.state='checkpointed'
            """, (session_id,)).fetchall()
    return [dict(row) for row in rows]


def _pick(row, fields):
    return {key: row[key] for key in fields if key in row}


def visible_batch(ticket, workers):
    """Expose only plain peer notes between retained workers on this exact ticket."""
    count = ticket.get("batch_count", 1)
    if type(count) is not int or count < 1:
        count = 1
    members, projected = {}, []
    for raw, item in zip(ticket["workers"], workers, strict=True):
        batch = raw.get("batch", 1)
        valid = type(batch) is int and 1 <= batch <= count
        projected.append({**item, "batch": batch if valid else 1})
        if valid and not raw.get("removed") and not raw.get("is_verifier"):
            members[raw["id"]] = batch
    messages, seen = [], set()
    notes = ticket.get("peer_messages")
    for row in notes[:PER_TICKET] if isinstance(notes, list) else ():
        if not isinstance(row, dict):
            continue
        mid, sender, recipient = (row.get(key) for key in ("id", "from_worker_id", "to_worker_id"))
        created, text = row.get("created_at"), row.get("text")
        if (not all(isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", key) for key in (mid, sender, recipient))
                or mid in seen or sender == recipient or sender not in members or members.get(recipient) != members[sender]
                or not isinstance(text, str) or len(text) > MAX_TEXT
                or type(created) not in (int, float) or not 0 <= created < 10**12):
            continue
        if text.strip() and safe_text(text, MAX_TEXT) == text:
            messages.append({"id": mid, "from_worker_id": sender, "to_worker_id": recipient,
                             "text": text, "created_at": created})
            seen.add(mid)
    return {"workers": projected, "batch_count": count, "peer_messages": messages}


def visible_options(payload):
    options = payload.get("subagent_options") or {}
    view = _pick(options, ("edit_plan", "verify", "profiles", "share_attachments", "workspace_strategy"))
    if isinstance(options.get("followup"), dict):
        view["followup"] = _pick(options["followup"], ("run_id", "worker_id"))
    return view


def visible_choices(payload):
    options = payload.get("subagent_options") or {}
    return {
        "profiles": [_pick(item, ("id", "name", "role", "model", "reasoning_effort"))
                     for key, item in options.get("profile_snapshots", {}).items() if key in options.get("profiles", [])],
        "attachments": [_pick(item, ("attachment_id", "filename"))
                        for key, item in options.get("attachment_snapshots", {}).items()
                        if key == item.get("attachment_id") and key in options.get("share_attachments", [])],
    }


def _worker_detail(worker, *, live):
    item = _pick(worker, ("id", "title", "role", "state", "session_id", "run_id", "removed",
                          "workspace_strategy", "workspace_state",
                          "profile", "weight", "model", "reasoning_effort", "is_verifier", "failure_reason",
                          "error", "elapsed_seconds", "execution_seconds",
                          "waiting_seconds", "model_requests", "tool_calls", "input_tokens", "output_tokens"))
    item["can_cancel"] = bool(live and worker.get("can_cancel"))
    item["can_steer"] = bool(live and worker.get("can_steer"))
    item["can_followup"] = bool(not live and worker.get("can_followup"))
    if not worker.get("removed"):
        if sandbox := worker.get("sandbox"):
            item["sandbox"] = _pick(sandbox, ("mode", "network_access", "profile"))
        item["goal"] = safe_text(worker["goal"], 8000)
        for key in ("required_reads", "required_writes"):
            item[key] = [safe_text(path, 1024) or "已隐藏" for path in worker.get(key, [])]
    item["answer"] = worker.get("answer") if worker["state"] == "completed" else None
    item["cost_estimate"] = _pick(worker.get("cost_estimate") or {}, ("status", "amount", "currency"))
    activity = [] if worker.get("removed") else worker.get("activity", [])
    item["activity"] = [_pick(row, ("event_id", "at", "type", "name", "duration_ms", "outcome", "is_error", "status"))
                        for row in activity]
    item["activity_truncated"] = bool(activity and worker.get("activity_truncated"))
    item["artifacts"] = [_pick(a, ("artifact_id", "filename", "mime_type", "size"))
                         for a in worker.get("artifacts", []) if a.get("artifact_id")]
    item["gaps"] = [gap for gap in worker.get("gaps", []) if isinstance(gap, str)]
    evidence = worker.get("evidence") or {}
    item["evidence"] = {
        "records": [_pick(row, ("id", "call_id", "tool", "status", "path", "sha256", "start_line",
                                "lines", "truncated", "range_complete", "filename", "excerpt", "locations",
                                "matches", "pages", "exit_code", "outputs", "excerpt_start_line", "omitted_lines",
                                "withheld", "cached"))
                    for row in evidence.get("records", [])],
        "gaps": [_pick(gap, ("id", "call_id", "tool", "reason", "path", "line", "required"))
                 for gap in evidence.get("gaps", [])],
        "truncated": bool(evidence.get("truncated")),
        "file_read_count": evidence.get("file_read_count"),
    }
    item["unknown_executions"] = [_pick(entry, ("id", "tool_name", "tool_call_id"))
                                  for entry in worker.get("unknown_executions", [])]
    # Only the active run projection owns actionable pending questions/approvals.
    return item


def supervised_detail(coordinator, run_id):
    run = coordinator.store.get_run(run_id)
    data = coordinator.tasks.subagent_detail(run_id)
    if (not data or data.get("parent_run_id") != run_id or data.get("source_session_id") != run["session_id"]):
        raise KeyError(run_id)
    value = _pick(data, ("id", "title", "source_session_id", "parent_run_id", "state", "revision",
                         "attention", "wall_seconds"))
    value["parent_status"] = run["status"]
    usage = data["worker_usage"]
    value["worker_usage"] = _pick(usage, ("input_tokens", "output_tokens", "model_requests", "tool_calls"))
    value["worker_usage"]["cost_estimate"] = _pick(usage["cost_estimate"], ("status", "amount", "currency"))
    workers = [_worker_detail(worker, live=run["status"] not in TERMINAL) for worker in data["workers"]]
    value.update(visible_batch(data, workers))
    choices = visible_choices(coordinator.store.run_request(run_id))
    names = {entry["id"]: entry["name"] for entry in choices["profiles"]}
    shared = {entry["attachment_id"]: entry["filename"] for entry in choices["attachments"]}
    counts = Counter(name.casefold() for name in shared.values())
    for raw, item in zip(data["workers"], value["workers"], strict=True):
        if name := names.get(item.get("profile")):
            item["profile_name"] = name
        if not item.get("removed"):
            granted = {key: shared[key] for key in raw.get("attachments", []) if key in shared}
            item["shared_files"] = [f"{name}（{key}）" if counts[name.casefold()] > 1 else name
                                    for key, name in granted.items()]
            # This ID only disambiguates an existing receipt. Never infer a
            # grant from the filename, add an artifact or rewrite the path.
            records = (raw.get("evidence") or {}).get("records", [])
            for receipt, view in zip(records, item["evidence"]["records"], strict=True):
                aid = receipt.get("attachment_id")
                if isinstance(aid, str) and aid in granted:
                    view["attachment_id"] = aid
    return value


def check_supervised_execution(coordinator, selection, execution_id):
    detail = supervised_detail(coordinator, selection.parent_run_id)
    execution = coordinator.store.tool_execution(execution_id)
    if (detail["parent_status"] not in TERMINAL or execution["state"] != "outcome_unknown"
            or execution["run_id"] != selection.run_id or not any(
                worker["id"] == selection.worker_id and worker["run_id"] == selection.run_id
                and worker["session_id"] == execution["session_id"]
                and any(row["id"] == execution_id for row in worker["unknown_executions"])
                for worker in detail["workers"])):
        raise StateError("The unknown execution is no longer bound to this supervised turn")
    coordinator.store.require_session_writable(detail["source_session_id"])
    coordinator.store.require_session_writable(execution["session_id"])


def create_subagents_router(coordinator):
    router = APIRouter()

    @router.get("/subagents/profiles")
    async def profiles():
        return coordinator.tasks.subagent_profiles()

    @router.patch("/subagents/profiles")
    async def change_profiles(body: ProfilesPatch):
        return coordinator.tasks.update_subagent_profiles(body.expected_revision,
                                                         [p.model_dump(exclude_unset=True) for p in body.profiles])

    @router.get("/runs/{run_id}/subagents")
    async def detail(run_id: str):
        return supervised_detail(coordinator, run_id)

    @router.post("/runs/{run_id}/subagents/{worker_id}/cancel")
    async def cancel(run_id: str, worker_id: str, body: StopWorker):
        await coordinator.tasks.cancel_subagent(run_id, worker_id, expected_revision=body.expected_revision)
        return supervised_detail(coordinator, run_id)

    @router.post("/runs/{run_id}/subagents/{worker_id}/steer")
    async def steer(run_id: str, worker_id: str, body: WorkerInput):
        await coordinator.tasks.steer_subagent(run_id, worker_id, **body.model_dump())
        return supervised_detail(coordinator, run_id)

    return router
