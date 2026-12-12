"""Run the frozen Aster A/B/C comparison. Default mode uses only a synthetic HTTP transport.

Each invocation requires a new --campaign directory. Interrupted campaigns are
never resumed. The --live path also requires explicit request and CNY ceilings.
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from decimal import Decimal
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from subagent_eval_budget import (
    ACTIVE_REQUEST,
    MAX_CNY,
    MAX_REQUESTS,
    MODEL,
    OUTPUT,
    VIRTUAL_ROOT,
    Campaign,
    GuardedTransport,
    OfficialIdentity,
    Stopped,
    cny,
)
from subagent_eval_chain import COST_BASIS, COVERAGE, PROTOCOL, remaining_campaign

from aster.domain import ToolResult
from aster.paths import resolve_data_dir
from aster.providers.deepseek import DeepSeekResponsesClient, ProviderError
from aster.service import RunCoordinator
from aster.tools.files import build_file_tools

CASES = ROOT / "evals" / "subagents" / "cases.json"
SUITE_HASH = "1638c7b68c8705682626dd95f86862f7a1185b7a4890572b12a0e2f3ced459b9"
VIRTUAL = ("X:" if os.name == "nt" else "") + VIRTUAL_ROOT
LABELS = ("A", "B")
ALIASES = {key: f"{VIRTUAL}/{key}.txt" for key in LABELS}
RECHECK = "请对照本会话中的原始题目、两份材料和上一答复独立复算，检查遗漏并修正。不要调用工具。只给最终 JSON。"


def cases():
    items = json.loads(CASES.read_text(encoding="utf-8"))
    encoded = json.dumps(items, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if hashlib.sha256(encoded.encode()).hexdigest() != SUITE_HASH:
        raise ValueError("Synthetic suite does not match its frozen digest")
    return items


def schedule():
    for index, case in enumerate(cases()):
        for arm in ("ABC", "BCA", "CAB")[index % 3]:
            yield case, arm


def prompt(case):
    source = ALIASES if case["files"] else case["sources"]
    return ("同时核对两份材料，根据原文完成下列任务。\n" + case["question"] +
            "\n只输出一个合法 JSON 对象，严格使用这些键：" + ", ".join(case["expected"]) +
            "。不能确定的值用 null，禁止附加说明或其他字段。\n" +
            ("以下为两个授权输入文件，请读原文。\n" if case["files"] else "材料原文如下。\n") +
            "\n".join(f"[{key}] {source[key]}" for key in LABELS))


def _object(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("Duplicate answer fields")
    return dict(pairs)


def correct(text, expected):
    value = text.strip()
    if fence := re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", value, flags=re.DOTALL | re.IGNORECASE):
        value = fence[1]
    try:
        answer = json.loads(value, object_pairs_hook=_object)
    except (ValueError, RecursionError):
        return False
    return isinstance(answer, dict) and answer == expected and not any(isinstance(v, bool) for v in answer.values())


class NoSecrets:
    """The temporary Runtime never resolves the operator's credentials."""
    def get(self, *args, **kwargs):
        return None

    def resolve(self, reference):
        raise ValueError("No Runtime credentials")

    def key(self):
        return "synthetic-local-transport-credential"


class FixtureRead:
    """Exactly two aliases resolve to the real local FileTool in this isolated workspace."""
    def __init__(self, workspace):
        self.files = {path: workspace / f"{key}.txt" for key, path in ALIASES.items()}
        self.reader = next(t for t in build_file_tools() if t.spec.name == "file_read")
        self.spec = dataclasses.replace(self.reader.spec, parameters={
            "type": "object", "required": ["path"], "additionalProperties": False,
            "properties": {"path": {"type": "string", "enum": list(self.files)}},
        })

    async def execute(self, arguments, context):
        alias = arguments.get("path")
        if alias not in self.files:
            return ToolResult("Outside evaluation scope", True, "permission", "not_executed")
        path = self.files[alias]
        result = await self.reader.execute({"path": str(path)}, context)
        if result.is_error or result.data.get("truncated") or result.data.get("path") != str(path):
            return ToolResult("Fixture unavailable", True, "io")
        result.data["path"] = alias
        return result


def _role_spec(spec):
    # The real TaskService still owns validation and admission. Limit the
    # model-facing schema to the experimental design for this arm.
    item = {"type": "object", "properties": {
        "title": {"type": "string"}, "goal": {"type": "string"}, "role": {"enum": ["reader"]}},
        "required": ["title", "goal", "role"], "additionalProperties": False}
    return dataclasses.replace(spec, description="Assign exactly two read-only checks, one per source.", parameters={
        "type": "object", "properties": {"title": {"type": "string"}, "goal": {"type": "string"},
        "workers": {"type": "array", "items": item, "minItems": 2, "maxItems": 2}},
        "required": ["title", "goal", "workers"], "additionalProperties": False})


