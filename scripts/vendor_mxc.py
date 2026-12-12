"""Refresh Aster's signed Windows MXC runtime from the pinned Microsoft NuGet release.

Run on a Windows build machine. Pass --package to use a cached .nupkg.
Only the ProcessContainer DLL and its upstream MIT license are distributed.
The installed runtime never downloads anything or invokes this script.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import urllib.request
import zipfile
from pathlib import Path

VERSION = "1.2.0"
URL = (f"https://api.nuget.org/v3-flatcontainer/microsoft.mxc.sdk/{VERSION}/"
       f"microsoft.mxc.sdk.{VERSION}.nupkg")
PACKAGE_SHA256 = "1edb831d38c7743744c0b4eea0e0be6f58de997012afd1aa3424bd5d926914ac"
DLL_SHA256 = "35f0f151b90c53b5a64bf250c7449b6691bcb3c77ccf879fba828f2a9aae65c8"
LICENSE_SHA256 = "d9a1b1e30d633d5732ea18e3cba9538d293ebc53e1a9e4e96ab739e0c5c4f1cb"
SIGNER = "1D77A9B9E8FE2075D9AD15123257FB90DB0DA4A1"
DESTINATION = Path(__file__).resolve().parents[1] / "src/aster/sandbox/vendor/win-x64"


def verify_payload(target: Path) -> dict:
    """Require the exact Authenticode-verified payload and matching Runtime integration."""
    source = Path(__file__).resolve().parents[1] / "src/aster"
    for name in ("sandbox/__init__.py", "sandbox/native.py", "sandbox/launch.py", "sandbox/policy.py",
                 "sandbox/paths.py", "sandbox/parser.py", "tools/documents.py", "tools/images.py",
                 "tools/process.py", "platform/processes.py"):
        installed = target / "aster" / name
        if not installed.is_file() or installed.read_bytes() != (source / name).read_bytes():
            raise ValueError("Missing or stale Aster command sandbox code")
    vendor_dir = target / "aster/sandbox/vendor/win-x64"
    for name, digest in (("mxc_ffi.dll", DLL_SHA256), ("LICENSE.md", LICENSE_SHA256)):
        path = vendor_dir / name
        if not path.is_file() or path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError("Missing or modified Microsoft MXC distribution file")
    return {"version": VERSION, "dll_sha256": DLL_SHA256, "license_sha256": LICENSE_SHA256}


def probe_install(python: Path, target: Path, version: str, work: Path) -> dict:
    """Run the same probe for a wheel target and the embedded ._pth-isolated runtime."""
    pins = verify_payload(target)
    script = Path(__file__).with_name("installed_delivery_probe.py").resolve()
    with tempfile.TemporaryDirectory(prefix="sandbox-check-", dir=work) as tmp:
        profile = Path(tmp).resolve()
        local, roaming, temp = profile / "Local", profile / "Roaming", profile / "Temp"
        for directory in (local, roaming, temp, profile / "empty-path"):
            directory.mkdir()
        env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR", "SystemDrive", "COMSPEC", "PATHEXT")
               if key in os.environ}
        env.update(
            PATH=str(Path(env["SystemRoot"]) / "System32") if os.name == "nt" else str(profile / "empty-path"),
            TMP=str(temp), TEMP=str(temp), TMPDIR=str(temp), HOME=str(profile), USERPROFILE=str(profile),
            APPDATA=str(roaming), LOCALAPPDATA=str(local), ASTER_DATA_DIR=str(profile / "state"),
            PYTHONPATH=str(target), PYTHONNOUSERSITE="1", PLAYWRIGHT_BROWSERS_PATH=str(local / "browsers"),
            ASTER_DELIVERY_SENTINEL="synthetic-probe",
        )
        result = subprocess.run(
            [str(python), "-B", "-X", "utf8", str(script), str(target), version, "--sandbox"],
            cwd=profile, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=120, check=False,
        )
        if result.returncode:
            raise ValueError("Installed command sandbox verification failed")
        report = json.loads(result.stdout)
    verified = {
        "backend": "mxc", "version": VERSION, "available": report.get("available") is True,
        "status": "verified" if report.get("available") is True else "blocked_unavailable",
        "approved_ledger": True, "doctor": True, "clean_path": True,
    }
    if report != verified or any(type(report[k]) is not type(v) for k, v in verified.items()):
        raise ValueError("Installed command sandbox returned an invalid report")
    return {**pins, **verified}


def _verify_signature(path: Path) -> None:
    if os.name != "nt":
        raise RuntimeError("Authenticode verification requires Windows")
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    check = (
        "$ErrorActionPreference='Stop'; "
        "$signature=Get-AuthenticodeSignature -LiteralPath $env:MXC_SIGNED_BINARY; "
        "if ($signature.Status -ne 'Valid' -or "
        f"$signature.SignerCertificate.Thumbprint -ne '{SIGNER}') {{exit 1}}"
    )
    result = subprocess.run(
        [str(powershell), "-NonInteractive", "-NoLogo", "-NoProfile", "-Command", check],
        env={"SystemRoot": os.environ["SystemRoot"], "MXC_SIGNED_BINARY": str(path)},
        stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=False,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if result.returncode:
        raise ValueError("MXC DLL did not pass Microsoft Authenticode verification")


def vendor(package: Path | None, destination: Path = DESTINATION) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mxc-vendor-", dir=destination.parent) as tmp:
        directory = Path(tmp)
        if package is None:
            package = directory / "mxc.nupkg"
            with urllib.request.urlopen(URL, timeout=90) as response, package.open("xb") as output:
                shutil.copyfileobj(response, output)
        with package.open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != PACKAGE_SHA256:
                raise ValueError("Microsoft.Mxc.Sdk package SHA-256 mismatch")
            source.seek(0)
            with zipfile.ZipFile(source) as archive:
                for name, digest in (
                    ("runtimes/win-x64/native/mxc_ffi.dll", DLL_SHA256), ("LICENSE.md", LICENSE_SHA256),
                ):
                    content = archive.read(name)
                    if hashlib.sha256(content).hexdigest() != digest:
                        raise ValueError(f"Unexpected digest for {name}")
                    (directory / Path(name).name).write_bytes(content)
        _verify_signature(directory / "mxc_ffi.dll")
        destination.mkdir(exist_ok=True)
        for name in ("LICENSE.md", "mxc_ffi.dll"):
            (directory / name).replace(destination / name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path)
    vendor(parser.parse_args().package)
    print(f"Verified and staged Microsoft.Mxc.Sdk {VERSION} (win-x64)")
