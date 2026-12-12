"""Exercise in-place upgrades using synthetic wheel records in a disposable layout."""
import base64
import csv
import hashlib
import importlib.util
import os
from pathlib import Path

import pytest

CURRENT = "0.1.23"
PREVIOUS = "0.1.22"
ASSETS = "aster/web/static/assets"
SHARED = f"{ASSETS}/shared-Xy012345.js"
STALE = f"{ASSETS}/index-Old12345.js"
METADATA = ("INSTALLER", "METADATA", "REQUESTED", "WHEEL", "entry_points.txt")


def _dist(version):
    return f"aster_runtime-{version}.dist-info"


def _row(name, data):
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode("ascii").rstrip("=")
    return name, f"sha256={digest}", len(data)


def _install(site, version, assets, *, extra_rows=()):
    prefix = _dist(version)
    files = {f"{prefix}/{name}": b"" if name == "REQUESTED" else name.encode() for name in METADATA}
    files.update(assets)
    for name, content in files.items():
        path = site / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    record = site / prefix / "RECORD"
    with record.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerows(_row(k, v) for k, v in sorted(files.items()))
        writer.writerows(extra_rows)
        writer.writerow((f"{prefix}/RECORD", "", ""))
    return record


@pytest.fixture
def installation(tmp_path, monkeypatch):
    path = Path(__file__).resolve().parents[1] / "desktop" / "upgrade.py"
    spec = importlib.util.spec_from_file_location("desktop_upgrade", path)
    upgrade = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(upgrade)
    monkeypatch.setattr(upgrade, "PREVIOUS_RECORDS", {})
    resources = tmp_path / "resources"
    site = resources / "runtime/Lib/site-packages"
    return upgrade, resources, site


def _trusted(upgrade, site, version=PREVIOUS, files=None, **kwargs):
    record = _install(site, version, files or {STALE: b"old script"}, **kwargs)
    upgrade.PREVIOUS_RECORDS[version] = hashlib.sha256(record.read_bytes()).hexdigest()
    return record


def _contents(root):
    return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_upgrade_removes_only_superseded_unchanged_files_once(installation):
    upgrade, resources, site = installation
    old_css = f"{ASSETS}/index-Old12345.css"
    edited = f"{ASSETS}/chunk-Edit1234.js"
    retained = {SHARED: b"shared", "aster/web/static/index.html": b"page",
                f"{ASSETS}/map-Old12345.js.map": b"map", f"{ASSETS}/nested/index-Old12345.js": b"nested"}
    record = _trusted(upgrade, site, files={STALE: b"old script", edited: b"original", **retained})
    earlier = _trusted(upgrade, site, "0.1.21", {old_css: b"old styles"})
    _install(site, "0.1.20", {f"{ASSETS}/unknown-Retain01.js": b"unverified release"})
    current = _install(site, CURRENT, {SHARED: b"shared", f"{ASSETS}/index-New12345.js": b"active"})
    retained.update({edited: b"modified", f"{ASSETS}/local-Copy1234.css": b"user styles",
                     f"{_dist(PREVIOUS)}/WHEEL": b"local", f"{_dist(PREVIOUS)}/note.txt": b"private"})
    for name, content in retained.items():
        (site / name).write_bytes(content)
    before = _contents(site)
    obsolete = {site / STALE, site / old_css, earlier, record}
    obsolete.update(r.parent / name for r in (earlier, record) for name in METADATA
                    if r != record or name != "WHEEL")
    pin = hashlib.sha256(before[current]).hexdigest()
    assert upgrade.cleanup(resources, CURRENT, expected_record=pin) == len(obsolete)
    assert all(not p.exists() for p in obsolete)
    assert current.read_bytes() == before[current] and record.parent.is_dir()
    assert _contents(site) == {p: content for p, content in before.items() if p not in obsolete}
    assert upgrade.cleanup(resources, CURRENT) == 0


@pytest.mark.parametrize("fault", ["no_current", "invalid_csv", "invalid_encoding", "no_previous",
                                    "untrusted", "changed_record"])
def test_invalid_or_untrusted_records_leave_files_untouched(installation, fault):
    upgrade, resources, site = installation
    previous = _trusted(upgrade, site)
    current = _install(site, CURRENT, {SHARED: b"current"})
    if fault == "no_current":
        current.unlink()
    elif fault == "invalid_csv":
        current.write_bytes(b"not,a,valid,row\r\n")
    elif fault == "invalid_encoding":
        current.write_bytes(b"\xff\xff\xff")
    elif fault == "no_previous":
        previous.unlink()
    elif fault == "untrusted":
        upgrade.PREVIOUS_RECORDS.clear()
    else:
        previous.write_bytes(previous.read_bytes().replace(b"\r\n", b"\n"))
    before = _contents(site)
    assert upgrade.cleanup(resources, CURRENT) == 0
    assert _contents(site) == before


def test_replaced_current_manifest_cannot_authorize_cleanup(installation):
    upgrade, resources, site = installation
    _trusted(upgrade, site)
    current = _install(site, CURRENT, {SHARED: b"original"})
    expected = hashlib.sha256(current.read_bytes()).hexdigest()
    _install(site, CURRENT, {SHARED: b"different valid manifest"})
    before = _contents(site)
    assert upgrade.cleanup(resources, CURRENT, expected_record=expected) == 0
    assert _contents(site) == before


def test_even_a_pinned_record_cannot_target_unrelated_paths(installation):
    upgrade, resources, site = installation
    _install(site, CURRENT, {SHARED: b"current"})
    unrelated = {site.parent / "other.js": b"adjacent", site / "aster/web/static/outside.js": b"page script",
                 site / _dist("0.1.20") / "METADATA": b"other version"}
    for path, data in unrelated.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    rows = [_row("../other.js", b"adjacent"), _row(str(site.parent / "other.js"), b"adjacent"),
            _row(f"{ASSETS}/../outside.js", b"page script"), _row(f"{_dist('0.1.20')}/METADATA", b"other version")]
    _trusted(upgrade, site, extra_rows=rows)
    upgrade.cleanup(resources, CURRENT)
    assert all(path.read_bytes() == data for path, data in unrelated.items())


@pytest.mark.parametrize("redirect", [ASSETS, _dist(PREVIOUS)])
def test_cleanup_never_follows_a_directory_link(installation, tmp_path, redirect):
    upgrade, resources, site = installation
    outside = tmp_path / "unrelated"
    outside.mkdir()
    link = site / redirect
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(outside), str(link))
        else:
            link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("This filesystem cannot create a directory link")
    try:
        _trusted(upgrade, site)
        _install(site, CURRENT, {SHARED: b"current"})
        before = {p: p.read_bytes() for p in outside.iterdir()}
        upgrade.cleanup(resources, CURRENT)
        assert link.exists() and before
        assert {p: p.read_bytes() for p in outside.iterdir()} == before
    finally:
        if link.is_junction():
            link.rmdir()
        elif link.is_symlink():
            link.unlink()
