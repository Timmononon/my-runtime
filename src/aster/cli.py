"""CLI and daemon entry points; all work is delegated to RunCoordinator."""
from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import sys
import warnings
from pathlib import Path

import httpx
import yaml

from aster.api import create_app, load_api_token
from aster.customization.credentials import CredentialStore
from aster.domain import to_dict
from aster.paths import resolve_data_dir
from aster.service import RunCoordinator
from aster.state.store import ACTIVE, TERMINAL
from aster.tasks.subagents import subagent_roles


def parser():
    root = argparse.ArgumentParser(prog="aster", description="Local Python agent runtime")
    root.add_argument("--data-dir", type=Path,
                      help="Runtime directory (ASTER_DATA_DIR, then ASTER_HOME, otherwise ~/.aster)")
    commands = root.add_subparsers(dest="command", required=True)
    doctor = commands.add_parser("doctor", help="Probe local dependencies without model requests")
    doctor.add_argument("--json", action="store_true")
    configure = commands.add_parser("configure", help="Store a DeepSeek key in the Runtime's credentials.yaml")
    configure.add_argument("--model", default="deepseek-flash")
    configure.add_argument("--skip-key", action="store_true", help="Update model only, without reading or writing a key")
    webhook = commands.add_parser("feishu-webhook", help="Configure a Feishu custom bot webhook")
    webhook_actions = webhook.add_subparsers(required=True)
    webhook_configure = webhook_actions.add_parser("configure", help="Store the webhook URL using hidden input")
    webhook_configure.add_argument("--group", required=True, help="Display name of the destination group")
    run = commands.add_parser("run", help="Run one request or start an interactive session")
    run.add_argument("prompt", nargs="?")
    run.add_argument("--session")
    run.add_argument("--agent", default="default")
    run.add_argument("--project")
    run.add_argument("--cwd", type=Path)
    run.add_argument("--request-id")
    run.add_argument("--command", dest="template_command", help="Expand a template from commands.yaml")
    run.add_argument("--command-arg", action="append", default=[], metavar="NAME=VALUE")
    run.add_argument("--json", action="store_true")
    run.add_argument("--no-stream", action="store_true")
    run.add_argument("--unattended", action="store_true")
    run.add_argument("--sandbox", dest="sandbox_mode", choices=("read-only", "workspace-write"),
                     help="Limit every turn in this invocation to this mode or stricter, with command networking off.")
    run.add_argument("--subagents", choices=("review", "work", "auto"),
                     help="First turn only. Auto can answer directly or delegate. Review is read-only. "
                          "Auto and work allow execution roles under the existing permissions and sandbox.")
    run.add_argument("--edit-plan", action="store_true", help="Require review even for preauthorized delegation")
    run.add_argument("--verify", action="store_true", help="Add a separate reader to check completed assignments")
    run.add_argument("--workspace-strategy", choices=("shared", "isolated"),
                     help="Run writable subagents in the project or independent copies reviewed in the workbench")
    run.add_argument("--profile", action="append", default=[], metavar="ID", help="Offer a selected subagent profile")
    run.add_argument("--share-attachment", action="append", default=[], metavar="ID",
                     help="Allow sharing this turn's --attachment ID with an assigned subagent")
    run.add_argument("--followup", nargs=2, metavar=("RUN_ID", "WORKER_ID"),
                     help="Ask one new subagent to follow up on a settled assignment")
    run.add_argument("--attachment", action="append", default=[], metavar="ID", help="Use a registered session attachment")
    run.add_argument("--attach", action="append", default=[], type=Path, metavar="PATH", help="Register a file inside the session workspace")
    recover = commands.add_parser("recover")
    recover.add_argument("run_id")
    recover.add_argument("--allow-configuration-change", action="store_true")
    recover.add_argument("--json", action="store_true")
    reconcile = commands.add_parser("reconcile")
    reconcile.add_argument("execution_id")
    reconcile.add_argument("--content", required=True)
    reconcile.add_argument("--evidence", required=True)
    sessions = commands.add_parser("sessions")
    sessions.add_argument("--json", action="store_true")
    sessions.add_argument("--include-side-chats", action="store_true")
    session = commands.add_parser("session", help="Create append-only branches or close a temporary side chat")
    actions = session.add_subparsers(dest="session_action", required=True)
    for action in ("fork", "side-chat"):
        branch = actions.add_parser(action)
        branch.add_argument("session_id")
        branch.add_argument("--through", type=int, dest="message_index")
        branch.add_argument("--agent", dest="agent_id")
        branch.add_argument("--title")
    actions.add_parser("close").add_argument("session_id")
    mailbox = commands.add_parser("messages", help="Inspect a session mailbox")
    mailbox.add_argument("session_id")
    mailbox.add_argument("--all", action="store_true", dest="include_terminal")
    message = commands.add_parser("message", help="Queue new instructions for a running session")
    message.add_argument("session_id")
    message.add_argument("text")
    message.add_argument("--steer", action="store_true")
    message.add_argument("--attachment", action="append", default=[])
    retract = commands.add_parser("message-retract")
    retract.add_argument("session_id")
    retract.add_argument("message_id")
    commands.add_parser("performance", help="Inspect phases, timings and execution batches").add_argument("run_id")
    daemon = commands.add_parser("daemon")
    daemon_commands = daemon.add_subparsers(dest="action", required=True)
    for name in ("serve", "start"):
        sub = daemon_commands.add_parser(name)
        sub.add_argument("--host", default="127.0.0.1", choices=["127.0.0.1", "localhost", "::1"])
        sub.add_argument("--port", type=int, default=8765)
    daemon_commands.add_parser("stop")
    daemon_commands.add_parser("status")
    backup = commands.add_parser("backup")
    backup.add_argument("destination", type=Path)
    backup.add_argument("--database-only", action="store_true")
    restore = commands.add_parser("restore")
    restore.add_argument("source", type=Path)
    restore.add_argument("--destination", type=Path, required=True, help="New empty data directory for a bundle")
    auto = commands.add_parser("autostart")
    auto.add_argument("action", choices=["install", "remove"])
    auto.add_argument("--dry-run", action="store_true")
    commands.add_parser("mcp", help="Expose governed tools over MCP stdio")
    artifacts = commands.add_parser("artifacts")
    artifact_commands = artifacts.add_subparsers(dest="artifact_action", required=True)
    prune = artifact_commands.add_parser("prune")
    prune.add_argument("--older-than-days", type=float, default=14)
    prune.add_argument("--apply", action="store_true")
    from aster.customization.cli import add_parsers
    add_parsers(commands)
    from aster.evaluation.cli import add_parsers as add_evaluation_parsers
    add_evaluation_parsers(commands)
    return root


