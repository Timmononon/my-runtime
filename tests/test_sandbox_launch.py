import asyncio
import dataclasses
import json
import os
import select
import socket
import stat
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

import pytest

from aster.sandbox.launch import _allowed_git_config, prepare_launch
from aster.sandbox.native import native_probe
from aster.sandbox.paths import local_path
from aster.sandbox.policy import SandboxPolicy

pytestmark = [pytest.mark.windows, pytest.mark.skipif(os.name != "nt", reason="Windows launch policy")]


@pytest.fixture
def policy(tmp_path):
    data = tmp_path / "state"
    data.mkdir()
    root = tmp_path / "project with spaces 工作区"
    root.mkdir()
    return SandboxPolicy("workspace-write", False, data, (root,))


def _short_directory(directory):
    import ctypes

    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetShortPathNameW(str(directory), buffer, len(buffer))
    if not 0 < length < len(buffer) or Path(buffer.value) == directory:
        pytest.skip("This temporary volume does not provide Windows 8.3 names")
    assert os.path.samestat(Path(buffer.value).lstat(), directory.lstat())
    return Path(buffer.value)


def test_short_system_temp_expands_only_for_the_private_scratch_directory(policy, tmp_path, monkeypatch):
    profile = tmp_path / "runneradmin test profile"
    temp_root = profile / "AppData/Local/Temp"
    temp_root.mkdir(parents=True)
    alias = _short_directory(profile) / "AppData/Local/Temp"
    monkeypatch.setattr("aster.sandbox.launch.tempfile.gettempdir", lambda: str(alias))
    with pytest.raises(PermissionError, match="aliases"):
        local_path(alias)
    with prepare_launch(policy, ["cmd"], policy.roots[0], {}, 2) as request:
        env = dict(line.split("=", 1) for line in request["process"]["env"])
        generated = Path(env["TEMP"])
        assert generated.is_dir() and generated.parent == temp_root
        assert generated == Path(env["TMP"]) == Path(env["TMPDIR"])
        assert set(request["filesystem"]["readwritePaths"]) == {str(policy.roots[0]), str(generated)}
    assert not generated.exists()
    with pytest.raises(PermissionError, match="aliases"):
        local_path(alias)


@pytest.mark.parametrize("scope", ["project", "state"])
def test_short_system_temp_cannot_mask_overlap_with_a_protected_scope(policy, monkeypatch, scope):
    parent = (policy.roots[0] if scope == "project" else policy.data_dir) / "temporary scratch directory"
    parent.mkdir()
    alias = _short_directory(parent)
    monkeypatch.setattr("aster.sandbox.launch.tempfile.gettempdir", lambda: str(alias))
    with pytest.raises(PermissionError, match="overlaps"), prepare_launch(policy, ["cmd"], policy.roots[0], {}, 2):
        pytest.fail("Short temporary path hid a protected scope")
    assert not list(parent.iterdir())


def test_short_system_temp_rejects_junction_before_expansion(policy, tmp_path, monkeypatch):
    import _winapi

    profile = tmp_path / "runneradmin test profile"
    profile.mkdir()
    alias = _short_directory(profile) / "temp"
    target = tmp_path / "unrelated"
    target.mkdir()
    junction = profile / "temp"
    _winapi.CreateJunction(str(target), str(junction))
    try:
        monkeypatch.setattr("aster.sandbox.launch.tempfile.gettempdir", lambda: str(alias))
        with pytest.raises(PermissionError, match="reparse"), prepare_launch(policy, ["cmd"], policy.roots[0], {}, 2):
            pytest.fail("A temporary junction was accepted")
        assert not list(target.iterdir())
    finally:
        junction.rmdir()