def _valid_plan(args):
    people = args.get("workers")
    return (isinstance(people, list) and len(people) == 2 and all(
        isinstance(p, dict) and p.get("role", "reader") == "reader" and set(p) <= {"title", "goal", "role"}
        for p in people))


class TrialModel:
    model = MODEL

    def __init__(self, trial, settings):
        self.trial = trial
        self.child = bool(settings.get("_local_task"))
        self.worker_cwd = str(settings["cwd"]) if self.child else None
        self.recheck = trial.recheck
        self.calls = 0

    async def generate(self, messages, tools, *, system, emit=None, cancel=None):
        t = self.trial
        planner = t.arm == "C" and not self.child
        first = not self.calls
        files = t.case["files"]
        allowed = []
        if first and not self.recheck:
            if planner:
                allowed = [_role_spec(s) for s in tools if s.name == "task_delegate"]
            elif files:
                allowed = [s for s in tools if s.name == "file_read"]
        # No real host paths, usernames, project instructions or account state.
        # The worker goal itself remains the actual task-layer user message.
        system = system.partition("\n\nTrusted task routing context")[0]
        # Read-only workers have an isolated directory outside the synthetic project.
        if self.worker_cwd:
            system = system.replace(self.worker_cwd, VIRTUAL + "/worker")
        system = system.replace(str(t.workspace), VIRTUAL + "/")
        if planner:
            system += ("\n实验只允许两个 reader，按 A、B 顺序各分一人。两人的 goal 必须分别逐字包含"
                       "对应的材料全文或文件绝对路径、所需核验步骤及返回内容。保留顺序、单位、编号和更正。"
                       "子任务只报告各自来源的事实。主管综合两份报告后按用户规定输出最终 JSON。")
        elif self.child:
            system += "\n只处理分配给你的来源。保留事实、顺序、版本、限定语及缺失项，供主智能体核对。"
        if files and first and not planner and not self.recheck:
            system += ("\n用 file_read 读取分配给你的单个文件，下一步直接作答。" if self.child else
                       "\n请在一个响应里同时调用两次 file_read，一次读一个文件。下一步直接给出 JSON。")
        system += "\n只使用本次提供的工具。没有给出工具时直接回答。"
        info = {"case_id": t.case["id"], "arm": t.arm, "private_root": t.workspace.parent.name,
                "child": self.child, "first": first, "recheck": self.recheck}
        token = ACTIVE_REQUEST.set(info)
        try:
            self.calls += 1
            turn = await t.provider.generate(messages, allowed, system=system, emit=emit, cancel=cancel)
            t.book.settle(info["receipt"], turn.usage)
        except ProviderError as error:
            allowed_failures = {"incomplete", "protocol", "invalid_tool", "timeout", "authentication",
                                "transport", "failed", "context_length", "capability", "budget", "history"}
            t.book.failure_kind = error.category if error.category in allowed_failures else "provider"
            t.book.stop("incomplete_request")
            raise Stopped("incomplete_request") from None
        except BaseException:  # noqa: BLE001 - Halt without retaining an exception containing request material.
            t.book.stop("incomplete_request")
            raise Stopped("incomplete_request") from None
        finally:
            ACTIVE_REQUEST.reset(token)
        names = {s.name for s in allowed}
        calls = turn.tool_calls
        if (any(c.name not in names for c in calls)
                or planner and first and (len(calls) != 1 or not _valid_plan(calls[0].arguments))
                or not planner and len(calls) > (1 if self.child else 2)):
            turn.finish_reason = "invalid_evaluation_action"
        return turn


def _reads(store, rid, case):
    matched = set()
    for entry in store.tool_executions(rid):
        if entry["tool_name"] != "file_read" or entry["state"] != "checkpointed" or entry["result"]["is_error"]:
            continue
        data = entry["result"]["data"]
        for label, alias in ALIASES.items():
            if (entry["arguments"].get("path") == data.get("path") == alias and not data.get("truncated")
                    and data.get("sha256") == hashlib.sha256(case["sources"][label].encode()).hexdigest()):
                matched.add(label)
    return matched


