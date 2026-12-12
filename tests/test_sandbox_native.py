"""Offline contract checks and real MXC tests against isolated Windows fixtures."""
import ctypes
import hashlib
import json
import os
import socket
import subprocess
import sys
import sysconfig
import time
from pathlib import Path

import psutil
import pytest
import vendor_mxc

from aster.sandbox import native


def request(tmp_path, script):
    work = tmp_path / "工作 area"
    work.mkdir(exist_ok=True)
    system = os.environ.get("SystemRoot", "C:\\Windows")
    python = Path(sys.base_prefix) / "python.exe"
    return {
        "version": "1.0.0", "containment": "processcontainer",
        "telemetry": {"enabled": False}, "fallback": {"allowDaclMutation": False},
        "process": {
            "commandLine": subprocess.list2cmdline([str(python), "-I", "-B", "-S", "-c", script]),
            "cwd": str(work), "env": [f"SystemRoot={system}", f"SystemDrive={system[:2]}",
                                      f"LOCALAPPDATA={work}", f"TEMP={work}", f"TMP={work}"],
            "timeout": 15000, "inheritDefaultEnv": False,
        },
        "network": {"egress": {"default": "deny"}, "ingress": {"default": "deny", "hostLoopback": "deny"}},
        "filesystem": {"readwritePaths": [str(work)], "readonlyPaths": [sys.base_prefix],
                       "deniedPaths": [str(work / "private")]},
        "ui": {"disable": True, "clipboard": "none", "injection": False},
    }


def test_distributed_binary_and_license_are_pinned():
    assert native._VERSION == vendor_mxc.VERSION
    assert hashlib.sha256(native._DLL_PATH.read_bytes()).hexdigest() == native._DLL_SHA256 == vendor_mxc.DLL_SHA256
    license = native._DLL_PATH.with_name("LICENSE.md").read_bytes()
    assert hashlib.sha256(license).hexdigest() == vendor_mxc.LICENSE_SHA256
    assert b"Microsoft Corporation" in license and b"MIT License" in license
    if (os.name == "nt" and sysconfig.get_platform() == "win-amd64"
            and sys.getwindowsversion().product_type == 1 and sys.getwindowsversion().build >= 26100):
        # The supported Windows client family must load the bundled signed DLL.
        assert native._sdk().mxc_version().decode("ascii") == native._VERSION


def test_vendor_rejects_changed_package_before_replacement(tmp_path):
    package = tmp_path / "changed.nupkg"
    package.write_bytes(b"not the official release")
    with pytest.raises(ValueError, match="SHA-256"):
        vendor_mxc.vendor(package, tmp_path / "vendor")
    assert not (tmp_path / "vendor").exists()


def test_probe_and_failed_load_are_sanitized(monkeypatch, tmp_path):
    def broken():
        raise OSError("synthetic-sensitive-path")

    monkeypatch.setattr(native, "_sdk", broken)
    info = native.native_probe()
    assert info == {"available": False, "version": "1.2.0", "backend": "mxc", "reason": native._UNAVAILABLE}
    with pytest.raises(native.NativeSandboxError) as failure:
        native.spawn(request(tmp_path, "synthetic-sensitive-argument"))
    assert not failure.value.started and "synthetic-sensitive" not in str(failure.value)


def test_mismatched_binary_is_not_loaded(monkeypatch, tmp_path):
    dll = tmp_path / "mxc_ffi.dll"
    dll.write_bytes(b"corrupted")
    monkeypatch.setattr(native, "_DLL_PATH", dll)
    monkeypatch.setattr(native, "_library", None)
    monkeypatch.setattr(ctypes, "CDLL", lambda *_a, **_kw: pytest.fail("attempted to map invalid binary"))
    assert not native.native_probe()["available"]
    with pytest.raises(native.NativeSandboxError) as failure:
        native.spawn(request(tmp_path, "raise SystemExit(0)"))
    assert not failure.value.started


@pytest.mark.parametrize("mutation", [
    {"containment": "wslc"}, {"version": "bad"}, {"telemetry": {"enabled": True}},
    {"fallback": {"allowDaclMutation": True}}, {"process": {"inheritDefaultEnv": True}},
])
def test_invalid_envelope_rejected_without_loading_runtime(monkeypatch, tmp_path, mutation):
    monkeypatch.setattr(native, "_sdk", lambda: pytest.fail("unexpected native call"))
    with pytest.raises(native.NativeSandboxError) as failure:
        native.spawn(request(tmp_path, "pass") | mutation)
    assert not failure.value.started