def _print(value):
    print(json.dumps(to_dict(value), ensure_ascii=False, indent=2))


async def _prompt(text):
    print(text, end="", file=sys.stderr, flush=True)
    return await asyncio.to_thread(input, "")


class ConsoleSink:
    def __init__(self, *, approve, answer, stream=True, unattended=False):
        self.approve, self.answer = approve, answer
        self.stream, self.unattended = stream, unattended
        self.seen = set()
        self.streamed = False

    async def __call__(self, kind, payload):
        if kind == "model.text.delta" and self.stream:
            print(payload.get("text", ""), end="", flush=True)
            self.streamed = True
        if kind in {"approval.waiting", "approval.requested"}:
            request_id = payload["request_id"]
            if request_id in self.seen:
                return
            self.seen.add(request_id)
            allow = False
            if not self.unattended:
                sandbox = payload.get("sandbox")
                if (isinstance(sandbox, dict)
                        and sandbox.get("mode") in ("read-only", "workspace-write", "danger-full-access")
                        and type(sandbox.get("network_access")) is bool):
                    network = "enabled" if sandbox["network_access"] else "disabled"
                    print(f"Command sandbox {sandbox['mode']} · command networking {network}", file=sys.stderr)
                print("\nApproval:", payload.get("tool_name"), json.dumps(payload.get("arguments", {}), ensure_ascii=False), file=sys.stderr)
                allow = (await _prompt("Allow this call? [y/N] ")).strip().lower() == "y"
            result = self.approve(request_id, allow)
            if asyncio.iscoroutine(result):
                await result
        if kind in {"question.waiting", "question.requested"}:
            request_id = payload["request_id"]
            if request_id in self.seen:
                return
            self.seen.add(request_id)
            text = "" if self.unattended else await _prompt("\n" + str(payload.get("question", payload)) + "\n> ")
            result = self.answer(request_id, text)
            if asyncio.iscoroutine(result):
                await result


class SensitivePrompt(RuntimeError):
    """The terminal cannot safely display a full request for review."""


