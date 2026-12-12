"""Installation checks for the command sandbox in a disposable package tree."""
import json
import os
import shutil
import sys
from pathlib import Path

import pytest
import vendor_mxc
from package_desktop import validate_runtime

import aster


@pytest.fixture
def installed(tmp_path):
    runtime = tmp_path / "relocated runtime"
    package = runtime / "Lib/site-packages/aster"
    shutil.copytree(Path(aster.__file__).parent, package,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))
    for name in ("python.exe", "python3.dll", "python312.dll", "python312._pth", "Lib/os.py", "LICENSE.txt"):
        (runtime / name).touch()
    return runtime


def manifest(runtime, *, available=True):
    metadata = {
        "schema_version": 1, "platform": "win-amd64", "aster_version": aster.__version__,
        "packages": {"test": {}}, "wheel_sha256": "a" * 64,
        "command_sandbox": {
            "version": vendor_mxc.VERSION, "backend": "mxc", "available": available,
            "status": "verified" if available else "blocked_unavailable",
            "clean_path": True, "approved_ledger": True, "doctor": True,
            "dll_sha256": vendor_mxc.DLL_SHA256, "license_sha256": vendor_mxc.LICENSE_SHA256,
        },
    }
    (runtime / "runtime-manifest.json").write_text(json.dumps(metadata), encoding="utf-8")
    return metadata


def test_installed_command_sandbox_with_clean_profile_and_path(installed, tmp_path, monkeypatch):
    target = installed / "Lib/site-packages"
    monkeypatch.setenv("DEEPSEEK_API_KEY", "synthetic-host-value")
    monkeypatch.setenv("ASTER_HOME", str(tmp_path / "forbidden-state"))
    report = vendor_mxc.probe_install(Path(sys.executable), target, aster.__version__, tmp_path)
    assert report == manifest(installed, available=report["available"])["command_sandbox"]
    assert not (tmp_path / "forbidden-state").exists()
    if os.name != "nt":
        assert report["status"] == "blocked_unavailable"


@pytest.mark.parametrize("available", [True, False])
def test_runtime_packaging_checks_both_supported_and_unavailable_hosts(installed, available):
    metadata = manifest(installed, available=available)
    validate_runtime(installed, aster.__version__)
    metadata["command_sandbox"]["approved_ledger"] = False
    (installed / "runtime-manifest.json").write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(ValueError, match="sandbox verification"):
        validate_runtime(installed, aster.__version__)


@pytest.mark.parametrize("file", [
    "native.py", "policy.py", "launch.py", "parser.py", "vendor/win-x64/LICENSE.md", "vendor/win-x64/mxc_ffi.dll",
])
def test_invalid_mxc_payload_cannot_be_packaged(installed, file):
    manifest(installed)
    path = installed / "Lib/site-packages/aster/sandbox" / file
    path.write_bytes(b"unexpected payload")
    with pytest.raises(ValueError, match="sandbox code|MXC distribution"):
        validate_runtime(installed, aster.__version__)
