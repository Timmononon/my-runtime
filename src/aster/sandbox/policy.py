"""Immutable command authority. No model input, platform probing or side effects."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

_MODES = ("read-only", "workspace-write", "danger-full-access")
COMMANDS = frozenset({"process_exec", "shell_exec"})
WORKSPACE_WRITES = frozenset({"file_write", "file_edit", "archive_extract"})
WORKSPACE_TOOLS = COMMANDS | WORKSPACE_WRITES | frozenset({
    "file_read", "directory_list", "glob", "text_search", "archive_inspect", "present_deliverable",
    "browser_upload", "skill_package_preview", "skill_package_install", "image_read", "pdf_read_pages",
    "document_extract", "docx_to_text", "pdf_to_text", "pptx_to_text", "xlsx_to_text",
})


def normalize_sandbox(value: dict) -> dict:
    """Validate an operator setting or a captured policy, including the secure legacy default."""
    if not isinstance(value, dict) or value.keys() - {"mode", "network_access"}:
        raise ValueError("sandbox must be a mapping containing only mode and network_access")
    mode = value.get("mode", "workspace-write")
    if mode not in _MODES:
        raise ValueError("sandbox.mode must be read-only, workspace-write or danger-full-access")
    network = value.get("network_access", mode == "danger-full-access")
    if type(network) is not bool:
        raise ValueError("sandbox.network_access must be a boolean")
    if mode == "danger-full-access" and not network:
        raise ValueError("danger-full-access cannot enforce disabled networking")
    return {"mode": mode, "network_access": network}


def narrow_sandbox(base: dict, overlay: dict) -> dict:
    """Intersect effective grants. Dropping full access also drops implicit network access."""
    parent = normalize_sandbox(base)
    if not isinstance(overlay, dict):
        raise ValueError("sandbox must be a mapping")  # noqa: TRY004 - map bad settings to HTTP 422
    requested = {**parent, **overlay}
    if ("network_access" not in overlay and parent["mode"] == "danger-full-access"
            and requested["mode"] != "danger-full-access"):
        requested["network_access"] = False
    # A request for unrestricted access is an implicit request for network access.
    # The intersection below cannot grant anything absent from the parent.
    if overlay.get("mode") == "danger-full-access" and "network_access" not in overlay:
        requested["network_access"] = True
    child = normalize_sandbox(requested)
    return {"mode": min(parent["mode"], child["mode"], key=_MODES.index),
            "network_access": parent["network_access"] and child["network_access"]}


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

    def __post_init__(self):
        normalize_sandbox({"mode": self.mode, "network_access": self.network_access})
        object.__setattr__(self, "roots", tuple(Path(root) for root in self.roots))
        if (not all(path.is_absolute() for path in (self.data_dir, *self.roots))
                or self.workspace is not None and not self.workspace.is_absolute()):
            raise ValueError("Sandbox roots must be absolute paths")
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

    def guidance(self) -> str:
        entry = f"Command sandbox: {self.mode}. Command networking is {'enabled' if self.network_access else 'disabled'}."
        if self.restricted:
            entry += " WSL and host credentials are unavailable. Report sandbox failures without retrying outside it."
        if self.mode == "read-only":
            entry += " Do not change workspace files."
        return entry + " Separate tool permissions and approvals still apply."