def _subagent_flags(args):
    values = {k: v for k, v in {"edit_plan": args.edit_plan, "verify": args.verify,
                                 "profiles": args.profile, "share_attachments": args.share_attachment}.items() if v}
    if strategy := getattr(args, "workspace_strategy", None):
        if args.subagents not in ("auto", "work"):
            raise ValueError("--workspace-strategy requires --subagents auto or work")
        values["workspace_strategy"] = strategy
    if args.followup:
        values["followup"] = {"run_id": args.followup[0], "worker_id": args.followup[1]}
    if values and not args.subagents:
        raise ValueError("Select --subagents when using subagent options")
    if not set(args.share_attachment) <= set(args.attachment):
        raise ValueError("Use --attachment for each --share-attachment on this turn")
    if args.followup and (not args.session or args.subagents == "auto"):
        raise ValueError("--followup requires --session with --subagents review or work")
    return {"subagent_options": values} if values else {}


def _bound_requests(run):
    """Read only live human prompts bound to this parent or its exact child runs."""
    if run["status"] in TERMINAL:
        return
    parent = (run["session_id"], run["id"])
    for item in run.get("pending_requests", []):
        if (item["state"] == "pending" and (item["session_id"], item["run_id"]) == parent
                and item["kind"] in {"approval", "question"}):
            yield (*parent, item["id"]), item["kind"], item["payload"]
    ticket = run.get("subagent_ticket")
    if (not ticket or (ticket["source_session_id"], ticket["parent_run_id"]) != parent
            or ticket["state"] in TERMINAL):
        return
    for worker in ticket["workers"]:
        if (not worker["run_id"] or worker["state"] != "waiting"
                or worker["role"] not in subagent_roles(run["subagents"])):
            continue
        for item in worker["pending_requests"]:
            if item["kind"] in {"approval", "question"} and item["state"] == "pending":
                key = (*parent, ticket["id"], worker["id"], worker["session_id"], worker["run_id"], item["id"])
                yield key, item["kind"], item["payload"]


async def _wait_supervised(fetch, sink, sid, rid, mode, *, edit=None):
    """Prompt serially. A terminal or superseded approval cannot be answered from a stale terminal."""
    from aster.memory.auto_capture import contains_sensitive_text

    async def current():
        run = await fetch(rid)
        if (run["id"], run["session_id"], run.get("subagents")) != (rid, sid, mode):
            raise RuntimeError("The Runtime returned a different supervising run or mode")
        return run

    while True:
        run = await current()
        if run["status"] in TERMINAL:
            return {"session_id": sid, "run_id": rid, "status": run["status"],
                    "text": run["answer"], "error": run["error"]}
        pending = next((item for item in _bound_requests(run) if item[0][-1] not in sink.seen), None)
        if pending is None:
            await asyncio.sleep(0.15)
            continue
        key, kind, payload = pending
        request_id = key[-1]
        if contains_sensitive_text(json.dumps(payload, ensure_ascii=False)):
            raise SensitivePrompt("Sensitive request withheld. Cancellation requested.")
        if len(key) > 3:
            print(f"Subagent {key[3]}", file=sys.stderr)

        async def resolve(identity, value, original=pending):
            if identity != original[0][-1] or original not in _bound_requests(await current()):
                return
            callback = sink.approve if original[1] == "approval" else sink.answer
            result = callback(identity, value)
            if asyncio.iscoroutine(result):
                await result

        sink.seen.add(request_id)
        if (edit and kind == "approval" and payload.get("editable") is True
                and payload.get("tool_name") == "task_delegate" and len(key) == 3):
            limit = 4
            if "remaining_workers" in payload:
                available = payload["remaining_workers"]
                reserved = int(payload.get("verify") is True)
                if type(available) is not int or available <= reserved:
                    print("No assignment slots remain for this batch.", file=sys.stderr)
                    await resolve(request_id, False)
                    continue
                limit = min(limit, available - reserved)
                batch = payload.get("batch")
                label = f"Batch {batch}. " if type(batch) is int and batch > 0 else ""
                print(f"{label}Up to {limit} assignments in this batch."
                      + (" One additional slot is reserved for verification." if reserved else ""), file=sys.stderr)
            print("Approval: task_delegate", json.dumps(payload["arguments"], ensure_ascii=False), file=sys.stderr)
            reply = (await _prompt("Approve [y], edit [e], or deny [N]? ")).strip().lower()
            if reply != "e":
                await resolve(request_id, reply == "y")
                continue
            while True:
                text = await _prompt("Revised plan (one line of JSON, blank to deny): ")
                if not text:
                    await resolve(request_id, False)
                    break
                try:
                    plan = json.loads(text)
                except ValueError:
                    print("Enter a JSON object.", file=sys.stderr)
                    continue
                if not isinstance(plan, dict) or contains_sensitive_text(json.dumps(plan, ensure_ascii=False)):
                    print("Provide a plan without sensitive data.", file=sys.stderr)
                    continue
                if not isinstance(plan.get("workers"), list) or not 1 <= len(plan["workers"]) <= limit:
                    print(f"Provide between 1 and {limit} assignments in this batch.", file=sys.stderr)
                    continue
                print(json.dumps(plan, ensure_ascii=False), file=sys.stderr)
                if (await _prompt("Approve this exact plan? [y/N] ")).strip().lower() != "y":
                    await resolve(request_id, False)
                    break
                if pending in _bound_requests(await current()):
                    try:
                        submitted = edit(request_id, plan)
                        if asyncio.iscoroutine(submitted):
                            await submitted
                    except (RuntimeError, ValueError):
                        if pending in _bound_requests(await current()):
                            print("Plan not accepted. Check its fields and role limits.", file=sys.stderr)
                            continue
                        raise
                break
            continue
        prompt = ConsoleSink(approve=resolve, answer=resolve, stream=False)
        await prompt(kind + ".waiting", {**payload, "request_id": request_id})