@pytest.mark.parametrize(("status", "operation", "started"), [
    (4, b"", False), (11, b"", False), (12, b"CreateProcessSecurityEnvironment", False),
    (12, b"CreateProcessSecurityEnvironment (untrusted details)", True), (12, b"", True), (102, b"", True),
])
def test_cancel_between_probe_and_dispatch_and_unknown_native_failure(
    monkeypatch, tmp_path, status, operation, started
):
    events = []
    stage = ctypes.create_string_buffer(operation)
    description = ctypes.create_string_buffer(b"CreateProcessSecurityEnvironment secret command")

    class FakeDll:
        def mxc_probe_request_json(self, payload):
            events.append("probe")
            return json.dumps({
                "tier": "base-container", "needsDaclAugmentation": False,
                "probes": {"baseContainerApiPresent": True, "baseContainerSupportsDenyPaths": True},
            }).encode()

        def mxc_string_free(self, ptr):
            events.append("freed")

        def mxc_spawn_json(self, payload, experimental, handle, error):
            assert not experimental
            detail = ctypes.cast(error, ctypes.POINTER(native._ErrorDetail)).contents
            detail.operation = ctypes.addressof(stage)
            detail.message = ctypes.addressof(description)
            events.append("spawn")
            return status

        def mxc_error_detail_free(self, detail):
            events.append("detail_freed")

    monkeypatch.setattr(native, "_sdk", FakeDll)
    with pytest.raises(native.NativeSandboxError) as failure:
        native.spawn(request(tmp_path, "do not run"), cancelled=lambda: bool(events))
    assert events == ["probe", "freed"] and not failure.value.started
    with pytest.raises(native.NativeSandboxError) as failure:
        native.spawn(request(tmp_path, "secret command"))
    assert failure.value.started is started and "secret command" not in str(failure.value)
    assert events.count("spawn") == events.count("detail_freed") == 1


@pytest.mark.parametrize("response", [b"[]", b"{", b'{"tier":"wrong"}', b'{"probes":null}'])
def test_malformed_backend_probe_never_attempts_dispatch(monkeypatch, tmp_path, response):
    freed = []

    class InvalidBackend:
        def mxc_probe_request_json(self, payload):
            return response

        def mxc_string_free(self, ptr):
            freed.append(ptr)

        def mxc_spawn_json(self, *args):
            pytest.fail("the invalid probe must prevent dispatch")

    monkeypatch.setattr(native, "_sdk", InvalidBackend)
    assert not native.native_probe()["available"]
    with pytest.raises(native.NativeSandboxError) as failure:
        native.spawn(request(tmp_path, "sensitive argument"))
    assert not failure.value.started and "sensitive" not in str(failure.value)
    assert freed == [response, response]


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Windows ProcessContainer integration")
def test_native_stdio_identity_files_environment_and_loopback(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTER_NATIVE_TEST_SENTINEL", "fake")
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        server.settimeout(0.1)
        cmd = request(tmp_path, f"""
import os, pathlib, socket, sys
print(os.getpid(), flush=True)
assert 'ASTER_NATIVE_TEST_SENTINEL' not in os.environ
for name in ['private', '../outside']:
    try: pathlib.Path(name).read_text()
    except PermissionError: pass
    else: raise RuntimeError('unexpected read grant')
with socket.socket() as s:
    s.settimeout(1)
    assert s.connect_ex(('127.0.0.1', {server.getsockname()[1]})) == 10013
assert sys.stdin.read() == ''
pathlib.Path('allowed.txt').write_text('OK')
print('error-channel', file=sys.stderr)
sys.exit(23)
""")
        work = Path(cmd["process"]["cwd"])
        (work / "private").write_text("protected")
        (tmp_path / "outside").write_text("outside")
        if not native.native_probe()["available"]:
            with pytest.raises(native.NativeSandboxError) as failure:
                native.spawn(cmd)
            assert not failure.value.started and not (work / "allowed.txt").exists()
            return
        child = native.spawn(cmd)
        try:
            assert child.wait() == 23, child.stderr.read()
            assert child.poll() == 23 and int(child.stdout.read()) == child.pid
            assert child.stderr.read().strip() == b"error-channel"
            assert (work / "allowed.txt").read_text() == "OK"
            with pytest.raises(TimeoutError):
                server.accept()
        finally:
            child.close()
            child.close()
        assert child.stdout.closed and child.stderr.closed


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Windows ProcessContainer integration")
@pytest.mark.parametrize("stop", ["kill", "close", "exit"])
def test_native_reclaims_descendants(tmp_path, stop):
    if not native.native_probe()["available"]:
        pytest.skip("This Windows installation lacks native ProcessContainer support")
    cmd = request(tmp_path, """
import pathlib, subprocess, sys, time
child = subprocess.Popen([sys.executable, '-I', '-B', '-S', '-c', 'import time; time.sleep(30)'])
pathlib.Path('child.pid').write_text(str(child.pid))
""" + ("time.sleep(30)" if stop != "exit" else ""))
    marker = Path(cmd["process"]["cwd"]) / "child.pid"
    process = native.spawn(cmd)
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (marker.exists() and marker.stat().st_size):
            time.sleep(0.02)
        assert marker.exists()
        pid = int(marker.read_text())
        if stop == "exit":
            assert process.wait() == 0
        else:
            assert psutil.pid_exists(pid) and process.poll() is None
            if stop == "kill":
                process.kill()
                process.wait()
    finally:
        process.close()
    assert not psutil.pid_exists(process.pid) and not psutil.pid_exists(pid)