def test_request_uses_only_explicit_environment_and_isolated_temporary_files(policy, monkeypatch):
    cwd, = policy.roots
    monkeypatch.setenv("ASTER_HOST_ONLY", "not-for-commands")
    monkeypatch.setenv("HTTPS_PROXY", "http://example.invalid")
    monkeypatch.setenv("PATH", str(cwd))
    (cwd / "powershell.exe").write_text("untrusted")
    with prepare_launch(policy, ["powershell", "-NoProfile"], cwd, {"TestFlag": "value"}, 3.125) as request:
        process = request["process"]
        env = dict(item.split("=", 1) for item in process["env"])
        assert env["TestFlag"] == "value" and process["timeout"] == 3125
        assert not process["inheritDefaultEnv"] and "ASTER_HOST_ONLY" not in env and "HTTPS_PROXY" not in env
        assert str(cwd) not in env["PATH"] and str(cwd) not in process["commandLine"]
        assert request["network"]["egress"]["default"] == "deny"
        temp = Path(env["TEMP"])
        assert temp.is_dir() and temp != cwd and temp != policy.data_dir
        assert set(request["filesystem"]["readwritePaths"]) == {str(cwd), str(temp)}
        import _winapi
        target = cwd / "retained"
        target.write_text("keep")
        _winapi.CreateJunction(str(cwd), str(temp / "linked"))
        protected = temp / "readonly"
        protected.write_text("temporary")
        protected.chmod(stat.S_IREAD)
    assert not temp.exists() and target.read_text() == "keep"
    reader = dataclasses.replace(policy, mode="read-only", network_access=True)
    with prepare_launch(reader, [sys.executable, "-V"], cwd, None, 5) as second:
        assert second["network"] == {"ingress": {"default": "deny", "hostLoopback": "deny"},
                                     "egress": {"default": "allow"}}
        assert len(second["filesystem"]["readwritePaths"]) == 1
        assert str(temp) not in second["filesystem"]["readwritePaths"]
        assert str(cwd) in second["filesystem"]["readonlyPaths"]


@pytest.mark.parametrize("failure", ["locked", "readonly-link"])
def test_cleanup_never_alters_external_attributes_or_hides_failures(policy, tmp_path, monkeypatch, failure):
    scratch = tmp_path / "isolated"
    scratch.mkdir()
    monkeypatch.setattr("aster.sandbox.launch.tempfile.gettempdir", lambda: str(scratch))
    outside = policy.roots[0] / "retained"
    outside.write_text("keep")
    with ExitStack() as stack:
        with (
            pytest.raises(OSError, match=r"^Sandbox temporary files could not be removed\.$"),
            prepare_launch(policy, ["cmd"], policy.roots[0], {}, 5) as request,
        ):
            temp = Path(request["filesystem"]["readwritePaths"][-1])
            path = temp / "private"
            if failure == "locked":
                stack.enter_context(path.open("wb"))
            else:
                outside.chmod(stat.S_IREAD)
                path.hardlink_to(outside)
        assert outside.read_text() == "keep"
        if failure == "readonly-link":
            assert outside.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
            outside.chmod(stat.S_IWRITE)


@pytest.mark.parametrize("key", ["Path", "ASTER_HOME", "systemroot", "HOME", "a=b", "PYTHONPATH",
                                "HTTP_PROXY", "PSModulePath", "provider_TOKEN"])
def test_reject_environment_override_without_echo(policy, key):
    with pytest.raises(PermissionError) as error, prepare_launch(
        policy, ["cmd"], policy.roots[0], {key: "synthetic-value"}, 1
    ):
        pytest.fail("Reserved environment was accepted")
    assert "synthetic-value" not in str(error.value)


def test_program_path_never_grants_a_directory(policy):
    root, = policy.roots
    application = root / "local/tool.exe"
    application.parent.mkdir()
    application.touch()
    with prepare_launch(policy, [str(application)], root, {}, 1) as request:
        for paths in request["filesystem"].values():
            assert str(application.parent) not in paths
    outside = root.parent / "other/tool.exe"
    outside.parent.mkdir()
    outside.touch()
    for path in (str(outside), r"\\example.invalid\share\program.exe", "wsl", "wsl.exe", "py.exe"):
        with pytest.raises(PermissionError), prepare_launch(policy, [path], root, {}, 5):
            pytest.fail("Executable outside trusted installations and workspace was accepted")


def test_git_config_is_locked_only_for_an_exact_plain_core_file(policy):
    root, = policy.roots
    config = root / ".git/config"
    config.parent.mkdir()
    plain = b"[core]\r\n\trepositoryformatversion = 0\r\n\tbare = false\r\n"
    config.write_bytes(plain)
    with prepare_launch(policy, ["cmd"], root, {}, 10) as request:
        assert str(config) not in request["filesystem"]["deniedPaths"]
        assert str(config.parent) in request["filesystem"]["readonlyPaths"]
        with pytest.raises(PermissionError):
            config.write_text("changed")
    for extra in (b"[remote \"origin\"]\nurl = example\n", b"filemode=true # comment", b"hooksPath = path",
                  b"\0", b" " * 4096):
        config.write_bytes(plain + extra)
        with prepare_launch(policy, ["cmd"], root, {}, 10) as request:
            assert str(config) in request["filesystem"]["deniedPaths"]
    config.unlink()
    config.parent.rmdir()
    config.parent.write_text(f"gitdir: {policy.data_dir}")
    with prepare_launch(policy, ["cmd"], root, {}, 10) as request:
        assert str(policy.data_dir) in request["filesystem"]["deniedPaths"]
        assert str(policy.data_dir) not in request["filesystem"]["readonlyPaths"]


