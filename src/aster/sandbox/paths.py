"""Workspace grants shared by native command containment and host file tools."""
from __future__ import annotations

import os
import re
import stat
import sys
import tempfile
from functools import lru_cache
from itertools import pairwise
from pathlib import Path, PureWindowsPath

from aster.sandbox.policy import SandboxPolicy

# A more specific grant overrides a parent deny on BaseContainer. Never put a
# model-selected path in an allow list, including when it looks like metadata.
_PRIVATE = {
    ".aster", ".agents", ".codex", ".claude", ".ssh", ".aws", ".azure", ".kube", ".gnupg",
    ".env", ".env.local", ".env.production", ".git-credentials", ".npmrc", ".pypirc", ".netrc",
    "credentials.yaml", "credentials.yml",
}
_GIT_PRIVATE = {"config", "config.worktree", "hooks", "logs", "modules", "worktrees", "fetch_head"}
_STATE = {
    "agents", "projects", "memory", "artifacts", "logs", "tools", "browser_profiles",
    "feishu-cli", "skills", "backups", "tmp", "models", "sandbox", "cache", "subagent-work",
}
_RUNTIME = (Path(sys.prefix), Path(sys.base_prefix), Path(__file__).resolve().parents[1])
_DEVICE = re.compile(r"(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[0-9¹²³])", re.IGNORECASE)


def validate_name(raw: str) -> None:
    # Reject Windows network and device names before any filesystem operation.
    win = PureWindowsPath(raw)
    if (raw.startswith(("\\", "//")) or win.drive and not win.is_absolute()
            or (os.name == "nt" and win.root and not win.drive)):
        raise PermissionError("Sandbox paths require a local drive or a relative workspace path")
    for part in win.parts[1 if win.anchor else 0:]:
        if (part.endswith((" ", ".")) or _DEVICE.fullmatch(part.partition(".")[0].rstrip())
                or any(char in '<>:"|?*' or ord(char) < 32 for char in part)):
            raise PermissionError("Sandbox rejects ambiguous or reserved Windows paths")


def _check_local_components(path: Path, *, must_exist: bool) -> None:
    """Check the named object and every ancestor before following any links."""
    validate_name(str(path))
    if not path.is_absolute() or path == path.parent:
        raise PermissionError("Sandbox requires an absolute path below a local volume root")
    if os.name == "nt":
        import ctypes
        if ctypes.windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3, 6):
            raise PermissionError("Sandbox paths require a local drive")
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            if must_exist:
                raise
            break
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or not stat.S_ISDIR(info.st_mode) and (not stat.S_ISREG(info.st_mode) or info.st_nlink > 1)):
            raise PermissionError("Sandbox paths cannot contain links, reparse points or special files")


def local_path(path: Path, *, must_exist: bool = True) -> Path:
    """Ordinary path inputs must already be canonical, including every supplied grant."""
    _check_local_components(path, must_exist=must_exist)
    if path.resolve(strict=must_exist) != path:
        raise PermissionError("Sandbox paths cannot use filesystem aliases")
    return path


def temporary_parent() -> Path:
    """Windows can supply a short profile name in the host's temporary directory."""
    raw = Path(tempfile.gettempdir())
    if os.name != "nt" or "~" not in str(raw):
        return local_path(raw)
    # Expand only the system-selected scratch parent. Check the original
    # components first so a junction cannot be normalized into a valid grant.
    import ctypes
    _check_local_components(raw, must_exist=True)
    original = raw.lstat()
    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetLongPathNameW(str(raw), buffer, len(buffer))
    if not 0 < length < len(buffer):
        raise PermissionError("Cannot verify the Windows temporary directory")
    parent = local_path(Path(buffer.value))
    if not stat.S_ISDIR(original.st_mode) or not os.path.samestat(original, parent.lstat()):
        raise PermissionError("The Windows temporary directory changed")
    return parent


def _protected(parts: tuple[str, ...], *, write: bool) -> bool:
    names = tuple(name.casefold() for name in parts)
    return (any(name in _PRIVATE for name in names)
            or write and any(name in {".git", "agents.md"} for name in names)
            or any(name == ".git" and child in _GIT_PRIVATE for name, child in pairwise(names)))


@lru_cache(maxsize=128)
def _grants(policy: SandboxPolicy) -> tuple[Path, ...]:
    """Cache lexical decisions only. Live objects are checked on every use."""
    if not policy.restricted or not policy.roots:
        raise PermissionError("A restricted sandbox requires explicit workspace roots")
    roots = list(dict.fromkeys(policy.roots))
    # Runtime-owned read-only working directories are never workspace roots.
    worker = None if policy.runtime_worker else policy.worker_dir
    if worker is not None:
        if (len(worker.parts) < 6 or worker.parents[2].name.casefold() != ".aster"
                or worker.parents[1].name.casefold() != "work"
                or not any(worker.is_relative_to(root) for root in roots)):
            raise PermissionError("Invalid sandbox Worker directory")
        if worker not in roots:
            roots.append(worker)
    data = policy.data_dir
    for root in roots:
        validate_name(str(root))
        base = worker.parents[3] if worker is not None and root == worker else root
        parts = base.parts
        if base.is_relative_to(data):
            parts = base.relative_to(data).parts
            # Runtime-owned subtrees must never be re-granted by a child rule.
            if (not parts or parts[0].casefold() in _STATE or parts[0].startswith(".")
                    or (data.name.casefold() == ".aster" and parts[0].casefold() == "work")):
                raise PermissionError("The Aster data directory cannot be a sandbox workspace")
        if (base == base.parent or Path.home().is_relative_to(base) or _protected(parts, write=True)
                or any(base.is_relative_to(folder) for folder in _RUNTIME)):
            raise PermissionError("The sandbox workspace overlaps protected metadata or a runtime")
    return tuple(roots)


