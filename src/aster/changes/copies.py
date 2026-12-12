"""Private-copy preimages and proposals. Only the ticket owner may review them."""
from __future__ import annotations

import json
from pathlib import Path

from aster.sandbox.paths import local_path, workspace_scope
from aster.state import StateError
from aster.state.store import dumps

from .files import Tree, checked, difference, scan, sha
from .filters import MAX_FILES, protected_path
from .records import Records


def _identity(root):
    info = local_path(root).lstat()
    if not root.is_dir() or not info.st_ino:
        raise PermissionError
    return f"{info.st_dev}/{info.st_ino}"


class CopyCheckpoints:
    records: Records

    def _worker(self, run_id, worker_id, stage, *, authorized=False):
        from aster.tasks.workspaces import copy_policy, copy_root
        tasks = self.coordinator.tasks
        with self.store._lock:
            row = self.store.connection.execute(
                "SELECT w.*,t.source_session_id,c.state AS copy_state,c.identity FROM local_task_workers w "
                "JOIN local_task_copies c ON w.id=c.worker_id AND w.ticket_id=c.ticket_id "
                "JOIN local_task_tickets t ON t.id=c.ticket_id AND t.parent_run_id=c.parent_run_id "
                "WHERE c.worker_id=? AND c.parent_run_id=? AND t.origin='subagent' AND NOT t.cancel_requested",
                (worker_id, run_id),
            ).fetchone()
        if not row or row["copy_state"] != stage:
            raise StateError("The isolated workspace is not ready for this operation")
        binding = tasks.worker_binding(row["session_id"])
        parent = self.store.get_run(run_id)
        snapshot = json.loads(row["snapshot_json"])["snapshot"]
        if (not binding or binding["retired"] or binding["parent_run_id"] != run_id
                or binding["worker_id"] != worker_id or binding["ticket_id"] != row["ticket_id"]
                or parent["session_id"] != binding["source_session_id"]
                or parent["session_id"] != row["source_session_id"]
                or Path(self.store.get_session(parent["session_id"])["cwd"]) != Path(binding["source_cwd"])
                or Path(row["cwd"]) != copy_root(binding) or snapshot["_local_task"]["worker_id"] != worker_id
                or snapshot["cwd"] != row["cwd"] or self.store.get_session(row["session_id"])["cwd"] != row["cwd"]):
            raise PermissionError
        if stage != "preparing":
            worker_run = self.store.get_run(row["run_id"])
            if (worker_run["session_id"] != row["session_id"] or worker_run["status"] != "completed"
                    or self.store.has_unresolved(row["session_id"])):
                raise StateError("The isolated operation is not settled")
        if stage == "sealed":
            if parent["status"] != "completed":
                raise StateError("The parent run was not completed")
            if authorized:
                # The operator ledger entry itself is now dispatching. Recheck the
                # live policy without treating that known writer as an unknown peer.
                from aster.config import load_config
                from aster.tasks.service import _matches_authority
                source = self.store.get_session(parent["session_id"])
                live = load_config(self.coordinator.data_dir, agent_id=source["agent_id"],
                                   project_id=source["project_id"], cwd=Path(source["cwd"]),
                                   include_instructions=False)
                if not _matches_authority(self.coordinator._scope_settings(live, source),
                                          binding["source_authority"]):
                    raise PermissionError
            else:
                tasks._check_source_authority(binding)
                ticket = tasks.get_ticket(row["ticket_id"])
                if ticket["state"] != "completed" or any(
                        worker.get("workspace_strategy") == "isolated" and worker.get("workspace_state") != "sealed"
                        for worker in ticket["workers"]):
                    raise StateError("The copy's ticket is not settled")
        return row, copy_policy(snapshot, self.coordinator.data_dir)

    def begin_isolation(self, parent_run_id, worker_id, copy_root: Path, baseline: dict[str, str]):
        """Validate what was actually copied. Do not freeze unrelated read-only inputs."""
        row, policy = self._worker(parent_run_id, worker_id, "preparing")
        if Path(row["cwd"]) != copy_root or len(baseline) > MAX_FILES:
            raise PermissionError
        identity = _identity(copy_root)
        tree = scan(policy, copy_root=copy_root)
        manifest = {}
        for name, digest in baseline.items():
            if protected_path(name) or Path(name).as_posix() != name:
                raise PermissionError
            source = policy.workspace / name
            workspace_scope(policy, source, write=False)
            try:
                workspace_scope(policy, source, write=True)
            except PermissionError:
                continue
            manifest[name] = digest
        copied = {path.relative_to(policy.workspace).as_posix(): value for path, value in tree.files.items()}
        if tree.skipped or {path: sha(value) for path, value in copied.items()} != manifest:
            raise StateError("The isolated files changed during preparation")
        if _identity(copy_root) != identity:
            raise PermissionError
        with self.store.transaction() as db:
            db.execute("INSERT INTO workspace_copy_baselines VALUES(?,?,?,?,?,0)",
                       (worker_id, parent_run_id, str(copy_root), identity, dumps(manifest)))
            db.executemany("INSERT INTO workspace_copy_files VALUES(?,?,?)",
                           ((worker_id, name, value) for name, value in copied.items()))
            self.records.budget(db, parent_run_id)

    def abort_isolation(self, parent_run_id, worker_id):
        with self.store.transaction() as db:
            # Never discard an accepted action. Interrupted sealing may not publish any proposal.
            db.execute("DELETE FROM workspace_changes WHERE run_id=? AND worker_id=? AND "
                       "action='apply' AND state='ready'", (parent_run_id, worker_id))
            db.execute("DELETE FROM workspace_copy_baselines WHERE worker_id=? AND run_id=?",
                       (worker_id, parent_run_id))

    def finish_isolation(self, parent_run_id, worker_id):
        with self.store._lock:
            header = self.store.connection.execute(
                "SELECT * FROM workspace_copy_baselines WHERE worker_id=? AND run_id=?",
                (worker_id, parent_run_id),
            ).fetchone()
            if not header:
                raise StateError("Missing isolated baseline")
            if header["sealed"]:
                return
            items = self.store.connection.execute(
                "SELECT path,content FROM workspace_copy_files WHERE worker_id=?", (worker_id,)).fetchall()
        row, policy = self._worker(parent_run_id, worker_id, "ready")
        root = Path(header["root"])
        if (header["identity"] != row["identity"] or _identity(root) != row["identity"]
                or root != Path(row["cwd"])
                or {name: sha(data) for name, data in items} != json.loads(header["manifest"])):
            raise PermissionError
        before = Tree()
        for name, data in items:
            if protected_path(name):
                raise PermissionError
            source = policy.workspace / name
            before.add(source, data)
        after = scan(policy, copy_root=root)
        if _identity(root) != row["identity"]:
            raise PermissionError
        deltas = list(difference(before, after))
        for target, _, _ in deltas:
            checked(target, policy, write=True)
        with self.store.transaction() as db:
            if not db.execute("UPDATE workspace_copy_baselines SET sealed=1,manifest='{}' "
                              "WHERE worker_id=? AND run_id=? AND sealed=0", (worker_id, parent_run_id)).rowcount:
                raise StateError("The isolated workspace is already closed")
            db.execute("DELETE FROM workspace_copy_files WHERE worker_id=?", (worker_id,))
            for target, old, new in deltas:
                self.records.add(db, parent_run_id, target, old, new, worker_id=worker_id, proposal=True)
            if after.skipped:
                self.records.note(db, parent_run_id, "partial")
            self.records.budget(db, parent_run_id)