def test_only_canonical_github_remotes_can_be_read_under_lock(policy):
    root, = policy.roots
    config = root / ".git/config"
    config.parent.mkdir()
    core = b"[core]\n\trepositoryformatversion = 0\n\tbare = false\n"
    origin = b'[remote "origin"]\n\turl = '
    fetch = b"\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n"
    main = b'[branch "main"]\n\tremote = origin\n\tmerge = refs/heads/main\n'
    url = b"https://github.com/Example-Org/Task-demo.test_1.git"
    valid = core + origin + url + fetch + main
    for content in (valid, valid.replace(b"\n", b"\r\n"), valid.replace(url, url[:-4]),
                    valid.replace(url, b"git@github.com:example/test.git").replace(b"main", b"master"),
                    core + origin + url + fetch):
        config.write_bytes(content)
        with prepare_launch(policy, ["cmd"], root, {}, 10) as request:
            assert str(config) not in request["filesystem"]["deniedPaths"]
            with pytest.raises(PermissionError):
                config.write_bytes(b"modified")
    invalid_urls = (
        b"https://user:synthetic@github.com/o/r.git", b"https://user@github.com/o/r",
        b"https://github.com:443/o/r", b"https://github.com/o/r?test", b"https://github.com/o/r#test",
        b"https://github.com.example.invalid/o/r", b"https://example.invalid/o/r", b"http://github.com/o/r",
        b"git@github.com:owner/repo", b"git@github.com:owner/repo.git.git",
        b"https://github.com/a--b/repo", b"https://github.com/a/.hidden", b"https://github.com/a/x..y",
        b"https://github.com/user/ghp_synthetic", b"https://github.com/user/github_pat_test",
        b"https://github.com/user/0123456789abcdef123456789", b"https://github.com/user/demo-token-old",
        b"https://github.com/user/repo%2Ftest", b"https://github.com/user/repo\\",
        b"https://github.com/user/repo\x00", b"https://github.com/user/repo\x80",
        b"https://github.com/user/repo;cmd", b"ext::some-command", b"file:///local", b"ssh://host/o/r",
    )
    invalid = [valid.replace(url, value) for value in invalid_urls]
    invalid += [valid + main, valid + origin + url + fetch, valid.replace(main, main.replace(b"heads/main", b"heads/master")),
                valid.replace(b"false", b"false\n\tbare = true"), valid.replace(b"origin", b"upstream"),
                valid.replace(fetch, b"\n"), valid.replace(fetch, fetch + fetch[1:]),
                valid.replace(b"refs/heads/*", b"refs/tags/*"), valid + b"\textra = x\n",
                valid.replace(b"main", b"feature"), valid.replace(b"\turl", b"  url"),
                valid.replace(b"\turl", b"\r\n\turl"), valid.rstrip(), valid + b"\n",
                valid + b"[include]\n\tpath = config\n", valid + b"[credential]\n\thelper = !command\n"]
    for index, content in enumerate(invalid):
        if _allowed_git_config(content):
            pytest.fail(f"Unexpectedly accepted synthetic Git fixture {index}")