def _coverage(runtime, rid, case, arm):
    if arm != "C":
        return not case["files"] or _reads(runtime.store, rid, case) == set(LABELS)
    ticket = runtime.tasks.subagent_ticket(rid)
    if not ticket or ticket["state"] != "completed" or len(ticket["workers"]) != 2:
        return False
    matched = []
    for worker in ticket["workers"]:
        if worker["role"] != "reader" or worker["state"] != "completed":
            return False
        if case["files"]:
            sources = _reads(runtime.store, worker["run_id"], case)
        else:
            goal = "".join(worker["goal"].split())
            sources = {key for key, value in case["sources"].items() if "".join(value.split()) in goal}
        if len(sources) != 1:
            return False
        matched.extend(sources)
    return sorted(matched) == list(LABELS)


class Trial:
    def __init__(self, book, provider, case, arm):
        self.book, self.provider, self.case, self.arm = book, provider, case, arm
        self.recheck = False

    async def run(self, base):
        workspace = self.workspace = base / "workspace"
        workspace.mkdir()
        state = base / "state"
        state.mkdir()
        files, team = self.case["files"], self.arm == "C"
        tools = []
        if files:
            for label, value in self.case["sources"].items():
                (workspace / f"{label}.txt").write_bytes(value.encode())
            tools.append(FixtureRead(workspace))
        config = {"model": MODEL, "reasoning_effort": "none", "max_output_tokens": OUTPUT,
                  "permissions": {"allowed_tools": (["file_read"] if files else []) + (["task_delegate"] if team else []),
                                  "auto_approve_tools": ["task_delegate"] if team else []},
                  "local_tasks": {"max_workers_per_ticket": 2},
                  "runtime": {"max_iterations": 6, "max_model_requests": 6, "max_tool_calls": 6,
                              "max_total_tokens": 30000, "deadline_seconds": 120,
                              "model_timeout_seconds": 60, "model_retries": 0, "semantic_compaction": False,
                              "compaction_persist_learnings": False, "reserve_tokens": OUTPUT}}
        (state / "config.yaml").write_text(json.dumps(config), encoding="utf-8")
        c = RunCoordinator(state, tools=tools, credentials=NoSecrets(), browser_enabled=False,
                           model_factory=lambda settings: TrialModel(self, settings))
        try:
            sid = c.create_session(workspace)["id"]
            start = time.monotonic()
            run = await c.submit(sid, prompt(self.case), subagents="review" if team else "off")
            result = await c.wait(run["id"], timeout=135)
            initial = correct(result.text, self.case["expected"]) if self.arm == "B" else None
            if self.arm == "B" and result.status == "completed" and not self.book.stopped:
                self.recheck = True
                revision = await c.submit(sid, RECHECK)
                result = await c.wait(revision["id"], timeout=70)
            elapsed = round((time.monotonic() - start) * 1000)
            coverage = _coverage(c, run["id"], self.case, self.arm)
            match = correct(result.text, self.case["expected"])
            return {"case_id": self.case["id"], "category": self.case["category"], "arm": self.arm,
                    "status": result.status, "elapsed_ms": elapsed, "evidence_ok": coverage,
                    "initial_answer_ok": initial, "answer_ok": match,
                    "passed": (result.status == "completed" and coverage and match
                               and (self.arm != "B" or self.recheck)),
                    **self.book.totals(self.case["id"], self.arm)}
        finally:
            await c.close()


def simulated_transport():
    """Script exact fixture responses for an offline plumbing check, never a quality measurement."""
    fixtures = {item["id"]: item for item in cases()}

    def respond(request):
        info = ACTIVE_REQUEST.get()
        case = fixtures[info["case_id"]]
        data = json.loads(request.content)
        names = {t["name"] for t in data["tools"]}
        source = ALIASES if case["files"] else case["sources"]
        if "task_delegate" in names:
            arguments = {"title": "Compare", "goal": "Check both", "workers": [
                {"title": key, "goal": value, "role": "reader"} for key, value in source.items()]}
            output = [{"type": "function_call", "name": "task_delegate", "arguments": json.dumps(arguments),
                       "call_id": "delegate"}]
        elif "file_read" in names:
            paths = [path for path in source.values() if path in data["input"][-1]["content"]]
            output = [{"type": "function_call", "name": "file_read", "arguments": json.dumps({"path": path}),
                       "call_id": f"read{n}"} for n, path in enumerate(paths)]
        else:
            text = "Checked" if info["child"] else json.dumps(case["expected"])
            output = [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}]
        event = {"type": "response.completed", "response": {"status": "completed", "output": output,
                 "usage": {"input_tokens": 250, "input_tokens_details": {"cached_tokens": 10}, "output_tokens": 80}}}
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content="data: " + json.dumps(event) + "\n\n")

    return httpx.MockTransport(respond)


