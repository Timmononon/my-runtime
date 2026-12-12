"""Offline projections and human actions scoped to a single supervised assignment."""
from __future__ import annotations

import re
import time

from aster.engine.telemetry import participant_stats, wall_seconds, worker_usage
from aster.platform.filesystem import digest
from aster.state.store import TERMINAL, StateError
from aster.tasks.evidence import safe_text

_GAP = {"permission": "权限不足", "io": "未能读取", "validation": "参数或版本校验未通过",
        "unverified_reference": "引用未在回执中核实", "empty_read": "未读到指定内容",
        "missing": "缺少必需回执", "truncated": "读取或摘录已截断", "withheld": "敏感内容已隐藏",
        "process": "命令未成功完成", "timeout": "操作超时", "sandbox": "沙箱拒绝操作"}
_ACTIVITY_LIMIT = 24


def _recent_activity(store, session_id, run_id):
    """Read a short indexed tail, never entire transcripts, tool payloads or streaming deltas."""
    with store._lock:
        rows = store.connection.execute("""
            SELECT e.event_id,e.created_at,e.type,r.status,t.tool_name,
                   CASE WHEN e.type IN ('tool.finished','model.finished')
                        THEN json_extract(e.payload_json,'$.outcome') END AS outcome,
                   CASE WHEN e.type IN ('tool.finished','model.finished')
                         AND json_type(e.payload_json,'$.duration_ms') IN ('integer','real')
                        THEN json_extract(e.payload_json,'$.duration_ms') END AS duration_ms,
                   CASE WHEN e.type='tool.finished' THEN json_type(e.payload_json,'$.is_error') END AS is_error
            FROM events e JOIN runs r ON r.id=e.run_id AND r.session_id=e.session_id
            LEFT JOIN tool_executions t ON e.type IN ('tool.started','tool.finished')
                AND t.run_id=e.run_id AND t.session_id=e.session_id
                AND t.tool_call_id=json_extract(e.payload_json,'$.tool_call_id')
                AND t.tool_name=json_extract(e.payload_json,'$.name')
            WHERE e.run_id=? AND e.session_id=?
                AND e.type IN ('run.started','run.finished','model.request','model.finished','model.retry',
                               'tool.started','tool.finished','approval.waiting','question.waiting')
                AND (e.type NOT IN ('tool.started','tool.finished') OR t.id IS NOT NULL)
                AND (e.type NOT IN ('model.request','model.finished') OR EXISTS (
                    SELECT 1 FROM usage u WHERE u.run_id=e.run_id AND u.id=json_extract(e.payload_json,'$.request_id')))
                AND (e.type NOT IN ('approval.waiting','question.waiting') OR EXISTS (
                    SELECT 1 FROM pending_requests p WHERE p.run_id=e.run_id AND p.session_id=e.session_id
                    AND p.id=json_extract(e.payload_json,'$.request_id') AND p.kind||'.waiting'=e.type))
            ORDER BY e.event_id DESC LIMIT ?""", (run_id, session_id, _ACTIVITY_LIMIT + 1)).fetchall()
    activity = []
    for row in reversed(rows[:_ACTIVITY_LIMIT]):
        item = {"event_id": row["event_id"], "type": row["type"], "at": row["created_at"]}
        name = row["tool_name"]
        if name and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,119}", name) and safe_text(name, 120):
            item["name"] = name
        if row["type"] == "run.finished" and row["status"] in TERMINAL:
            item["status"] = row["status"]
        if row["outcome"] in ("completed", "failed", "interrupted", "cancelled", "unknown", "known", "not_executed"):
            item["outcome"] = row["outcome"]
        if row["is_error"] in ("true", "false"):
            item["is_error"] = row["is_error"] == "true"
        if row["duration_ms"] is not None and 0 <= row["duration_ms"] < float("inf"):
            item["duration_ms"] = row["duration_ms"]
        activity.append(item)
    return activity, len(rows) > _ACTIVITY_LIMIT