def _show_outcome(result, sink, *, json_output=False):
    value = to_dict(result)
    if json_output:
        _print(value)
    else:
        if sink.streamed:
            print()
        elif value.get("text"):
            print(value["text"])
        if value["status"] != "completed":
            print(f"[{value['status']}] {value.get('error') or ''}", file=sys.stderr)
        print(f"Session: {value['session_id']}  Run: {value['run_id']}", file=sys.stderr)
    return 0 if value["status"] == "completed" else 2


async def _local_work(args, coordinator):
    from aster.customization.cli import handle_command
    extension = await handle_command(args, coordinator)
    if extension is not None:
        return extension
    if args.command == "sessions":
        _print({"sessions": coordinator.store.list_sessions(include_side_chats=args.include_side_chats)})
        return 0
    if args.command == "session":
        if args.session_action == "close":
            coordinator.close_side_chat(args.session_id)
            _print({"session_id": args.session_id, "closed": True})
        else:
            _print(coordinator.branch(args.session_id, message_index=args.message_index, agent_id=args.agent_id,
                                       title=args.title, side_chat=args.session_action == "side-chat"))
        return 0
    if args.command == "messages":
        _print({"messages": coordinator.store.list_mailbox(args.session_id, include_terminal=args.include_terminal)})
        return 0
    if args.command == "message":
        _print({"message_id": coordinator.inject(args.session_id, args.text, attachments=args.attachment, steer=args.steer)})
        return 0
    if args.command == "message-retract":
        _print({"retracted": coordinator.store.retract_message(args.session_id, args.message_id)})
        return 0
    if args.command == "performance":
        from aster.engine.telemetry import performance
        _print(performance(coordinator.store, args.run_id, data_dir=coordinator.data_dir))
        return 0
    if args.command == "reconcile":
        from aster.domain import ToolResult
        coordinator.store.reconcile_tool(args.execution_id, ToolResult(args.content), evidence=args.evidence)
        _print({"status": "reconciled", "execution_id": args.execution_id})
        return 0
    sink = ConsoleSink(approve=coordinator.approvals.resolve, answer=coordinator.questions.resolve,
                       stream=not getattr(args, "json", False) and not getattr(args, "no_stream", False),
                       unattended=getattr(args, "unattended", False))
    if args.command == "recover":
        result = await coordinator.recover(args.run_id, emit=sink,
                                           allow_configuration_change=args.allow_configuration_change)
        return _show_outcome(result, sink, json_output=args.json)
    options = _subagent_flags(args)
    sid = args.session or coordinator.create_session(args.cwd or Path.cwd(), agent_id=args.agent, project_id=args.project)["id"]
    if (args.subagents or args.sandbox_mode) and args.session:
        previous = coordinator.store.list_runs(sid, statuses=(*ACTIVE, "queued"))
        queued = coordinator.store.run_request(previous[0]["id"]) if len(previous) == 1 else {}
        if previous and not (len(previous) == 1 and previous[0]["status"] == "queued" and args.request_id
                             and previous[0]["request_id"] == args.request_id
                             and queued.get("subagents") == args.subagents
                             and queued.get("requested_subagent_options", {}) == options.get("subagent_options", {})
                             and queued.get("sandbox_mode") == args.sandbox_mode):
            raise RuntimeError("Resolve the existing active or queued request in this session before starting a scoped run")
    attachment_ids = list(args.attachment)
    for path in args.attach:
        attachment_ids.append(coordinator.attachments.register_path(sid, path)["attachment_id"])
    interactive = args.prompt is None and args.template_command is None
    mode, request_id = args.subagents, args.request_id
    while True:
        text = await _prompt("aster> ") if interactive else args.prompt or args.template_command
        if interactive and text.strip() in {"/exit", "/quit"}:
            return 0
        if not text.strip():
            if interactive:
                continue
            raise ValueError("Prompt is empty")
        run = await coordinator.submit(sid, text, request_id=request_id, unattended=args.unattended,
                                        command=args.template_command, command_args=_command_args(args.command_arg),
                                        attachments=attachment_ids, **({"subagents": mode, **options} if mode else {}),
                                        **({"sandbox_mode": args.sandbox_mode} if args.sandbox_mode else {}))
        attachment_ids = []
        try:
            if mode:
                from aster.api.app import _subagent_progress

                async def fetch(rid, requested_mode=mode):
                    parent = coordinator.store.get_run(rid)
                    return {**parent, "subagents": coordinator.store.run_request(rid).get("subagents"),
                            "pending_requests": coordinator.store.pending_requests(rid),
                            "subagent_ticket": _subagent_progress(coordinator, parent, requested_mode)}

                result = await _wait_supervised(fetch, sink, sid, run["id"], mode,
                                                edit=coordinator.approvals.approve_plan)
            else:
                coordinator.add_sink(run["id"], sink)
                result = await coordinator.wait(run["id"])
        except (asyncio.CancelledError, EOFError, SensitivePrompt):
            coordinator.cancel(run["id"])
            await coordinator.wait(run["id"])
            raise
        mode, request_id = None, None
        code = _show_outcome(result, sink, json_output=args.json)
        sink.streamed = False
        if not interactive:
            return code


