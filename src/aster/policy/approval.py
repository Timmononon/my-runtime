"""Durable, at-most-one resolution for approvals and questions."""
from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import dataclass

from jsonschema import Draft202012Validator

from aster.domain import ToolContext
from aster.state import StateError, Store
from aster.state.store import dumps


class ApprovalWithdrawn(Exception):
    """A steering instruction withdrew a still-pending proposal before dispatch."""


class PendingBroker:
    def __init__(self, store: Store, *, timeout_seconds: float = 300):
        self.store = store
        self.timeout_seconds = timeout_seconds
        self._wakeups: dict[str, asyncio.Event] = {}

    def resolve(self, request_id: str, decision) -> bool:
        # Persist the terminal decision before notifying the local waiter.
        # The stored row stays authoritative when another path resolves the request.
        resolved = self.store.resolve_pending(request_id, decision)
        event = self._wakeups.get(request_id)
        if event:
            event.set()
        return resolved

    def cancel(self, request_id: str, *, steered: bool = False) -> None:
        reason = {"reason": "steered"} if steered else None
        self.store.resolve_pending(request_id, reason, state="cancelled")
        if request_id in self._wakeups:
            self._wakeups[request_id].set()

    def cancel_run(self, run_id: str, *, steered: bool = False) -> None:
        for item in self.store.pending_requests(run_id):
            self.cancel(item["id"], steered=steered and item["kind"] == "approval" and item["expires_at"] > time.time())

    async def request(self, kind: str, payload: dict, context: ToolContext):
        if context.cancel.is_set():
            return None
        pending = self.store.create_pending(context.session_id, context.run_id, kind, payload, self.timeout_seconds)
        pid = pending["id"]
        wakeup = self._wakeups[pid] = asyncio.Event()
        phase = "waiting_approval" if kind == "approval" else "waiting_input"
        self.store.set_run_status(context.run_id, phase)
        slot = context.services.get("human_wait_slot")
        if slot:
            slot.release()
        try:
            if context.emit:
                await context.emit(f"{kind}.waiting", {"request_id": pid, **payload, "expires_at": pending["expires_at"]})
            while self.store.get_pending(pid)["state"] == "pending":
                if context.cancel.is_set():
                    self.cancel(pid)
                    break
                # Use the persisted expiry rather than restarting a timeout on each wakeup.
                # Polling or unrelated notifications must not extend an approval request lifetime.
                remaining = pending["expires_at"] - time.time()
                if remaining <= 0:
                    self.store.resolve_pending(pid, None, state="expired")
                    break
                # Polling also observes decisions persisted by another API path.
                try:
                    await asyncio.wait_for(wakeup.wait(), timeout=min(remaining, 0.1))
                except TimeoutError:
                    pass
                wakeup.clear()
            if slot:
                await slot.resume(context.cancel)
                if context.cancel.is_set() or time.time() >= pending["expires_at"]:
                    return None
                try:
                    context.services["task_interaction_guard"]()
                except (StateError, ValueError, KeyError, TypeError, OSError):
                    return None
            row = self.store.get_pending(pid)
            # resolve_pending changes only pending rows. A denial or expiry
            # already recorded before steering must retain its original meaning.
            if (kind == "approval" and row["state"] == "cancelled" and row["decision"] == {"reason": "steered"}
                    and not context.cancel.is_set() and (steering := context.services.get("steering")) is not None
                    and steering.is_set()):
                raise ApprovalWithdrawn
            return row["decision"] if row["state"] == "resolved" else None
        except asyncio.CancelledError:
            self.cancel(pid)
            raise
        finally:
            self._wakeups.pop(pid, None)
            run = self.store.get_run(context.run_id)
            if run["status"] in ("waiting_approval", "waiting_input"):
                self.store.set_run_status(context.run_id, "running")


@dataclass(frozen=True)
class ApprovedPlan:
    arguments: dict
    digest: str


def _digest(plan):
    return hashlib.sha256(dumps(plan).encode()).hexdigest()