class SubagentControls:
    def _checked_subagent(self, ticket, worker):
        """Only match the exact child of this ticket. A retired session has no actions."""
        sid = worker["session_id"]
        binding = self.worker_binding(sid)
        if worker.get("removed") and not binding:
            return None
        if (not binding or binding["retired"] or binding["ticket_id"] != ticket["id"]
                or binding["parent_run_id"] != ticket["parent_run_id"] or binding["worker_id"] != worker["id"]
                or binding["source_session_id"] != ticket["source_session_id"]):
            raise StateError("Subagent binding changed")
        if worker["run_id"]:
            run = self.store.get_run(worker["run_id"])
            if run["session_id"] != sid or run["request_id"] != f"local-task:{worker['id']}:0":
                raise StateError("Subagent execution does not match its assignment")
        return binding

    def subagent_metrics(self, parent_run_id, data_dir=None):
        ticket = self._subagent_row(parent_run_id)
        if not ticket or self._subagent_receipt(ticket)["state"] not in {"committed", "checkpointed"}:
            return []
        now = time.time()
        rows = []
        with self.store._lock:
            children = self.store.connection.execute(
                "SELECT w.id,w.session_id,w.run_id,s.id IS NULL removed FROM local_task_workers w "
                "LEFT JOIN sessions s ON s.id=w.session_id WHERE w.ticket_id=? ORDER BY w.position",
                (ticket["id"],)).fetchall()
        for row in children:
            binding = self._checked_subagent(ticket, dict(row))
            rows.append({"worker_id": row["id"], "run_id": row["run_id"],
                         "is_verifier": bool(binding and binding.get("is_verifier")),
                         **participant_stats(self.store, row["run_id"], data_dir, now)})
        return rows

    def _known_artifacts(self, worker):
        for item in worker.get("artifacts", []):
            try:
                path, registered = self.coordinator.artifact(item["artifact_id"])
                if (registered.get("kind") == "deliverable"
                        and registered.get("run_id") == worker["run_id"]
                        and registered.get("session_id") == worker["session_id"]
                        and registered.get("sha256") == item["sha256"]
                        and path.stat().st_size == item["size"] <= 25 * 1024 * 1024 and digest(path) == item["sha256"]):
                    yield item
            except (KeyError, ValueError, OSError, StateError):
                continue

    def subagent_detail(self, parent_run_id):
        ticket = self.subagent_ticket(parent_run_id)
        if not ticket:
            return None
        parent = self.store.get_run(parent_run_id)
        now = time.time()
        ticket["wall_seconds"] = wall_seconds(parent, now)
        live = parent["status"] == "running" and not ticket["cancel_requested"]
        unknown = self.store.has_unresolved(ticket["source_session_id"])
        for worker in ticket["workers"]:
            binding = self._checked_subagent(ticket, worker)
            rid = worker["run_id"] if binding else None
            active = worker["state"] in {"queued", "working", "waiting"}
            worker.update(can_cancel=False, can_steer=False, can_followup=False, unknown_executions=[],
                          activity=[], activity_truncated=False, gaps=[], file_reads=[],
                          **participant_stats(self.store, rid, self.coordinator.data_dir, now, include_pricing_version=True))
            if not binding:
                worker.update(answer="", artifacts=[], removed=True)
                continue
            with self.store._lock:
                stopped = self.store.connection.execute(
                    "SELECT 1 FROM subagent_stops WHERE worker_id=?", (worker["id"],)).fetchone() is not None
            worker["can_cancel"] = live and active and not stopped
            worker["can_steer"] = worker["can_cancel"] and not unknown and bool(
                rid and rid in self.coordinator._engines and worker["run_status"] in {"running", "waiting_input", "waiting_approval"})
            worker["can_followup"] = bool(rid and not unknown and not active and parent["status"] in
                                          {"completed", "failed", "timed_out", "budget_exhausted"}
                                          and ticket["state"] in {"completed", "failed"}
                                          and worker["state"] in {"completed", "failed"})
            selection = self._worker_execution_unchecked(worker["session_id"])["selection"]
            worker.update(model=selection["model"], reasoning_effort=selection.get("reasoning_effort"))
            worker["artifacts"] = list(self._known_artifacts(worker))
            proof = worker["evidence"]
            worker["file_reads"] = proof.get("file_reads", [])
            for item in proof.get("gaps", []):
                reason = _GAP.get(item.get("reason"), "未取得完整证据")
                location = item.get("path") or item.get("call_id") or item["tool"]
                if line := item.get("line"):
                    location += f" 第 {line} 行"
                worker["gaps"].append(f"{reason} · {location}")
            if proof.get("truncated"):
                worker["gaps"].append("证据较多，仅展示部分记录。")
            if rid:
                worker["activity"], worker["activity_truncated"] = _recent_activity(self.store, worker["session_id"], rid)
                with self.store._lock:
                    rows = self.store.connection.execute(
                        "SELECT id,tool_name,tool_call_id FROM tool_executions WHERE run_id=? AND session_id=? "
                        "AND state='outcome_unknown'", (rid, worker["session_id"])).fetchall()
                worker["unknown_executions"] = [{"id": r["id"], "tool_name": safe_text(r["tool_name"], 120),
                                                  "tool_call_id": safe_text(r["tool_call_id"], 120)} for r in rows]
        ticket["worker_usage"] = worker_usage(ticket["workers"])
        return ticket

    def _supervised_target(self, rid, worker_id):
        ticket = self.subagent_ticket(rid)
        if not ticket:
            raise KeyError(rid)
        worker = next((row for row in ticket["workers"] if row["id"] == worker_id), None)
        if not worker or not self._checked_subagent(ticket, worker):
            raise StateError("Unknown or removed assignment")
        self.store.require_session_writable(ticket["source_session_id"])
        self.store.require_session_writable(worker["session_id"])
        return ticket, worker

    def _revision_action(self, db, ticket, worker_id, expected_revision, kind):
        if type(expected_revision) is not int or not db.execute(
                "UPDATE local_task_tickets SET updated_at=?,revision=revision+1 "
                "WHERE id=? AND revision=? AND cancel_requested=0",
                (time.time(), ticket["id"], expected_revision)).rowcount:
            raise StateError("Task changed. Refresh before acting.")
        self.store._event(db, ticket["source_session_id"], ticket["parent_run_id"], "task.updated",
                          {"ticket_id": ticket["id"], "state": ticket["state"], "worker_id": worker_id, "action": kind})

    async def cancel_subagent(self, rid, worker_id, expected_revision):
        ticket, worker = self._supervised_target(rid, worker_id)
        self._subagent_owner(rid)
        if worker["state"] not in {"queued", "waiting", "working"}:
            raise StateError("Only an active subagent can be stopped")
        with self.store.transaction() as db:
            self._revision_action(db, ticket, worker_id, expected_revision, "cancel")
            if not db.execute("INSERT OR IGNORE INTO subagent_stops VALUES(?,?,?)",
                              (worker_id, ticket["id"], time.time())).rowcount:
                raise StateError("This subagent is already stopping")
            db.execute("UPDATE local_task_workers SET state='cancelled' WHERE id=? AND run_id IS NULL", (worker_id,))
        if worker["run_id"]:
            self.coordinator.cancel(worker["run_id"])
        return self.subagent_detail(rid)

    async def steer_subagent(self, rid, worker_id, text, request_id, expected_revision):
        if (not isinstance(text, str) or not 0 < len(text.strip()) <= 8000 or len(text) > 8000
                or not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200):
            raise ValueError("A bounded instruction and request ID are required")
        ticket, worker = self._supervised_target(rid, worker_id)
        sid, child_run = worker["session_id"], worker["run_id"]
        key = "subagent-steer:" + request_id
        with self.store._lock:
            prior = self.store.connection.execute("SELECT text FROM mailbox WHERE session_id=? AND request_id=?",
                                                  (sid, key)).fetchone()
            if prior:
                if prior["text"] != text:
                    raise StateError("This request ID belongs to a different instruction")
                return self.subagent_detail(rid)
            if (not child_run or child_run not in self.coordinator._engines
                    or worker.get("run_status") not in {"running", "waiting_input", "waiting_approval"}):
                raise StateError("Only a running subagent can be steered")
            self.worker_guard(sid, child_run)
            self._check_revision(ticket, expected_revision)
            if type(expected_revision) is not int:
                raise StateError("The worker action requires the current revision")
            # Engine steering drains any material call before consuming this
            # message. Do not start another run or broaden the captured grants.
            self.coordinator.inject(sid, text, request_id=key, steer=True, _task_input=True)
            with self.store.transaction() as db:
                self._revision_action(db, ticket, worker_id, expected_revision, "steer")
        return self.subagent_detail(rid)
