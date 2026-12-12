"""Validate named directory policies and bind only the selected one to a run."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

_NAME = re.compile(r"[a-zA-Z0-9\u3400-\u9fff][a-zA-Z0-9\u3400-\u9fff _.-]{0,47}")
_RULES = ("read_only", "read_write", "deny")
_MODES = ("read-only", "workspace-write", "danger-full-access")


def _name(value: str) -> str:
    if (not isinstance(value, str) or not _NAME.fullmatch(value) or value.endswith((".", " "))
            or value.casefold() in {"prototype", "constructor"}):
        raise ValueError("Invalid sandbox profile name")
    return value


def _rule_path(value: str) -> Path:
    # Check spelling before touching the disk. Device names, UNC and traversal
    # must never be probed on behalf of a config file.
    from .paths import _protected, validate_name

    if (not isinstance(value, str) or not 0 < len(value) <= 1024 or value.strip() != value
            or not value.isprintable() or value.startswith("~")):
        raise ValueError("Invalid directory profile path")
    try:
        validate_name(value)
    except PermissionError:
        raise ValueError("Invalid directory profile path") from None
    path = Path(value)
    windows = PureWindowsPath(value)
    if (windows.drive and not path.is_absolute() or path.is_absolute() and Path.home().is_relative_to(path)
            or path.is_absolute() and path.parent == path
            or _protected(windows.parts, write=True)):
        raise ValueError("Directory profiles cannot authorize system or reserved locations")
    return path


def _validate_paths(entries):
    seen = set()
    denied = []
    for path, access in entries:
        if path in seen:
            raise ValueError("A directory may appear only once per sandbox profile")
        seen.add(path)
        if access == "deny":
            denied.append(path)
    if any(path.is_relative_to(parent) for path, access in entries if access != "deny" for parent in denied):
        raise ValueError("A denied sandbox directory cannot be granted by a child rule")


@dataclass(frozen=True, slots=True)
class DirectoryRules:
    """A hashable, immutable copy of a single validated profile."""

    entries: tuple[tuple[Path, str], ...]

    @classmethod
    def parse(cls, value: dict) -> DirectoryRules:
        if not isinstance(value, dict) or value.keys() - set(_RULES):
            raise ValueError("Invalid sandbox profile fields")
        entries = []
        for access in _RULES:
            paths = value.get(access, [])
            if not isinstance(paths, list) or len(entries) + len(paths) > 32:
                raise ValueError("Each sandbox profile supports up to 32 directory rules")
            entries.extend((_rule_path(raw), access) for raw in paths)
        if not entries or (Path("."), "deny") in entries:
            raise ValueError("A sandbox profile needs directory rules and a readable workspace")
        _validate_paths(entries)
        return cls(tuple(entries))

    def mapping(self) -> dict[str, list[str]]:
        return {key: [str(path) for path, access in self.entries if access == key] for key in _RULES}

    def bind(self, workspace: Path) -> tuple[tuple[Path, str], ...]:
        # Absolute and workspace-relative entries can coincide only after
        # binding to a session. A conflict invalidates the policy.
        bound = [(workspace / path, access) for path, access in self.entries]
        _validate_paths(bound)
        if any(workspace.is_relative_to(path) for path, access in bound if access == "deny"):
            raise ValueError("The current workspace is denied by its sandbox profile")
        return tuple(sorted(bound, key=lambda entry: -len(entry[0].parts)))


def mode_settings(value: dict) -> dict:
    mode = value.get("mode", "workspace-write")
    if mode not in _MODES:
        raise ValueError("sandbox.mode must be read-only, workspace-write or danger-full-access")
    network = value.get("network_access", mode == "danger-full-access")
    if type(network) is not bool:
        raise ValueError("sandbox.network_access must be a boolean")
    if mode == "danger-full-access" and not network:
        raise ValueError("danger-full-access cannot enforce disabled networking")
    return {"mode": mode, "network_access": network}


def operator_sandbox(value: dict) -> dict:
    """Only the authenticated settings form and global configuration own profiles."""
    if not isinstance(value, dict) or value.keys() - {"mode", "network_access", "profile", "profiles", "filesystem"}:
        raise ValueError("Invalid sandbox configuration")
    result = mode_settings(value)
    profiles = value.get("profiles", {})
    # Also accept an inline filesystem table in a handwritten global config.
    if "filesystem" in value:
        if "profiles" in value or "profile" not in value:
            raise ValueError("An inline filesystem policy requires one named sandbox profile")
        profiles = {_name(value["profile"]): value["filesystem"]}
    if not isinstance(profiles, dict) or len(profiles) > 16:
        raise ValueError("Up to 16 sandbox profiles can be configured")
    if profiles:
        result["profiles"] = {_name(key): DirectoryRules.parse(rules).mapping() for key, rules in profiles.items()}
        if len({key.casefold() for key in profiles}) != len(profiles):
            raise ValueError("Sandbox profile names must be unique")
    if "profile" in value:
        profile = _name(value["profile"])
        if profile not in profiles or result["mode"] == "danger-full-access":
            raise ValueError("A named sandbox profile requires a matching definition and a restricted mode")
        result["profile"] = profile
    return result


def active_sandbox(value: dict) -> dict:
    """Strip unused profiles before snapshotting, delegation or authorization."""
    if isinstance(value, dict) and "directories" in value:
        if value.keys() - {"mode", "network_access", "profile", "directories"}:
            raise ValueError("Invalid captured sandbox profile")
        value = {**value, "filesystem": value["directories"]}
        del value["directories"]
    settings = operator_sandbox(value)
    profiles = settings.pop("profiles", {})
    if "profile" in settings:
        settings["directories"] = profiles[settings["profile"]]
    return settings


def trusted_sandbox_roots(settings: dict, workspace: Path) -> list[Path]:
    """Explicit allowed_roots take precedence over profile directory grants."""
    from .paths import local_path

    sandbox = operator_sandbox(settings.get("sandbox", {}))
    if not sandbox.get("profile"):
        return [Path(value).resolve() for value in settings.get("allowed_roots", [workspace])]
    try:
        roots = [local_path(Path(raw), must_exist=False) for raw in settings.get("allowed_roots", [workspace])]
        profile = DirectoryRules.parse(sandbox["profiles"][sandbox["profile"]])
        entries = profile.bind(workspace)
        if "allowed_roots" not in settings:
            # A workspace-relative rule never grants an external root. Avoid
            # expanding the workspace to its ancestor when using subfolders.
            for path, access in reversed(entries):
                if (access != "deny" and not workspace.is_relative_to(path)
                        and not any(path.is_relative_to(root) for root in roots)):
                    roots.append(local_path(path, must_exist=False))
        return roots
    except OSError:
        raise ValueError("Sandbox profile roots must be canonical local directories") from None


def validate_profile_targets(settings: dict, data_dir: Path) -> None:
    """Check absolute grants before an operator commits a new configuration.

    Relative directories are bound later to the authorized session workspace.
    No management read calls this function or touches profile destinations.
    """
    from .paths import _RUNTIME, local_path

    sandbox = operator_sandbox(settings.get("sandbox", {}))
    if not sandbox.get("profile"):
        return
    try:
        roots = [local_path(Path(raw), must_exist=False) for raw in settings.get("allowed_roots", [])]
        profile = DirectoryRules.parse(sandbox["profiles"][sandbox["profile"]])
        for path, access in profile.entries:
            if not path.is_absolute():
                continue
            if (access != "deny" and roots
                    and not any(path.is_relative_to(root) or root.is_relative_to(path) for root in roots)):
                raise ValueError("Directory is not in the configured sandbox scope")
            if (path.is_relative_to(data_dir) or any(path.is_relative_to(folder) for folder in _RUNTIME)):
                raise ValueError("Directory is not an eligible sandbox workspace")
            if local_path(path, must_exist=False).exists() and not path.is_dir():
                raise ValueError("Directory profiles require directories")
    except OSError:
        raise ValueError("Directory profiles require canonical local directories") from None
