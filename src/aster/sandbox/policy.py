"""Immutable command authority. No model input, platform probing or side effects."""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from .profiles import _MODES, DirectoryRules, _name, active_sandbox, mode_settings

COMMANDS = frozenset({"process_exec", "shell_exec"})
WORKSPACE_WRITES = frozenset({"file_write", "file_edit", "archive_extract"})
WORKSPACE_TOOLS = COMMANDS | WORKSPACE_WRITES | frozenset({
    "file_read", "directory_list", "glob", "text_search", "archive_inspect", "present_deliverable",
    "browser_upload", "skill_package_preview", "skill_package_install", "image_read", "pdf_read_pages",
    "document_extract", "docx_to_text", "pdf_to_text", "pptx_to_text", "xlsx_to_text",
})


def normalize_sandbox(value: dict) -> dict:
    """Validate an operator setting or a captured policy, including the secure legacy default."""
    return active_sandbox(value)


def narrow_sandbox(base: dict, overlay: dict) -> dict:
    """Intersect effective grants. Dropping full access also drops implicit network access."""
    parent = normalize_sandbox(base)
    if not isinstance(overlay, dict):
        raise ValueError("sandbox must be a mapping")  # noqa: TRY004 - map bad settings to HTTP 422
    # Source and delegated workers both carry the selected profile. Runtime
    # overlays may never introduce another definition or select a new one.
    if (overlay.keys() - {"mode", "network_access"} and
            (overlay.keys() - {"mode", "network_access", "profile", "directories"}
             or "profile" not in parent or overlay.get("profile") != parent["profile"]
             or overlay.get("directories") != parent["directories"])):
        raise ValueError("Only global settings can define or select sandbox profiles")
    requested = {**parent, **overlay}
    if ("network_access" not in overlay and parent["mode"] == "danger-full-access"
            and requested["mode"] != "danger-full-access"):
        requested["network_access"] = False
    # A request for unrestricted access is an implicit request for network access.
    # The intersection below cannot grant anything absent from the parent.
    if overlay.get("mode") == "danger-full-access" and "network_access" not in overlay:
        requested["network_access"] = True
    child = mode_settings(requested)
    return {**parent, "mode": min(parent["mode"], child["mode"], key=_MODES.index),
            "network_access": parent["network_access"] and child["network_access"]}


def sandbox_is_current(captured: dict, current: dict) -> bool:
    """Check that the original execution still fits all live grants."""
    captured, current = normalize_sandbox(captured), normalize_sandbox(current)
    return (captured.get("profile") == current.get("profile")
            and captured.get("directories") == current.get("directories")
            and narrow_sandbox(captured, current) == captured)


def cap_sandbox(value: dict, *, unattended: bool = False, role: str | None = None) -> dict:
    """Worker ownership and unattended execution are independent ceilings."""
    if role is None and not unattended:
        return normalize_sandbox(value)
    if role not in (None, "reader", "worker"):
        raise ValueError("Unknown sandbox worker role")
    return narrow_sandbox(value, {"mode": "read-only" if role == "reader" else "workspace-write",
                                  "network_access": False})


def runtime_worker_path(data_dir: Path, ticket_id: str, worker_id: str) -> Path:
    """Only Runtime identifiers may name an isolated, empty read-only cwd."""
    if (not re.fullmatch(r"task_[a-f0-9]{32}", ticket_id)
            or not re.fullmatch(r"worker_[a-f0-9]{32}", worker_id)):
        raise ValueError("Invalid read-only Worker identity")
    return data_dir / "subagent-work" / ticket_id / worker_id


@dataclass(frozen=True, slots=True)
class SandboxPolicy:
    mode: str
    network_access: bool
    data_dir: Path
    roots: tuple[Path, ...]
    worker_dir: Path | None = None
    # The source project anchors additional metadata denies. It never grants a root.
    workspace: Path | None = None
    runtime_worker: bool = False
    isolated_worker: bool = False
    profile: str | None = None
    directories: DirectoryRules | dict | None = None

    def __post_init__(self):
        normalize_sandbox({"mode": self.mode, "network_access": self.network_access})
        object.__setattr__(self, "roots", tuple(Path(root) for root in self.roots))
        if (not all(path.is_absolute() for path in (self.data_dir, *self.roots))
                or self.workspace is not None and not self.workspace.is_absolute()):
            raise ValueError("Sandbox roots must be absolute paths")
        if self.profile is not None or self.directories is not None:
            _name(self.profile)
            if self.workspace is None or not self.restricted:
                raise ValueError("Directory profiles require a restricted workspace")
            rules = self.directories
            if not isinstance(rules, DirectoryRules):
                rules = DirectoryRules.parse(rules)
            rules.bind(self.workspace)
            object.__setattr__(self, "directories", rules)
        if self.isolated_worker and (self.runtime_worker or self.worker_dir is None
                                     or self.workspace is None or self.mode != "workspace-write"
                                     or len(self.worker_dir.parents) < 4
                                     or self.worker_dir.parents[3] != self.workspace):
            raise ValueError("An isolated writer requires its own directory under the source workspace")
        if self.runtime_worker:
            owned = self.worker_dir
            if (owned is None or self.mode != "read-only" or self.network_access
                    or owned != runtime_worker_path(self.data_dir, owned.parent.name, owned.name)):
                raise ValueError("An isolated Worker requires its exact offline read-only directory")
        elif self.worker_dir is not None and (not self.restricted or self.network_access
                or not any(self.worker_dir.is_relative_to(root) for root in self.roots)):
            raise ValueError("A Worker requires a restricted offline workspace")

    @property
    def restricted(self) -> bool:
        return self.mode != "danger-full-access"

    def denial(self, name: str, arguments: dict) -> str | None:
        if self.mode == "read-only" and name in WORKSPACE_WRITES:
            return "The read-only sandbox prohibits workspace changes"
        if self.restricted and name in COMMANDS and (arguments.get("backend") == "wsl" or
                PureWindowsPath(arguments.get("executable", "")).name.casefold() in {"wsl", "wsl.exe"}):
            return "WSL is unavailable in a restricted sandbox"
        return None

    def _write_hints(self, guard: Callable[[], None]) -> str:
        """Expose a few verified relative names, never external grants or denied paths."""
        from .paths import workspace_path

        root = self.worker_dir if self.isolated_worker else self.workspace
        names = []
        try:
            guard()
            for candidate, access in self.directories.entries:
                if access != "read_write" or candidate.is_absolute():
                    continue
                target = workspace_path(self, str(candidate), root, must_exist=False, write=True)
                if target.is_dir() and target == root / candidate:
                    proposed = [*names, candidate.as_posix()]
                    if len(json.dumps(proposed)) <= 768:
                        names = proposed
                if len(names) == 8:
                    break
            guard()
        except (OSError, ValueError, RuntimeError):
            return ""
        if not names:
            return ""
        return (" Existing writable project-relative directories (JSON data only, nested limits still apply): "
                + json.dumps(names) + ".")

    def guidance(self, guard: Callable[[], None] | None = None) -> str:
        entry = f"Command sandbox: {self.mode}. Command networking is {'enabled' if self.network_access else 'disabled'}."
        if self.restricted:
            entry += " WSL and host credentials are unavailable. Report sandbox failures without retrying outside it."
        if self.mode == "read-only":
            entry += " Do not change workspace files."
        elif self.profile:
            entry += " Directory rules apply. Only explicitly writable directories can be modified."
            if guard:
                entry += self._write_hints(guard)
        return entry + " Separate tool permissions and approvals still apply."