async def test_windows_mxc_git_status_with_initial_repository(policy):
    import shutil

    from aster.platform.processes import ProcessSupervisor

    git = shutil.which("git")
    if not git or not native_probe()["available"]:
        pytest.skip("Requires Git and Windows BaseContainer")
    root, = policy.roots
    env = {"SystemRoot": os.environ["SystemRoot"], "HOME": str(root), "USERPROFILE": str(root),
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "NUL"}
    async def setup(*args):
        await asyncio.to_thread(subprocess.run, [git, *args], cwd=root, env=env, check=True,
                                capture_output=True, timeout=10)

    await setup("init", "-b", "main", "-q")
    (root / "sample.txt").write_text("sample")
    supervisor = ProcessSupervisor()
    try:
        result = await supervisor.run(["git", "status", "--porcelain"], cwd=root,
                                      artifact_dir=policy.data_dir / "artifacts", sandbox=policy)
        assert result.exit_code == 0 and "sample.txt" in result.stdout, result.error or result.stderr
        assert not (root / ".git/index.lock").exists()
        # All repository operations are local. No fetch, push, or remote lookup.
        await setup("add", "sample.txt")
        await setup("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "-q", "-m", "offline-fixture")
        await setup("remote", "add", "origin", "https://github.com/Example-Org/Synthetic-Repo.git")
        await setup("config", "branch.main.remote", "origin")
        await setup("config", "branch.main.merge", "refs/heads/main")
        (root / "sample.txt").write_text("changed")
        for args, marker in ((["status", "--porcelain"], " M sample.txt"),
                             (["log", "--oneline", "-1"], "offline-fixture")):
            result = await supervisor.run(["git", *args], cwd=root, artifact_dir=policy.data_dir / "artifacts",
                                          sandbox=policy)
            assert result.exit_code == 0 and marker in result.stdout
        config = root / ".git/config"
        marker = b"synthetic-private-test"
        config.write_bytes(config.read_bytes().replace(b"https://", b"https://test:" + marker + b"@"))
        result = await supervisor.run(["git", "status", "--porcelain"], cwd=root,
                                      artifact_dir=policy.data_dir / "artifacts", sandbox=policy)
        if result.exit_code != 128 or marker.decode() in (result.stdout + result.stderr + (result.error or "")):
            pytest.fail("Unsafe Git configuration was not rejected cleanly")
    finally:
        await supervisor.close()


@pytest.mark.parametrize("network_access", [False, True])
def test_windows_mxc_host_loopback_isolated_with_listener_controls(policy, network_access):
    """Use only host-local listeners, including both TCP and UDP receiver observations."""
    from aster.platform.processes import ProcessSupervisor

    if not native_probe()["available"]:
        pytest.skip("Requires Windows BaseContainer")
    policy = dataclasses.replace(policy, network_access=network_access)
    with ExitStack() as stack:
        listeners, endpoints = [], []
        for family, address in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
            try:
                tcp = stack.enter_context(socket.socket(family, socket.SOCK_STREAM))
                udp = stack.enter_context(socket.socket(family, socket.SOCK_DGRAM))
                tcp.bind((address, 0))
                udp.bind((address, 0))
            except OSError:
                if family == socket.AF_INET6:
                    continue  # IPv6 may be disabled in a Windows VM.
                raise
            tcp.listen(2)
            tcp.settimeout(2)
            udp.settimeout(2)
            tcp_port, udp_port = tcp.getsockname()[1], udp.getsockname()[1]
            with socket.socket(family, socket.SOCK_STREAM) as client:
                client.settimeout(2)
                client.connect((address, tcp_port))
                client.sendall(b"control")
                connection, _ = tcp.accept()
                with connection:
                    connection.settimeout(2)
                    assert connection.recv(16) == b"control"
            with socket.socket(family, socket.SOCK_DGRAM) as client:
                client.sendto(b"control", (address, udp_port))
                assert udp.recvfrom(16)[0] == b"control"
            listeners.extend((tcp, udp))
            endpoints.append((int(family), address, tcp_port, udp_port))
        assert not select.select(listeners, [], [], 0)[0]
        script = """
import json, socket, sys
results = []
for family, address, tcp_port, udp_port in json.loads(sys.argv[1]):
    with socket.socket(family, socket.SOCK_STREAM) as client:
        client.settimeout(1)
        try:
            status = client.connect_ex((address, tcp_port))
        except OSError as error:
            status = error.winerror
    with socket.socket(family, socket.SOCK_DGRAM) as client:
        client.settimeout(1)
        try:
            client.sendto(b'probe', (address, udp_port))
        except OSError:
            pass
    results.append(status)
print(json.dumps(results))
"""
        supervisor = ProcessSupervisor()
        try:
            result = asyncio.run(supervisor.run(
                [sys.executable, "-I", "-B", "-c", script, json.dumps(endpoints)],
                cwd=policy.roots[0], sandbox=policy, artifact_dir=policy.data_dir / "artifacts",
            ))
            assert result.exit_code == 0, result.error or result.stderr
            assert json.loads(result.stdout) == [10013] * len(endpoints)  # WSAEACCES
            # UDP sendto may report success even if the packet was discarded.
            assert not select.select(listeners, [], [], 0.25)[0]
        finally:
            asyncio.run(supervisor.close())
