"""Retire unchanged Aster wheel files after a successful in-place Windows upgrade."""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import os
import re
import stat
import sys
from contextlib import suppress
from pathlib import Path

# SHA-256 of each installed RECORD, taken from the published Windows installers.
# An arbitrary CSV under site-packages must never be allowed to nominate deletions.
PREVIOUS_RECORDS = {
    "0.1.21": "2dfe6ecfbb6a7b706fbcd644769335a565cac9e4bbe2e59ab2fcf3884ffc36c7",
    "0.1.22": "75fcbe83f3ed83462cc9fbf342517c418f982668a5a45b1f803b51cb8fcebf0e",
}
_METADATA = {"INSTALLER", "METADATA", "REQUESTED", "WHEEL", "entry_points.txt"}
_ASSET = re.compile(r"aster/web/static/assets/[A-Za-z0-9_.-]+\.(?:js|css)")
_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_MAX_RECORD = 1_048_576


def _regular(path: Path) -> os.stat_result:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or path.resolve(strict=True) != path.absolute()):
        raise ValueError("Unverified installed file")
    return info


def _record(path: Path, expected: str | None) -> dict[str, tuple[str, str]]:
    if _regular(path).st_size > _MAX_RECORD:
        raise ValueError("Oversized package record")
    data = path.read_bytes()
    if expected is not None and hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("Package record changed")
    rows = {}
    for name, digest, size in csv.reader(io.StringIO(data.decode("utf-8")), strict=True):
        if not name or name in rows:
            raise ValueError("Ambiguous package record")
        rows[name] = (digest, size)
    if rows.get(path.parent.name + "/RECORD") != ("", ""):
        raise ValueError("Missing package identity")
    return rows


def _matches(path: Path, digest: str, size: str) -> bool:
    info = _regular(path)
    if str(info.st_size) != size:
        return False
    with path.open("rb") as source:
        actual = hashlib.file_digest(source, "sha256").digest()
    return ("sha256=" + base64.urlsafe_b64encode(actual).decode().rstrip("=") == digest
            and os.path.samestat(info, _regular(path)))


def cleanup(resources: Path, version: str, *, expected_record: str | None = None) -> int:
    """Leave unknown versions, changed files, aliases and unrelated directories alone."""
    if not _VERSION.fullmatch(version):
        return 0
    site = resources / "runtime" / "Lib" / "site-packages"
    current = site / f"aster_runtime-{version}.dist-info" / "RECORD"
    try:
        keep = {name.casefold() for name in _record(current, expected_record)}
    except (OSError, ValueError, RuntimeError, csv.Error):
        return 0

    removed = 0
    for prior, pin in PREVIOUS_RECORDS.items():
        if tuple(map(int, prior.split("."))) >= tuple(map(int, version.split("."))):
            continue
        folder = f"aster_runtime-{prior}.dist-info"
        record = site / folder / "RECORD"
        try:
            rows = _record(record, pin)
        except (OSError, ValueError, RuntimeError, csv.Error):
            continue
        metadata = {folder + "/" + name for name in _METADATA}
        for name, (digest, size) in rows.items():
            if name.casefold() in keep or (name not in metadata and not _ASSET.fullmatch(name)):
                continue
            path = site / name
            with suppress(OSError, ValueError, RuntimeError):
                if _matches(path, digest, size):
                    path.unlink()
                    removed += 1
        # The record does not contain its own digest. Recheck the pinned copy last.
        if (folder + "/RECORD").casefold() not in keep:
            with suppress(OSError, ValueError, RuntimeError):
                if (_regular(record).st_size <= _MAX_RECORD
                        and hashlib.sha256(record.read_bytes()).hexdigest() == pin):
                    record.unlink()
                    removed += 1
                    record.parent.rmdir()  # Only succeeds for an empty directory.
    return removed


if __name__ == "__main__":
    directory = Path(__file__).absolute().parent
    if (len(sys.argv) != 3 or directory.name != "resources"
            or Path(sys.executable) != directory / "runtime" / "python.exe"
            or not re.fullmatch(r"[0-9a-f]{64}", sys.argv[2])):
        sys.exit(2)
    cleanup(directory, sys.argv[1], expected_record=sys.argv[2])
