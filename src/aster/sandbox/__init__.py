"""Runtime-owned command sandbox policies and execution backends."""

from .policy import SandboxPolicy, cap_sandbox, narrow_sandbox, normalize_sandbox

__all__ = ["SandboxPolicy", "cap_sandbox", "narrow_sandbox", "normalize_sandbox", "sandbox_status"]


def sandbox_status() -> dict:
    """Only report public offline capabilities, even if the backend cannot be imported."""
    try:
        from .native import native_probe
        status = native_probe()
        return {key: status[key] for key in ("available", "backend", "version", "reason")}
    except Exception:  # noqa: BLE001 - never return loader errors or block unrelated settings
        return {"available": False, "backend": "mxc", "version": "1.2.0",
                "reason": "Windows MXC capability check failed. Check the Aster installation."}