async def _remote_work(args, status):
    host = status["host"]
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("Daemon address must be loopback")
    mode = getattr(args, "subagents", None)
    sandbox = {"sandbox_mode": args.sandbox_mode} if getattr(args, "sandbox_mode", None) else {}
    host = f"[{host}]" if ":" in host else host
    url = f"http://{host}:{status['port']}"
    async with httpx.AsyncClient(base_url=url, headers={"Authorization": "Bearer " + load_api_token(args.data_dir)}, timeout=None, trust_env=False) as client:
        async def request(method, path, **kwargs):
            response = await client.request(method, path, **kwargs)
            if response.is_error:
                if sandbox:
                    raise RuntimeError(f"Local sandbox request failed ({response.status_code})")
                if mode:
                    raise RuntimeError(f"Local subagent request failed ({response.status_code})")
                raise RuntimeError(f"Local API {response.status_code}: {response.text}")
            return response.json()

        if args.command == "skills":
            if args.skill_action == "list":
                _print(await request("GET", "/customization/skills"))
                return 0
            sid = getattr(args, "session", None) or (await request("POST", "/sessions", json={}))['id']
            if args.skill_action == "preview":
                source = args.source if args.source.startswith("bundled:") else str(Path(args.source).resolve())
                arguments = {"source": source}
            else:
                key = "plan_id" if args.skill_action == "install" else "name"
                arguments = {key: getattr(args, key), "expected_digest": args.digest}
            value = await request("POST", f"/customization/sessions/{sid}/skill_package_{args.skill_action}",
                                  json={"arguments": arguments, "approved": args.skill_action != "preview"})
            _print(value)
            return 2 if value.get("is_error") else 0
        if args.command == "memory":
            arguments = json.loads(args.arguments)
            if not isinstance(arguments, dict):
                raise ValueError("Memory arguments must be a JSON object")
            value = await request("POST", f"/customization/sessions/{args.session}/memory_{args.memory_action}",
                                  json={"arguments": arguments, "approved": args.memory_action not in {"recall", "history"}})
            _print(value)
            return 2 if value.get("is_error") else 0

        if args.command == "sessions":
            _print(await request("GET", "/sessions", params={"include_side_chats": args.include_side_chats}))
            return 0
        if args.command == "session":
            body = {} if args.session_action == "close" else {"message_index": args.message_index, "agent_id": args.agent_id, "title": args.title}
            _print(await request("POST", f"/sessions/{args.session_id}/{args.session_action}", json=body))
            return 0
        if args.command == "messages":
            _print(await request("GET", f"/sessions/{args.session_id}/mailbox", params={"include_terminal": args.include_terminal}))
            return 0
        if args.command == "message":
            _print(await request("POST", f"/sessions/{args.session_id}/messages", json={"text": args.text, "steer": args.steer, "attachments": args.attachment}))
            return 0
        if args.command == "message-retract":
            _print(await request("DELETE", f"/sessions/{args.session_id}/mailbox/{args.message_id}"))
            return 0
        if args.command == "performance":
            _print(await request("GET", f"/runs/{args.run_id}/performance"))
            return 0
        if args.command == "reconcile":
            _print(await request("POST", f"/executions/{args.execution_id}/reconcile", json={"content": args.content, "evidence": args.evidence}))
            return 0
        sink = ConsoleSink(approve=lambda rid, allow: request("POST", f"/approvals/{rid}/decision", json={"approved": allow}),
                           answer=lambda rid, answer: request("POST", f"/questions/{rid}/answer", json={"answer": answer}),
                           stream=not getattr(args, "json", False) and not getattr(args, "no_stream", False),
                           unattended=getattr(args, "unattended", False))
        recovery = None
        if args.command == "recover":
            run_id = args.run_id
            # A supervised recovery can only summarize an already settled batch.
            # Historical approval events and model deltas are not live requests.
            if (await request("GET", f"/runs/{run_id}")).get("subagents"):
                try:
                    result = await request("POST", f"/runs/{run_id}/recover",
                                           json={"allow_configuration_change": args.allow_configuration_change})
                except asyncio.CancelledError:
                    await request("POST", f"/runs/{run_id}/cancel")
                    raise
                return _show_outcome(result, sink, json_output=args.json)
            recovery = asyncio.create_task(request("POST", f"/runs/{run_id}/recover", json={"allow_configuration_change": args.allow_configuration_change}))
            cursor = 0
        else:
            options = _subagent_flags(args)
            if mode or sandbox:
                reply = await request("GET", "/capabilities")
                capabilities = reply.get("capabilities") if isinstance(reply, dict) else None
                if sandbox and (not isinstance(capabilities, list) or "command_sandbox_v1" not in capabilities):
                    raise RuntimeError("The running daemon does not support --sandbox. Update it before submitting.")
                if mode and (not isinstance(capabilities, list) or "subagents_v1" not in capabilities):
                    raise RuntimeError("The running daemon does not support subagents")
                if (options or mode == "auto") and not {"subagent_workflows_v2", "subagent_workflows_v3"}.intersection(capabilities):
                    raise RuntimeError("The running daemon does not support advanced subagent options")
                if getattr(args, "workspace_strategy", None) and not {
                        "isolated_workspaces_v1", "workspace_changes_v1"}.issubset(capabilities):
                    raise RuntimeError("The running daemon does not support --workspace-strategy. Update it first.")
            sid = args.session or (await request("POST", "/sessions", json={"cwd": str(args.cwd or Path.cwd()),
                      "agent_id": args.agent, "project_id": args.project}))["id"]
            attachment_ids = list(args.attachment)
            for path in args.attach:
                attachment_ids.append((await request("POST", f"/sessions/{sid}/attachments/from-path", json={"path": str(path)}))["attachment_id"])
            text = args.prompt or args.template_command or await _prompt("aster> ")
            if args.prompt is None and args.template_command is None and text.strip() in {"/quit", "/exit"}:
                return 0
            run_id = (await request("POST", f"/sessions/{sid}/runs", json={"text": text, "request_id": args.request_id,
                          "unattended": args.unattended, "command": args.template_command,
                          "command_args": _command_args(args.command_arg), "attachments": attachment_ids,
                          **sandbox, **({"subagents": mode, **options} if mode else {})}))["id"]
            cursor = 0
        try:
            while True:
                if mode:
                    result = await _wait_supervised(
                        lambda rid: request("GET", f"/runs/{rid}"), sink, sid, run_id, mode,
                        edit=lambda pid, plan: request("POST", f"/approvals/{pid}/decision",
                                                       json={"approved": True, "subagent_plan": plan}),
                    )
                    mode = None
                else:
                    response = await client.get(f"/runs/{run_id}/events", params={"after": cursor, "follow": "false"})
                    response.raise_for_status()
                    for line in response.text.splitlines():
                        if line.startswith("data: "):
                            event = json.loads(line[6:])
                            cursor = event["event_id"]
                            await sink(event["type"], event["payload"])
                    run = await request("GET", f"/runs/{run_id}")
                    if run["status"] not in TERMINAL or (recovery and not recovery.done()):
                        await asyncio.sleep(0.15)
                        continue
                    result = await recovery if recovery else {
                        "session_id": run["session_id"], "run_id": run_id, "status": run["status"],
                        "text": run["answer"], "error": run["error"]}
                code = _show_outcome(result, sink, json_output=args.json)
                if recovery is not None or args.prompt is not None or args.template_command is not None:
                    return code
                text = await _prompt("aster> ")
                if text.strip() in {"/quit", "/exit"}:
                    return 0
                run_id = (await request("POST", f"/sessions/{sid}/runs", json={"text": text,
                                                   "unattended": args.unattended, **sandbox}))["id"]
                cursor, sink.streamed = 0, False
        except (asyncio.CancelledError, EOFError, SensitivePrompt):
            await request("POST", f"/runs/{run_id}/cancel")
            raise