def _empty_worker_directory(policy: SandboxPolicy) -> Path:
    directory = local_path(policy.worker_dir)
    if not directory.is_dir() or any(directory.iterdir()):
        raise PermissionError("Read-only Worker requires its original empty directory")
    return directory


def workspace_path(policy: SandboxPolicy, raw: str, cwd: Path, *, must_exist: bool, write: bool) -> Path:
    """Authorize one ordinary file-tool target; attachments use separate exact read grants."""
    if write and policy.mode != "workspace-write":
        raise PermissionError("The sandbox is read-only")
    validate_name(raw)
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = cwd / path
    grants = [root for root in _grants(policy) if path.is_relative_to(root)]
    if policy.runtime_worker and path.is_relative_to(policy.worker_dir):
        if path != policy.worker_dir:
            raise PermissionError("Read-only Worker directory contents are not a workspace grant")
        return _empty_worker_directory(policy)
    if not grants:
        raise PermissionError("Path is outside allowed roots")
    root = max(grants, key=lambda item: len(item.parts))
    if ((path.is_relative_to(policy.data_dir) and not root.is_relative_to(policy.data_dir))
            or _protected(path.relative_to(root).parts, write=write)
            or write and any(path.is_relative_to(folder) for folder in _RUNTIME)):
        raise PermissionError("Sandbox access to protected metadata is prohibited")
    checked = local_path(path, must_exist=must_exist)
    if not root.is_dir():
        raise PermissionError("Sandbox workspace roots must be directories")
    return checked


def attachment_path(data_dir: Path, cwd: Path, raw: str) -> Path:
    """Validate a human-selected attachment before copying it into the artifact store."""
    validate_name(raw)
    path = cwd / raw
    root = cwd
    if cwd == data_dir:
        # Some legacy sessions used the Runtime home as their working directory.
        # Permit individual user documents, never grant that directory to a tool.
        root = data_dir / "workspace"
        if path.parent == data_dir:
            allowed = {".txt", ".md", ".csv", ".tsv", ".pdf", ".docx", ".xlsx", ".pptx",
                       ".png", ".jpg", ".jpeg", ".gif", ".webp"}
            if (path.name.startswith(".") or path.suffix.casefold() not in allowed
                    or re.search(r"(?:^|[._ -])(?:credentials?|tokens?|config|secrets?|passwords?|runtime|"
                                 r"service|instructions|commands|backups?|tmp|temp|bak)(?:[._ -]|$)",
                                 path.name, re.IGNORECASE)):
                raise PermissionError("Runtime files cannot be attached by path")
            root = None
    if root is None:
        path = local_path(path)
    else:
        policy = SandboxPolicy("read-only", False, data_dir, (root,))
        path = workspace_path(policy, str(path), cwd, must_exist=True, write=False)
    if not path.is_file():
        raise PermissionError("Only regular workspace files can be attached by path")
    return path


def filesystem_rules(policy: SandboxPolicy) -> dict[str, list[str]]:
    """Build Windows BaseContainer path rules from trusted roots, never command arguments."""
    grants = _grants(policy)
    data = local_path(policy.data_dir, must_exist=False)
    denied = {data}
    readonly, writable = set(), set()
    # Pre-existing hard links are separate pathnames to the same file. Refuse
    # known sensitive aliases, without recursively crawling a user workspace.
    for name in ("credentials.yaml", "config.yaml", "runtime.db", "runtime.db-wal"):
        local_path(data / name, must_exist=False)
    projects = set(grants)
    if policy.runtime_worker:
        # More-specific MXC path rules override the broad Runtime home deny.
        # Never grant its parent, which can contain other active assignments.
        readonly.add(_empty_worker_directory(policy))
    elif policy.worker_dir is not None:
        projects.add(policy.worker_dir.parents[3])
    if policy.workspace is not None and any(policy.workspace.is_relative_to(root) for root in grants):
        projects.add(workspace_path(policy, str(policy.workspace), policy.workspace,
                                    must_exist=True, write=False))
    for root in grants:
        if not local_path(root).is_dir():
            raise PermissionError("Sandbox workspace roots must be directories")
        (writable if policy.mode == "workspace-write" else readonly).add(root)
        for folder in _RUNTIME:
            if folder.is_relative_to(root):
                if folder.is_relative_to(data):
                    raise PermissionError("A trusted runtime overlaps the protected data directory")
                readonly.add(folder)
    for project in projects:
        denied.update(project / name for name in _PRIVATE)
        # PSEC accepts a missing leaf but rejects a missing parent. Keep the
        # .git node immutable even when it doesn't yet exist or is a worktree file.
        git = local_path(project / ".git", must_exist=False)
        if git.is_dir():
            denied.update(git / name for name in _GIT_PRIVATE)
            local_path(git / "config", must_exist=False)
        for name in ("credentials.yaml", ".env"):
            local_path(project / name, must_exist=False)
        if writable and any(project.is_relative_to(root) for root in grants):
            readonly.update((project / ".git", project / "AGENTS.md"))
    return {"readonlyPaths": sorted(map(str, readonly)), "readwritePaths": sorted(map(str, writable)),
            "deniedPaths": sorted(map(str, denied))}