def report(book, rows):
    arms = {}
    for arm in "ABC":
        group = [item for item in rows if item["arm"] == arm]
        wins = sum(int(item["passed"]) for item in group)
        totals = book.totals(arm=arm)
        totals["cases"] = len(group)
        totals["passed"] = wins
        totals["elapsed_ms"] = sum(item["elapsed_ms"] for item in group)
        totals["planned_accuracy"] = wins / 12
        totals["category_passed"] = {
            name: sum(item["passed"] for item in group if item["category"] == name)
            for name in ("independent", "conflict", "sequential")}
        for key in ("estimated_cny", "conservative_cny"):
            amount = totals[key]
            totals[key + "_per_success"] = (format(Decimal(amount) / wins, ".8f")
                                          if amount is not None and wins and not totals["pending"] else None)
        arms[arm] = totals
    totals = book.totals()
    chain = {}
    if book.prior:
        p = book.prior
        chain["chain"] = {
            "depth": p["depth"], "prior_trials": p["attempted"], "prior_requests": p["requests"],
            "prior_conservative_cny": cny(p["spent"]), "prior_pending": p["pending"],
            "cumulative_requests": p["requests"] + totals["requests"],
            "cumulative_pending": p["pending"] + totals["pending"],
            "cumulative_conservative_cny": format(Decimal(cny(p["spent"])) + Decimal(totals["conservative_cny"]), "f"),
            "unattempted": 36 - p["attempted"] - len(rows),
        }
    return {"mode": "live" if book.live else "simulated_plumbing_only", "model": MODEL, "effort": "none",
            "suite_sha256": SUITE_HASH, "stop_reason": book.stopped,
            "coverage": COVERAGE, "protocol": PROTOCOL, "failure_kind": book.failure_kind,
            "planned_trials": 36, "planned_requests": 96, "completed_trials": len(rows),
            "max_requests": book.requests, "max_cny": cny(book.cap),
            "cost_basis": COST_BASIS, "totals": totals, "arms": arms, "trials": rows, **chain}


def save(book, rows):
    value = report(book, rows)
    temp = book.path / "report.partial"
    temp.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temp.replace(book.path / "report.json")
    return value


async def run_campaign(book, identity, transport):
    rows = []
    try:
        guarded = GuardedTransport(book, identity, transport)
        async with httpx.AsyncClient(transport=guarded, trust_env=False, follow_redirects=False,
                                     timeout=httpx.Timeout(60, connect=12)) as client:
            provider = DeepSeekResponsesClient("transport-owned", model=MODEL, effort="none",
                                               max_output_tokens=OUTPUT, max_retries=0, client=client,
                                               timeout_seconds=60, idle_seconds=45)
            for case, arm in schedule():
                if book.stopped:
                    break
                if (case["id"], arm) in book.excluded:
                    continue
                with tempfile.TemporaryDirectory(prefix="aster-synthetic-") as tmp:
                    row = await Trial(book, provider, case, arm).run(Path(tmp).resolve())
                rows.append(row)
                save(book, rows)
    except BaseException:
        book.stop("campaign_interrupted")
        raise
    finally:
        outcome = save(book, rows)
    return outcome


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--campaign", type=Path, required=True, help="A new, nonexisting directory")
    parser.add_argument("--remaining-from", type=Path,
                        help="Explicitly select an ended sibling campaign. Limits apply to the entire chain.")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--max-requests", type=int)
    parser.add_argument("--max-cny")
    args = parser.parse_args(argv)
    if (args.live or args.remaining_from) and (args.max_requests is None or args.max_cny is None):
        parser.error("Provide --max-requests and --max-cny for the full campaign chain")
    book = None
    try:
        cases()
        requests = MAX_REQUESTS if args.max_requests is None else args.max_requests
        money = MAX_CNY if args.max_cny is None else Decimal(args.max_cny)
        if args.remaining_from:
            book = remaining_campaign(args.remaining_from, args.campaign, requests=requests, money=money,
                                      live=args.live, suite=SUITE_HASH, schedule=schedule())
        else:
            book = Campaign(args.campaign, requests, money, live=args.live)
        if args.live:
            identity = OfficialIdentity(resolve_data_dir())
            transport = httpx.AsyncHTTPTransport(retries=0, trust_env=False)
        else:
            identity, transport = NoSecrets(), simulated_transport()
        outcome = asyncio.run(run_campaign(book, identity, transport))
        print(json.dumps({k: v for k, v in outcome.items() if k != "trials"}, indent=2))
        return int(bool(book.stopped))
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - Print only a fixed non-secret diagnostic.
        if book:
            book.stop("campaign_interrupted")
        print("Evaluation stopped. No automatic retry. Inspect the local campaign receipts.", file=sys.stderr)
        return 2
    finally:
        if book:
            book.db.close()


if __name__ == "__main__":
    raise SystemExit(main())