async def _serve(args):
    import uvicorn

    from aster.maintenance import ServiceLease
    with ServiceLease(args.data_dir, host=args.host, port=args.port) as lease:
        coordinator = RunCoordinator(args.data_dir, instance_id=lease.instance_id)
        app = create_app(coordinator, allowed_origins={f"http://127.0.0.1:{args.port}", f"http://localhost:{args.port}", f"http://[::1]:{args.port}"})
        # Disconnected browser/SSE transports can stall Windows wait_closed.
        # Bound only HTTP draining; Uvicorn Config is the host override point.
        # Coordinator's existing tool cancellation/resource cleanup still runs.
        server = uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port, loop="asyncio", access_log=False,
                                               proxy_headers=False, timeout_graceful_shutdown=5, log_level="warning"))

        async def stop_monitor():
            while not server.should_exit:
                if lease.stop_requested():
                    server.should_exit = True
                    return
                await asyncio.sleep(0.2)

        monitor = asyncio.create_task(stop_monitor())
        try:
            await server.serve()
        finally:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
            if not coordinator._closed:
                await coordinator.close()
    return 0


async def _foreground(args):
    from aster.maintenance import ServiceLease, service_status
    status = service_status(args.data_dir)
    if status["running"] and status.get("kind") == "daemon":
        return await _remote_work(args, status)
    with ServiceLease(args.data_dir, host=None, port=None):
        coordinator = RunCoordinator(args.data_dir)
        try:
            if getattr(args, "subagents", None) or getattr(args, "sandbox_mode", None):
                coordinator.prepare_foreground_supervision()
            elif args.command != "performance":
                await coordinator.start()
            return await _local_work(args, coordinator)
        finally:
            await coordinator.close()


