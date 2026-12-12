"""Private checkpoint storage. No file bodies in events, model history or logs."""
from __future__ import annotations

import os
import time
from pathlib import Path

from aster.domain import ToolResult
from aster.platform.filesystem import FileLock
from aster.sandbox.paths import local_path
from aster.state import StateError
from aster.state.store import identifier

from .files import sha
from .filters import MAX_FILE_BYTES, MAX_TOTAL_BYTES, contains_secret

MAX_ROWS = 2_000
RUN_LIMIT = 4 * MAX_TOTAL_BYTES
TOTAL_LIMIT = 8 * MAX_TOTAL_BYTES
RETENTION = 30 * 86400
OPERATOR = {"apply": "operator_workspace_apply", "restore": "operator_workspace_restore"}
WARNINGS = {
    "partial": "仅记录授权范围内的普通文件。部分文件因安全限制、数量、大小或读取失败而跳过。",
    "command": "命令快照比较执行前后的文件。其他程序同时保存的内容也可能出现在差异中，请核对后恢复。",
    "conflict": "两次写入之间文件另有变化。只允许恢复到最近一次连续修改之前。",
    "incomplete": "部分检查点尚未完成或已中断，不能据此判断操作没有产生其他修改。",
    "unknown": "写入结果未确定，请先核实实际文件并处理待核验的执行记录。不会自动重试。",
}
_FIELDS = ("id,run_id,worker_id,path,action,state,before_sha,after_sha,execution_id,"
           "length(original) AS before_size,length(changed) AS after_size")


class QuotaError(StateError):
    pass


