"""Local, revisioned subagent profiles and user-selected, immutable turn options."""
from __future__ import annotations

import copy
import json
import re

from aster.config import safe_identifier
from aster.memory.auto_capture import contains_sensitive_text
from aster.providers.profiles import EFFORTS
from aster.state.store import StateError, dumps
from aster.tasks.evidence import handoff

_DEFAULTS = (
    ("explorer", "代码探索", "reader", "定位实现和调用关系", "Trace relevant definitions and callers. Cite paths and lines."),
    ("researcher", "资料研究", "reader", "对照本地材料和数据", "Compare primary sources. Include units, scope and uncertainty."),
    ("coder", "开发", "worker", "在指定范围内实现修改", "Inspect existing files, implement scoped changes and check the result."),
    ("reviewer", "独立审查", "reader", "检查结论、证据与遗漏", "Check cited evidence independently and report missing or conflicting facts."),
    ("tester", "测试", "worker", "运行授权的测试并记录结果", "Run scoped tests. Report actual exit codes, coverage and unchecked behavior."),
    ("data-analyst", "数据分析", "reader", "核对原始数据与计算", "Check units, denominators, missing values and calculations against source data."),
    ("writer", "撰写", "worker", "整理并交付文档", "Write the assigned output. Verify its path, register the deliverable and cite sources."),
)
BUILTINS = {pid: {"id": pid, "name": name, "role": role, "description": desc, "instructions": instructions,
                  "model": None, "reasoning_effort": None, "builtin": True}
            for pid, name, role, desc, instructions in _DEFAULTS}
_PROFILE_FIELDS = {"id", "name", "description", "instructions", "role", "model", "reasoning_effort"}


def _profile(value):
    if (not isinstance(value, dict) or set(value) - _PROFILE_FIELDS or value.get("role") not in ("reader", "worker")
            or not isinstance(value.get("id"), str)):
        raise ValueError("Invalid subagent profile fields")
    pid = safe_identifier(value["id"])
    if pid in BUILTINS:
        raise ValueError("Built-in profiles cannot be replaced")
    result = {"id": pid, "role": value["role"], "builtin": False}
    for key, limit in (("name", 100), ("description", 500), ("instructions", 8000), ("model", 200), ("reasoning_effort", 30)):
        text = value.get(key)
        if key in {"model", "reasoning_effort"} and text is None:
            result[key] = None
            continue
        if (not isinstance(text, str) or not text.strip() or len(text) > limit or "\0" in text
                or contains_sensitive_text(text)):
            raise ValueError("Invalid or sensitive subagent profile text")
        result[key] = text.strip()
    if result["reasoning_effort"] is not None and result["reasoning_effort"] not in EFFORTS:
        raise ValueError("Invalid reasoning effort")
    return result