async def _mcp(args):
    from aster.maintenance import ServiceLease
    from aster.mcp.server import create_mcp_server, serve_stdio
    from aster.tools.registry import Registry
    with ServiceLease(args.data_dir, host=None, port=None):
        coordinator = RunCoordinator(args.data_dir)
        try:
            server = create_mcp_server(Registry(coordinator.base_tools), coordinator.execute_tool)
            await serve_stdio(server)
        finally:
            await coordinator.close()
    return 0


def _configure_key(data_dir, key):
    """Use the same binding as Web settings; never write a second legacy key."""
    from aster.maintenance import ServiceLease, service_status
    from aster.providers.profiles import ProviderProfiles
    from aster.state import Store

    status = service_status(data_dir)
    if status.get("running") and status.get("kind") == "daemon":
        host = status.get("host", "127.0.0.1")
        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("Daemon address must be loopback")
        address = "[::1]" if host == "::1" else host
        with httpx.Client(base_url=f"http://{address}:{int(status['port'])}", timeout=20, trust_env=False,
                          follow_redirects=False) as client:
            health = client.get("/health")
            health.raise_for_status()
            if health.json().get("instance_id") != status.get("instance_id"):
                raise ValueError("Daemon identity does not match the data directory")
            headers = {"Authorization": "Bearer " + load_api_token(data_dir)}
            response = client.get("/providers", headers=headers)
            response.raise_for_status()
            profile = next(row for row in response.json()["providers"] if row["id"] == "deepseek")
            response = client.patch("/providers/deepseek", headers=headers,
                                    json={"expected_revision": profile["revision"], "api_key": key})
            response.raise_for_status()
    else:
        with ServiceLease(data_dir, host=None, port=None):
            store = Store(Path(data_dir) / "runtime.db")
            try:
                profiles = ProviderProfiles(store, CredentialStore(data_dir=data_dir))
                profiles.update("deepseek", expected_revision=profiles.get("deepseek")["revision"], api_key=key)
            finally:
                store.close()