class Records:
    def __init__(self, coordinator):
        self.store = coordinator.store
        self.lock_path = coordinator.data_dir / "sandbox" / "changes.lock"
        with self.store._lock:
            self.store.connection.executescript("""
                CREATE TABLE IF NOT EXISTS workspace_changes(
                  id TEXT PRIMARY KEY,run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                  worker_id TEXT,action TEXT NOT NULL,path TEXT NOT NULL,path_key TEXT NOT NULL,
                  before_sha TEXT,after_sha TEXT,original BLOB,changed BLOB,state TEXT NOT NULL,
                  execution_id TEXT,updated_at REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS workspace_change_run ON workspace_changes(run_id,path_key);
                CREATE TABLE IF NOT EXISTS workspace_change_notes(
                  run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,code TEXT NOT NULL,
                  PRIMARY KEY(run_id,code));
                CREATE TABLE IF NOT EXISTS workspace_change_stage(
                  run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,execution_id TEXT PRIMARY KEY,
                  path TEXT NOT NULL,original BLOB,after_sha TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS workspace_copy_baselines(
                  worker_id TEXT PRIMARY KEY,run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                  root TEXT NOT NULL,identity TEXT NOT NULL,manifest TEXT NOT NULL,sealed INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS workspace_copy_files(
                  worker_id TEXT REFERENCES workspace_copy_baselines(worker_id) ON DELETE CASCADE,
                  path TEXT NOT NULL,content BLOB NOT NULL,PRIMARY KEY(worker_id,path));
            """)
        self._recover()
        with self.store.transaction() as db:
            self._expire(db)

    def operator_lock(self):
        return FileLock(local_path(self.lock_path, must_exist=False), timeout=0.3)

    def _recover(self):
        """An operator action may be interrupted on a terminal run. Never re-dispatch it."""
        query = ("SELECT id,state FROM tool_executions WHERE tool_name IN (?,?) "
                 "AND tool_call_id LIKE 'operator_%' AND state IN ('prepared','dispatching')")
        with self.store._lock:
            if not self.store.connection.execute(query, tuple(OPERATOR.values())).fetchone():
                return
        try:
            with self.operator_lock(), self.store._lock:
                rows = self.store.connection.execute(query, tuple(OPERATOR.values())).fetchall()
                for row in rows:
                    if row["id"] not in self.store._live_dispatches:
                        self.store.commit_tool(row["id"], ToolResult(
                            "Interrupted file review. Verify the files before continuing.", True, "interrupted",
                            "unknown" if row["state"] == "dispatching" else "not_executed"))
        except TimeoutError:
            # Another live process owns the decision. Its durable intent already blocks replay.
            pass

    @staticmethod
    def _expire(db, *, except_run=None):
        expire = "SELECT id FROM runs WHERE status IN ('completed','failed','cancelled','timed_out'," \
                 "'budget_exhausted') AND updated_at<? AND id<>? AND NOT EXISTS " \
                 "(SELECT 1 FROM tool_executions WHERE run_id=runs.id AND state IN " \
                 "('prepared','dispatching','outcome_unknown'))"
        for table in ("workspace_changes", "workspace_change_notes", "workspace_copy_baselines",
                      "workspace_change_stage"):
            db.execute(f"DELETE FROM {table} WHERE run_id IN ({expire})",
                       (time.time() - RETENTION, except_run or ""))

    @staticmethod
    def budget(db, run_id):
        # Reserve storage for the undo of an accepted proposal before offering it.
        size = ("(COALESCE(length(original),0)+COALESCE(length(changed),0))*"
                "(CASE WHEN action='apply' AND state='ready' THEN 2 ELSE 1 END)")
        rows, used = db.execute("SELECT COALESCE(SUM(CASE WHEN action='apply' AND state='ready' "
                                f"THEN 2 ELSE 1 END),0),COALESCE(SUM({size}),0) FROM workspace_changes "
                                "WHERE run_id=?", (run_id,)).fetchone()
        if rows > MAX_ROWS or used > RUN_LIMIT:
            raise QuotaError("This run has reached its checkpoint limit")
        saved = db.execute(f"SELECT COALESCE(SUM({size}),0) FROM workspace_changes").fetchone()[0]
        pending = db.execute("SELECT COALESCE(SUM(length(content)),0) FROM workspace_copy_files").fetchone()[0]
        pending += db.execute("SELECT COALESCE(SUM(length(original)),0) FROM workspace_change_stage").fetchone()[0]
        if saved + pending <= TOTAL_LIMIT:
            return
        groups = db.execute(
            f"SELECT run_id,SUM({size}) AS bytes FROM workspace_changes c JOIN runs r ON r.id=c.run_id "
            "WHERE run_id<>? AND r.status IN ('completed','failed','cancelled','timed_out','budget_exhausted') "
            "AND NOT EXISTS (SELECT 1 FROM tool_executions e WHERE e.run_id=c.run_id AND "
            "e.state IN ('prepared','dispatching','outcome_unknown')) GROUP BY run_id ORDER BY MAX(c.updated_at)",
            (run_id,),
        ).fetchall()
        for group in groups:
            for table in ("workspace_changes", "workspace_change_notes", "workspace_copy_baselines",
                          "workspace_change_stage"):
                db.execute(f"DELETE FROM {table} WHERE run_id=?", (group["run_id"],))
            saved -= group["bytes"]
            if saved + pending <= TOTAL_LIMIT:
                return
        raise QuotaError("The local checkpoint store has reached its limit")

    @staticmethod
    def note(db, run_id, code):
        db.execute("INSERT OR IGNORE INTO workspace_change_notes VALUES(?,?)", (run_id, code))

    def warn(self, run_id, code):
        with self.store.transaction() as db:
            self.note(db, run_id, code)

    def metadata(self, run_id):
        with self.store._lock:
            db = self.store.connection
            records = db.execute(f"SELECT {_FIELDS} FROM workspace_changes WHERE run_id=? "
                                 "ORDER BY path_key,action,id", (run_id,)).fetchall()
            warnings = {row[0].partition("/")[0] for row in db.execute(
                "SELECT code FROM workspace_change_notes WHERE run_id=?", (run_id,))}
            if any(row["state"] == "unknown" for row in records):
                warnings.add("unknown")
        return records, [WARNINGS[key] for key in sorted(warnings) if key in WARNINGS]

    def content(self, row):
        with self.store._lock:
            result = self.store.connection.execute(
                "SELECT original,changed FROM workspace_changes WHERE id=? AND run_id=? AND state=? AND path=?",
                (row["id"], row["run_id"], row["state"], row["path"]),
            ).fetchone()
        if (not result or sha(result[0]) != row["before_sha"] or sha(result[1]) != row["after_sha"]
                or any(buf is not None and (len(buf) > MAX_FILE_BYTES or contains_secret(buf)) for buf in result)):
            raise StateError("The requested checkpoint is no longer valid")
        return result[0], result[1]

    @staticmethod
    def add(db, run_id: str, path: Path, before: bytes | None, after: bytes | None, *,
            worker_id: str | None = None, proposal: bool = False):
        if before == after:
            return
        key = os.path.normcase(str(path))
        old, new = sha(before), sha(after)
        if not proposal:
            previous = db.execute(
                "SELECT id,before_sha,after_sha FROM workspace_changes WHERE run_id=? AND path_key=? "
                "AND action='restore' AND state='ready'", (run_id, key),
            ).fetchone()
            if previous and previous["after_sha"] == old:
                if previous["before_sha"] == new:
                    db.execute("DELETE FROM workspace_changes WHERE id=?", (previous["id"],))
                else:
                    db.execute("UPDATE workspace_changes SET changed=?,after_sha=?,updated_at=?,worker_id=? "
                               "WHERE id=?", (after, new, time.time(), worker_id, previous["id"]))
                return
            if previous:
                # An out-of-band edit interrupted attribution. Never overwrite it on a later restore.
                db.execute("UPDATE workspace_changes SET state='blocked' WHERE id=?", (previous["id"],))
                Records.note(db, run_id, "conflict")
        db.execute("INSERT INTO workspace_changes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (identifier("change"), run_id, worker_id, "apply" if proposal else "restore", str(path),
                    key, old, new, before, after, "ready", None, time.time()))
