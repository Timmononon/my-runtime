"""Validate, authorize, journal and execute complete calls in safe batches."""
from __future__ import annotations

import asyncio
import copy
import dataclasses
import hashlib
import json
import time
from functools import partial

from jsonschema import Draft202012Validator

from aster.domain import ToolCall, ToolContext, ToolResult, ToolSpec, to_dict
from aster.policy import ApprovalBroker, PermissionPolicy
from aster.policy.approval import ApprovalWithdrawn, ApprovedPlan
from aster.sandbox.policy import COMMANDS, WORKSPACE_TOOLS, WORKSPACE_WRITES
from aster.state import StateError, Store
from aster.state.store import dumps
from aster.tools.peer_messages import PEER_TOOL, SubagentMessageTool
from aster.tools.registry import Registry


def rejected(message: str, category: str = "validation") -> ToolResult:
    return ToolResult(message, is_error=True, error_category=category, outcome="not_executed")


@dataclasses.dataclass
class EffectiveTool:
    original: object
    spec: ToolSpec

    async def execute(self, arguments, context):
        return await self.original.execute(arguments, context)


def steering(context):
    event = context.services.get("steering")
    return event is not None and event.is_set()


class Dispatcher:
    def __init__(self, registry: Registry, store: Store, policy: PermissionPolicy,
                 approvals: ApprovalBroker | None = None, *, max_concurrency: int = 4,
                 cancellation_grace: float = 5):
        self.registry, self.store, self.policy, self.approvals = registry, store, policy, approvals
        self.max_concurrency = max(1, max_concurrency)
        self.cancellation_grace = cancellation_grace
        self._resources: dict[str, asyncio.Lock] = {}
        self.background_tasks: set[asyncio.Task] = set()

    @staticmethod
    def _sandbox_denial(context: ToolContext, call: ToolCall):
        sandbox = context.services.get("sandbox")
        if sandbox is None or (call.name not in WORKSPACE_TOOLS and
                               not (call.name == "http_request" and call.arguments.get("body_from_file"))):
            return None
        if reason := sandbox.denial(call.name, call.arguments):
            return rejected(reason, "permission")
        if guard := context.services.get("sandbox_guard"):
            try:
                guard(call.name)
            except (OSError, ValueError, TypeError, StateError):
                return rejected("Sandbox authority changed before dispatch", "permission")
        return None

    @staticmethod
    def _task_denial(context: ToolContext, tool=None, arguments=None):
        guard = context.services.get("task_guard")
        if guard is None:
            if tool is not None and tool.spec.name == PEER_TOOL:
                return rejected("Messages require a supervised assignment", "permission")
            return None
        try:
            # The closure reads the durable binding again; model arguments and
            # captured metadata alone never confer Worker authority.
            binding = guard()
        except (StateError, KeyError, ValueError, TypeError, OSError):
            return rejected("The supervising task is stopped or requires reconciliation", "permission")
        if tool is not None and tool.spec.name == PEER_TOOL:
            registry = context.services.get("registry")
            tasks = context.services.get("tasks")
            if (type(tool) is not SubagentMessageTool or registry is None or registry.get(PEER_TOOL) is not tool
                    or not binding or not binding.get("subagent_mode") or binding.get("is_verifier") or not tasks):
                return rejected("Only supervised peers may use the Runtime message tool", "permission")
            if arguments is not None:
                try:
                    tasks.check_peer_message(context, binding, arguments)
                except (KeyError, StateError, TypeError, OSError, ValueError):
                    return rejected("Check the sibling, message text and remaining quota", "permission")
            return None  # Normal policy, hooks, approval and execution intent still apply.
        if binding and tool is not None:
            if tool.spec.name in {"task_delegate", "task_cancel"}:
                return rejected("Workers cannot delegate recursively or cancel their supervising task", "permission")
            if binding.get("role") == "reader" and tool.spec.risk != "read":
                return rejected("Reader Workers can only execute read operations", "permission")
        return None

    def _human_context(self, context):
        """Only serialized admission or the built-in question may yield a slot."""
        lease = context.services.get("subagent_capacity")
        if (not lease or not lease.held or self.background_tasks
                or self.store.has_unresolved(context.session_id)):
            return context
        return dataclasses.replace(context, services={**context.services, "human_wait_slot": lease})

    async def _admit(self, call: ToolCall, context: ToolContext, *, reviewed_digest=None):
        if context.cancel.is_set():
            return None, rejected("Cancelled before execution", "cancelled")
        if steering(context):
            return None, rejected("New user instructions are waiting; this call was not executed", "steered")
        if self.store.has_unresolved(context.session_id):
            return None, rejected("An earlier operation needs reconciliation before further dispatch", "permission")
        if denial := self._task_denial(context):
            return None, denial
        tool = self.registry.get(call.name)
        if tool is None:
            return None, rejected(f"Unknown tool: {call.name}", "permission")
        if not isinstance(call.arguments, dict):
            return None, rejected("Tool arguments must be a JSON object")
        errors = sorted(Draft202012Validator(tool.spec.parameters).iter_errors(call.arguments), key=lambda e: str(e.path))
        if errors:
            return None, rejected("Invalid arguments: " + "; ".join(error.message for error in errors[:4]))
        original_tool = tool
        if hasattr(original_tool, "classify"):
            spec = tool.classify(copy.deepcopy(call.arguments))
            if not isinstance(spec, ToolSpec) or spec.name != tool.spec.name or spec.parameters != tool.spec.parameters:
                return None, rejected("Tool classifier returned an invalid execution contract", "permission")
            tool = EffectiveTool(tool, spec)
        if denial := self._task_denial(context, tool, call.arguments) or self._sandbox_denial(context, call):
            return None, denial
        decision = self.policy.evaluate(tool.spec, call, context)
        if decision.action == "deny":
            return None, rejected(decision.reason, "permission")
        hooks = context.services.get("hooks")
        if hooks:
            try:
                hook = await hooks.run("PreToolUse", {"tool_name": call.name, "arguments": call.arguments,
                                                     "tool_call_id": call.id}, context)
            except Exception as error:  # noqa: BLE001 - custom hooks are an untrusted extension boundary.
                return None, rejected(f"PreToolUse hook failed: {type(error).__name__}", "permission")
            if not hook.allow:
                return None, rejected(hook.reason or "PreToolUse denied the call", "permission")
        # Hook mutation of the argument dict cannot inherit the original approval.
        errors = list(Draft202012Validator(tool.spec.parameters).iter_errors(call.arguments))
        if errors:
            return None, rejected("Hook left invalid tool arguments")
        if hasattr(original_tool, "classify"):
            spec = original_tool.classify(copy.deepcopy(call.arguments))
            if not isinstance(spec, ToolSpec) or spec.name != original_tool.spec.name or spec.parameters != original_tool.spec.parameters:
                return None, rejected("Tool classifier returned an invalid post-hook execution contract", "permission")
            tool = EffectiveTool(original_tool, spec)
        if denial := self._task_denial(context, tool, call.arguments) or (hooks and self._sandbox_denial(context, call)):
            return None, denial
        decision = self.policy.evaluate(tool.spec, call, context)
        if decision.action == "deny":
            return None, rejected(decision.reason, "permission")
        if call.name == "task_delegate" and (owner := context.services.get("subagent_run")):
            count = len(call.arguments["workers"])
            if ((decision.action == "ask" or owner.options.get("verify") or owner.ticket)
                    and count + int(owner.options.get("verify", False)) > owner.remaining_workers):
                reason = ("Reserve one worker slot for independent verification"
                          if owner.options.get("verify") else "Too many workers for this Runtime")
                return None, rejected(reason, "worker_limit")
        # Bind the approval request to the arguments validated after pre-tool hooks.
        # The displayed request and its digest must describe the same proposed action.
        approved_digest = hashlib.sha256(dumps(call.arguments).encode()).hexdigest()
        if reviewed_digest is not None:
            if reviewed_digest != approved_digest:
                return None, rejected("The edited plan changed during revalidation", "permission")
        elif decision.action == "ask":
            task_interaction = context.services.get("task_interaction_guard")
            if self.approvals is None or (context.services.get("unattended", False) and not callable(task_interaction)):
                return None, rejected("Approval is required but no attended approval channel is available", "permission")
            if callable(task_interaction):
                try:
                    task_interaction()
                except (StateError, KeyError, ValueError, TypeError, OSError):
                    return None, rejected("The supervising task cannot receive this approval", "permission")
            request = {"tool_name": call.name, "tool_call_id": call.id, "arguments": call.arguments,
                       "arguments_hash": approved_digest, "reason": decision.reason, "risk": tool.spec.risk}
            if call.name == "task_delegate" and (owner := context.services.get("subagent_run")):
                request.update(editable=True, subagent_mode=owner.mode, batch=owner.next_batch,
                               remaining_workers=owner.remaining_workers, verify=owner.options.get("verify", False))
            sandbox = context.services.get("sandbox")
            if sandbox and call.name in COMMANDS | WORKSPACE_WRITES:
                request["sandbox"] = {"mode": sandbox.mode, "network_access": sandbox.network_access}
                if sandbox.profile:
                    request["sandbox"]["profile"] = sandbox.profile
            if steering(context):
                return None, rejected("New user instructions arrived before approval", "steered")
            try:
                approved = await self.approvals.approve(request, self._human_context(context))
            except ApprovalWithdrawn:
                return None, rejected("New user instructions withdrew the pending approval", "steered")
            if not approved:
                return None, rejected("Approval was denied, cancelled or expired", "permission")
            if isinstance(approved, ApprovedPlan):
                if request.get("editable") is not True or call.name != "task_delegate":
                    return None, rejected("This tool does not support a revised plan", "permission")
                # The original assistant message is already immutable. Run the
                # complete admission chain again for the actual human decision.
                edited = ToolCall(call.id, call.name, copy.deepcopy(approved.arguments))
                admitted, denial = await self._admit(edited, context, reviewed_digest=approved.digest)
                if denial is None:
                    call.arguments = copy.deepcopy(edited.arguments)
                return admitted, denial
            if callable(task_interaction):
                try:
                    task_interaction()
                except (StateError, KeyError, ValueError, TypeError, OSError):
                    return None, rejected("The supervising task changed while approval was pending", "permission")
        if context.cancel.is_set():
            return None, rejected("Cancelled before dispatch", "cancelled")
        if steering(context):
            return None, rejected("New user instructions arrived before dispatch", "steered")
        if hashlib.sha256(dumps(call.arguments).encode()).hexdigest() != approved_digest:
            return None, rejected("Arguments changed after approval", "permission")
        if denial := self._task_denial(context, tool):
            return None, denial
        return tool, None

    async def execute(self, calls: list[ToolCall], context: ToolContext) -> list[ToolResult]:
        results: list[ToolResult | None] = [None] * len(calls)
        # Keep admission in order. A side-effecting call is a barrier between read batches.
        pending: list[tuple[int, ToolCall, object]] = []
        stopped = False

        async def flush():
            nonlocal stopped
            if not pending:
                return
            if context.emit:
                await context.emit("tools.batch", {"count": len(pending), "parallel": len(pending) > 1,
                                                    "max_concurrency": self.max_concurrency,
                                                    "tool_call_ids": [call.id for _, call, _ in pending]})
            semaphore = asyncio.Semaphore(self.max_concurrency)

            async def one(item):
                nonlocal stopped
                index, call, tool = item
                async with semaphore:
                    if stopped or context.cancel.is_set() or steering(context):
                        return
                    result = await self._execute_one(tool, call, context)
                    results[index] = result
                    if result.outcome == "unknown":
                        stopped = True
            group = asyncio.gather(*(one(item) for item in pending), return_exceptions=True)
            try:
                completed = await asyncio.shield(group)
            except asyncio.CancelledError:
                context.cancel.set()
                # Collect every sibling before leaving the batch; no orphan
                # tasks may continue mutating state behind a reported failure.
                completed = await asyncio.shield(group)
            pending.clear()
            errors = [item for item in completed if isinstance(item, BaseException)]
            if errors:
                raise errors[0]

        for index, call in enumerate(calls):
            if stopped or context.cancel.is_set() or steering(context):
                break
            tool = self.registry.get(call.name)
            if tool is None or not tool.spec.concurrency_safe or context.services.get("hooks"):
                await flush()
                if stopped or context.cancel.is_set():
                    break
            admitted, denial = await self._admit(call, context)
            if denial is not None:
                results[index] = denial
                continue
            if not admitted.spec.concurrency_safe:
                await flush()
                if stopped or context.cancel.is_set() or steering(context):
                    break
            # Freeze the approved value before waiting for a resource. UI/hooks
            # may still hold references to the original argument dictionary.
            sealed_call = ToolCall(call.id, call.name, copy.deepcopy(call.arguments))
            pending.append((index, sealed_call, admitted))
            if not admitted.spec.concurrency_safe:
                await flush()
        await flush()
        # A correction can supersede the rest of a batch. Keep all actual
        # results, including explicit denials and uncertain dispatches.
        withdrawn = not stopped and not context.cancel.is_set() and steering(context)
        return [result if result is not None else
                rejected("New user instructions arrived before dispatch", "steered") if withdrawn else
                rejected("Not executed because an earlier call stopped this batch", "cancelled")
                for result in results]

    async def _execute_one(self, tool, call: ToolCall, context: ToolContext) -> ToolResult:
        resource = tool.spec.resource
        if resource:
            try:
                resource = resource.format_map(call.arguments)
            except (KeyError, ValueError):
                pass
            lock = self._resources.setdefault(resource, asyncio.Lock())
            async with lock:
                return await self._run(tool, call, context)
        return await self._run(tool, call, context)

    async def _run(self, tool, call: ToolCall, context: ToolContext) -> ToolResult:
        if context.cancel.is_set():
            return rejected("Cancelled while waiting for a resource", "cancelled")
        if steering(context):
            return rejected("New user instructions arrived before dispatch", "steered")
        if denial := self._task_denial(context, tool) or self._sandbox_denial(context, call):
            return denial
        # Other concurrently running calls may legitimately be dispatching. Only
        # terminal unknown entries are a barrier here; admission checks pre-batch state.
        if any(item["state"] == "outcome_unknown" for item in self.store.tool_executions(context.run_id)):
            return rejected("A sibling operation has an unknown effect", "permission")
        # Re-evaluate restrictions at dispatch; no new authorization can be implied.
        if self.policy.evaluate(tool.spec, call, context).action == "deny":
            return rejected("Policy changed before dispatch", "permission")
        # Record intent before dispatch so recovery can distinguish a prepared
        # call from an action that may already have affected external state.
        entry = self.store.prepare_tool(context.session_id, context.run_id, call,
                                        risk=tool.spec.risk, replay_safe=tool.spec.replay_safe)
        if context.cancel.is_set():
            result = rejected("Cancelled before dispatch", "cancelled")
            self.store.commit_tool(entry["id"], result)
            return result
        with self.store.tool_dispatch(entry["id"]):
            return await self._run_dispatched(tool, call, context, entry["id"])

    async def _run_dispatched(self, tool, call: ToolCall, context: ToolContext, execution_id: str) -> ToolResult:
        started = time.monotonic()
        if context.emit:
            await context.emit("tool.started", {"tool_call_id": call.id, "name": call.name})
        child_cancel = asyncio.Event()
        child = dataclasses.replace(context, cancel=child_cancel, services={
            **context.services, "tool_execution_id": execution_id, "tool_call_id": call.id,
        })
        if call.name == "ask_user_question" and not tool.spec.concurrency_safe:
            from aster.tools.interaction import AskUserQuestionTool
            if isinstance(tool, AskUserQuestionTool):
                child = self._human_context(child)
        async def invoke():
            if denial := self._task_denial(child, tool):
                return denial
            observer = context.services.get("read_observer")
            cached = await observer.cached(call) if observer and tool.spec.risk == "read" else None
            if context.cancel.is_set() or child.cancel.is_set():
                return rejected("Cancelled before tool invocation", "cancelled")
            if denial := self._task_denial(child, tool) or self._sandbox_denial(child, call):
                return denial
            if guard := child.services.get("sandbox_guard"):
                # The process supervisor revalidates the specific tool after
                # native setup. This must also cover read-only parser workers.
                child.services["sandbox_guard"] = partial(guard, call.name, launch=True)
            if cached is not None:
                return cached
            if call.name in COMMANDS and (changes := child.services.get("changes")):
                return await changes.command(child, lambda: tool.execute(call.arguments, child))
            return await tool.execute(call.arguments, child)

        task = asyncio.create_task(invoke(), name=f"aster-tool-{call.id}")
        parent_cancel = asyncio.create_task(context.cancel.wait())
        steer_event = context.services.get("steering")
        steer_task = (asyncio.create_task(steer_event.wait()) if steer_event is not None
                      and tool.spec.risk == "read" and tool.spec.replay_safe else None)
        timed_out = False
        try:
            done, _ = await asyncio.wait({task, parent_cancel} | ({steer_task} if steer_task else set()), timeout=tool.spec.timeout_seconds,
                                         return_when=asyncio.FIRST_COMPLETED)
            if task not in done:
                timed_out = not context.cancel.is_set() and not (steer_task and steer_task.done())
                child_cancel.set()
                try:
                    await asyncio.wait_for(asyncio.shield(task), self.cancellation_grace)
                except TimeoutError:
                    self.background_tasks.add(task)
                    task.add_done_callback(self._background_done)
                    result = ToolResult("Tool did not stop within its cancellation grace period; verify effects before continuing",
                                        True, "timeout" if timed_out else "cancelled", "unknown",
                                        data={"cleanup_pending": True})
                except asyncio.CancelledError:
                    result = self._interrupted_result(tool.spec.risk, timed_out)
                except Exception as error:  # noqa: BLE001 - all post-dispatch failures need effect classification.
                    result = self._exception_result(tool.spec.risk, error)
                else:
                    result = task.result()
            else:
                result = task.result()
            if not isinstance(result, ToolResult):
                raise TypeError("Tool returned a non-ToolResult value")
            # Validate JSON persistence before claiming a determined result.
            json.dumps(to_dict(result), allow_nan=False)
        except asyncio.CancelledError:
            child_cancel.set()
            try:
                result = await asyncio.wait_for(asyncio.shield(task), self.cancellation_grace)
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 - cancellation must retain uncertain effects.
                if not task.done():
                    self.background_tasks.add(task)
                    task.add_done_callback(self._background_done)
                result = self._interrupted_result(tool.spec.risk, False)
        except Exception as error:  # noqa: BLE001 - tool implementations have arbitrary exception types.
            result = self._exception_result(tool.spec.risk, error)
        finally:
            parent_cancel.cancel()
            if steer_task:
                steer_task.cancel()
            await asyncio.gather(parent_cancel, *([steer_task] if steer_task else []), return_exceptions=True)
        self.store.commit_tool(execution_id, result)
        if context.emit:
            await context.emit("tool.finished", {"tool_call_id": call.id, "name": call.name,
                                                 "is_error": result.is_error, "outcome": result.outcome,
                                                 "risk": tool.spec.risk, "duration_ms": round((time.monotonic() - started) * 1000, 3)})
        hooks = context.services.get("hooks")
        if hooks:
            try:
                await hooks.run("PostToolUse", {"tool_name": call.name, "tool_call_id": call.id,
                                                "result": to_dict(result)}, context)
            except Exception:  # noqa: BLE001 - optional post hooks cannot erase an already committed result.
                if context.emit:
                    await context.emit("hook.failed", {"event": "PostToolUse", "tool_call_id": call.id})
        return result

    def _background_done(self, task):
        self.background_tasks.discard(task)
        if not task.cancelled():
            task.exception()  # Consume diagnostics; never silently overwrite the unknown ledger.

    @staticmethod
    def _interrupted_result(risk: str, timed_out: bool) -> ToolResult:
        return ToolResult("Tool timed out" if timed_out else "Tool was cancelled", True,
                          "timeout" if timed_out else "cancelled", "known" if risk == "read" else "unknown")

    @staticmethod
    def _exception_result(risk: str, error: Exception) -> ToolResult:
        # Exceptions after dispatch are not proof that an external action did not occur.
        return ToolResult(f"Tool infrastructure failure: {type(error).__name__}", True, "infrastructure",
                          "known" if risk == "read" else "unknown")