def _ids(items, limit):
    if (not isinstance(items, list) or len(items) > limit
            or any(not isinstance(i, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", i) for i in items)
            or len(items) != len(set(items))):
        raise ValueError("Subagent selections require distinct, bounded IDs")
    return items


class SubagentProfiles:
    def subagent_profiles(self):
        with self.store._lock:
            row = self.store.connection.execute("SELECT revision,profiles FROM subagent_profiles WHERE id=1").fetchone()
        return {"revision": row["revision"], "profiles": [*copy.deepcopy(list(BUILTINS.values())), *json.loads(row["profiles"])]}

    def update_subagent_profiles(self, expected_revision, profiles):
        if type(expected_revision) is not int or not isinstance(profiles, list) or len(profiles) > 64:
            raise ValueError("Invalid profile revision or count")
        checked = [_profile(p) for p in profiles]
        _ids([p["id"] for p in checked], 64)
        with self.store.transaction() as db:
            if not db.execute("UPDATE subagent_profiles SET revision=revision+1,profiles=? WHERE id=1 AND revision=?",
                              (dumps(checked), expected_revision)).rowcount:
                raise StateError("Subagent profiles changed. Reload before saving.")
        return self.subagent_profiles()

    def _followup_evidence(self, session_id, followup, *, delegation=None):
        if (not isinstance(followup, dict) or set(followup) != {"run_id", "worker_id"}
                or any(not isinstance(v, str) or not 0 < len(v) <= 128 for v in followup.values())):
            raise ValueError("A follow-up requires an original run and worker")
        previous = self.subagent_ticket(followup["run_id"])
        if (not previous or previous["source_session_id"] != session_id
                or previous["state"] not in {"completed", "failed"}
                or self.store.get_run(previous["parent_run_id"])["status"] not in {"completed", "failed", "budget_exhausted", "timed_out"}
                or self.store.has_unresolved(session_id, include_live_dispatches=delegation is None)):
            raise StateError("Follow-up requires a settled batch from this conversation")
        worker = next((w for w in previous["workers"] if w["id"] == followup["worker_id"]), None)
        if (not worker or worker.get("removed") or worker["state"] not in {"completed", "failed"}
                or not worker.get("run_id") or self.store.has_unresolved(worker["session_id"])):
            raise StateError("This worker is unavailable or has unresolved effects")
        binding = self.worker_binding(worker["session_id"])
        if (not binding or binding["retired"] or binding["ticket_id"] != previous["id"]
                or binding["parent_run_id"] != followup["run_id"] or binding["worker_id"] != worker["id"]):
            raise StateError("Follow-up worker binding changed")
        self._check_source_authority(binding, delegation=delegation)
        return handoff(worker)

    def capture_subagent_options(self, session_id, mode, options, selection, settings, user_message):
        options = {} if options is None else options
        fields = {"edit_plan", "verify", "profiles", "share_attachments", "followup", "workspace_strategy"}
        if (not isinstance(options, dict) or set(options) - fields
                or options.get("workspace_strategy", "shared") not in ("shared", "isolated")
                or any(type(options.get(k, False)) is not bool for k in ("edit_plan", "verify"))):
            raise ValueError("Invalid subagent options")
        if mode not in ("work", "review", "auto"):
            if options:
                raise ValueError("Enable subagents before assigning options")
            return {}
        if self.worker_binding(session_id):
            raise StateError("Subagents cannot delegate again")
        captured = {"edit_plan": options.get("edit_plan", False), "verify": options.get("verify", False),
                    "profiles": _ids(options.get("profiles", []), 16), "profile_snapshots": {},
                    "share_attachments": _ids(options.get("share_attachments", []), 20), "attachment_snapshots": {}}
        if "workspace_strategy" in options:
            captured["workspace_strategy"] = options["workspace_strategy"]
        catalog = {p["id"]: p for p in self.subagent_profiles()["profiles"]}
        for profile_id in captured["profiles"]:
            profile = catalog.get(profile_id)
            if profile is None:
                raise ValueError("Selected subagent profile is unavailable")
            if profile["model"] or profile["reasoning_effort"]:
                model = profile["model"] or selection["model"]
                effort = profile["reasoning_effort"] or selection.get("reasoning_effort")
                pin = self.coordinator.providers.pin(selection["provider_id"], model, effort)
                original = settings.get("_provider")
                if original and any(pin[k] != original.get(k) for k in
                                    ("id", "protocol", "base_url", "revision", "credential_digest")):
                    raise StateError("Subagent profile cannot change the selected provider")
                profile["_provider"] = pin
            captured["profile_snapshots"][profile_id] = profile
        for aid in captured["share_attachments"]:
            if aid not in user_message.metadata.get("attachment_ids", []):
                raise ValueError("Only attachments on the current user message can be shared")
            grant = self.coordinator.attachments.subagent_grant(session_id, aid)
            if not any(source["attachment_id"] == aid and source["sha256"] == grant["sha256"]
                       for source in user_message.metadata.get("attachment_sources", [])):
                raise StateError("The submitted attachment changed")
            captured["attachment_snapshots"][aid] = grant
        if options.get("followup") is not None:
            if mode not in ("review", "work"):
                raise ValueError("A targeted follow-up requires review or work mode")
            captured["followup"] = copy.deepcopy(options["followup"])
            captured["followup_evidence"] = self._followup_evidence(session_id, captured["followup"])
        return captured

    def _bind_assignment(self, pin, worker, options, *, verifier=False):
        data = pin["snapshot"]
        binding = data["_local_task"]
        binding["is_verifier"] = verifier
        profile_id = worker.get("profile")
        if profile_id:
            profile = options.get("profile_snapshots", {}).get(profile_id)
            if not profile or profile_id not in options.get("profiles", []):
                raise StateError("This profile was not selected for this turn")
            if profile["role"] == "reader" and binding["role"] != "reader":
                raise StateError("A reader profile cannot be elevated")
            binding["profile"] = profile_id
            pin["system_without_session_notes"] += "\n\nSelected subagent profile:\n" + profile["instructions"]
            if provider := profile.get("_provider"):
                self.coordinator.providers.validate_pin(provider)
                data["_provider"] = copy.deepcopy(provider)
                for key in ("model", "reasoning_effort"):
                    pin["selection"][key] = data[key] = provider[key]
        grants = []
        for aid in _ids(worker.get("attachments", []), 20):
            grant = options.get("attachment_snapshots", {}).get(aid)
            if (not grant or aid not in options.get("share_attachments", [])
                    or self.coordinator.attachments.subagent_grant(binding["source_session_id"], aid) != grant):
                raise StateError("The assignment includes an unauthorized or changed attachment")
            grants.append(grant)
        binding["attachment_grants"] = grants