class ApprovalBroker(PendingBroker):
    def approve_plan(self, request_id: str, plan: dict) -> bool:
        """Bind one edited assignment to a still-pending, attended delegation."""
        from aster.tasks.evidence import validate_write_targets
        from aster.tools.tasks import build_task_tools

        with self.store._lock:
            pending = self.store.get_pending(request_id)
            proposal = pending["payload"]
            run = self.store.get_run(pending["run_id"])
            if (pending["kind"] != "approval" or pending["state"] != "pending"
                    or request_id not in self._wakeups or pending["expires_at"] <= time.time()
                    or run["status"] != "waiting_approval" or run["session_id"] != pending["session_id"]
                    or proposal.get("tool_name") != "task_delegate" or proposal.get("editable") is not True
                    or _digest(proposal.get("arguments")) != proposal.get("arguments_hash")):
                raise StateError("This approval cannot accept an edited assignment")
            payload = self.store.run_request(run["id"])
            mode = payload.get("subagents")
            if (mode not in ("review", "work", "auto") or mode != proposal.get("subagent_mode")
                    or payload.get("unattended") or payload.get("kind") or payload["snapshot"].get("_local_task")):
                raise StateError("The supervising turn no longer owns this approval")
            schema = build_task_tools(subagents=mode)[0].spec.parameters
            if not Draft202012Validator(schema).is_valid(plan):
                raise ValueError("Invalid subagent plan")
            options = payload.get("subagent_options", {})
            previous = self.store._task_service.subagent_ticket(run["id"])
            prior = previous["workers"] if previous else []
            if (previous and (previous["state"] != "completed" or previous["cancel_requested"]
                              or previous["batch_count"] + 1 != proposal.get("batch"))):
                raise StateError("The preceding assignments changed while awaiting approval")
            validate_write_targets([*prior, *plan["workers"]], payload["snapshot"]["cwd"],
                                   sandbox=payload["snapshot"].get("sandbox"))
            if options.get("followup") and len(plan["workers"]) != 1:
                raise ValueError("A targeted follow-up accepts one assignment")
            remaining = self.store._task_service.settings()["max_workers"] - len(prior)
            if len(plan["workers"]) + int(options.get("verify", False)) > min(
                    remaining, proposal.get("remaining_workers", remaining)):
                raise ValueError("Too many workers. Reserve a slot for any independent verification.")
            for worker in plan["workers"]:
                profile = worker.get("profile")
                if (type(worker.get("weight", 1)) is not int
                        or profile and (profile not in options.get("profiles", ())
                                        or options["profile_snapshots"][profile]["role"] == "reader"
                                        and worker.get("role") == "worker")
                        or worker.get("required_writes") and worker.get("role") != "worker"
                        or any(a not in options.get("share_attachments", ()) for a in worker.get("attachments", ()))):
                    raise ValueError("The edited plan exceeds the selected scope")
            return self.resolve(request_id, {"approved": True, "subagent_plan": plan, "arguments_hash": _digest(plan),
                                             "original_hash": proposal["arguments_hash"],
                                             "tool_call_id": proposal["tool_call_id"]})

    async def approve(self, payload: dict, context: ToolContext) -> bool | ApprovedPlan:
        decision = await self.request("approval", payload, context)
        if isinstance(decision, dict) and "subagent_plan" in decision:
            if (decision.get("approved") is not True or payload.get("editable") is not True
                    or decision.get("tool_call_id") != payload["tool_call_id"]
                    or decision.get("original_hash") != payload["arguments_hash"]
                    or decision.get("arguments_hash") != _digest(decision["subagent_plan"])):
                return False
            return ApprovedPlan(decision["subagent_plan"], decision["arguments_hash"])
        return decision is True or (isinstance(decision, dict) and decision.get("approved") is True)


class QuestionBroker(PendingBroker):
    async def ask(self, payload: dict, context: ToolContext):
        return await self.request("question", payload, context)