def main(argv=None):
    args = parser().parse_args(argv)
    from aster import maintenance
    try:
        args.data_dir = resolve_data_dir(args.data_dir)
        if args.command == "evaluate":
            from aster.evaluation.cli import handle_command as evaluate
            return asyncio.run(evaluate(args))
        if args.command == "run" and args.template_command and args.prompt is not None:
            raise ValueError("A positional prompt and --command are mutually exclusive")
        if args.command == "run" and args.subagents and args.unattended:
            raise ValueError("--subagents requires an attended run and cannot be combined with --unattended")
        if args.command == "run":
            _subagent_flags(args)
        if args.command == "doctor":
            _print(maintenance.doctor(args.data_dir))
            return 0
        if args.command == "feishu-webhook":
            from aster.tools.feishu_webhook import configure_feishu_webhook

            terminal_required = "Enter the Feishu webhook URL in a terminal with hidden input"
            # Windows also reports its seekable NUL device as a TTY.
            if (sys.stdin is None or not sys.stdin.isatty()
                    or (sys.platform == "win32" and sys.stdin.seekable())):
                raise ValueError(terminal_required)
            try:
                with warnings.catch_warnings(action="error", category=getpass.GetPassWarning):
                    url = getpass.getpass("Feishu webhook URL: ")
            except (EOFError, getpass.GetPassWarning):
                raise ValueError(terminal_required) from None
            configure_feishu_webhook(args.data_dir, args.group, url)
            print("Feishu webhook saved. Restart Aster to load it.")
            return 0
        if args.command == "configure":
            from aster.platform.filesystem import atomic_write
            args.data_dir.mkdir(parents=True, exist_ok=True)
            config_path = args.data_dir / "config.yaml"
            settings = yaml.safe_load(config_path.read_text(encoding="utf-8")) if config_path.exists() else {}
            settings = settings or {}
            if not args.skip_key:
                key = getpass.getpass("DeepSeek API key (saved in credentials.yaml): ").strip()
                _configure_key(args.data_dir, key)
            settings["model"] = args.model
            atomic_write(config_path, yaml.safe_dump(settings, allow_unicode=True, sort_keys=False).encode())
            print("Configuration saved. Credentials are not written to config.yaml; API keys use credentials.yaml.")
            return 0
        if args.command == "daemon":
            if args.action == "serve":
                return asyncio.run(_serve(args))
            if args.action == "start":
                argv = [sys.executable, "-m", "aster", "--data-dir", str(args.data_dir), "daemon", "serve", "--host", args.host, "--port", str(args.port)]
                _print(maintenance.start_service(args.data_dir, argv, host=args.host, port=args.port))
            elif args.action == "stop":
                _print(maintenance.stop_service(args.data_dir))
            else:
                _print(maintenance.service_status(args.data_dir))
            return 0
        if args.command == "backup":
            fn = maintenance.backup_database if args.database_only else maintenance.backup_bundle
            _print({"backup": str(fn(args.data_dir, args.destination))})
            return 0
        if args.command == "restore":
            _print(maintenance.restore_bundle(args.source, args.destination))
            return 0
        if args.command == "autostart":
            if args.action == "install":
                argv = [sys.executable, "-m", "aster", "--data-dir", str(args.data_dir), "daemon", "serve"]
                _print(maintenance.install_autostart(args.data_dir, argv, dry_run=args.dry_run))
            else:
                _print(maintenance.remove_autostart(args.data_dir, dry_run=args.dry_run))
            return 0
        if args.command == "artifacts":
            if args.older_than_days < 0:
                raise ValueError("--older-than-days must be non-negative")
            _print(maintenance.prune_orphan_artifacts(args.data_dir, min_age_seconds=args.older_than_days * 86400,
                                                     dry_run=not args.apply))
            return 0
        if args.command == "mcp":
            return asyncio.run(_mcp(args))
        return asyncio.run(_foreground(args))
    except KeyboardInterrupt:
        print("Cancelled.", file=sys.stderr)
        return 130
    except (RuntimeError, ValueError, OSError, EOFError, httpx.HTTPError) as error:
        print(f"aster: {error}", file=sys.stderr)
        return 2


def _command_args(values):
    result = {}
    for value in values:
        name, separator, text = value.partition("=")
        if not separator or not name:
            raise ValueError("--command-arg must be NAME=VALUE")
        if name in result:
            raise ValueError("Duplicate command argument: " + name)
        result[name] = text
    return result
