"""Construct a one-shot MXC request from the Runtime's frozen command authority."""
from __future__ import annotations

import ctypes
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from aster.sandbox.parser import ParserPolicy
from aster.sandbox.paths import filesystem_rules, local_path, validate_name, workspace_path
from aster.sandbox.policy import SandboxPolicy

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]{0,127}")
_RESERVED = re.compile(
    r"^(?:ASTER_|PYTHON|PSMODULEPATH|POWERSHELL|GIT_|SSH_|DOTNET_|COMPLUS_|NODE_|NPM_CONFIG_|"
    r"VIRTUAL_ENV|CONDA_|USERDOMAIN|USERNAME|PROGRAMFILES|PROGRAMDATA|ALLUSERSPROFILE)"
    r"|(?:^|_)(?:PROXY|TOKEN|SECRET|KEY|PASSWORD|CREDENTIALS?)(?:_|$)"
)
_CORE = re.compile(
    rb"\t(?:repositoryformatversion = 0|(?:filemode|bare|logallrefupdates|symlinks|ignorecase) = (?:true|false))",
)
_OWNER = re.compile(rb"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}")
_REPO = re.compile(rb"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,98}[A-Za-z0-9])?")
_SECRET_NAME = re.compile(
    rb"gh[pousr]_|github_pat_|glpat-|xox[abprs]-|(?:^|[/_.-])sk-|(?:akia|asia)[0-9A-Z]{16}|"
    rb"(?:^|[/_.-])(?:token|secret|password|passwd|bearer|api[-_]?key|access[-_]?token|pat)(?:$|[/_.-])|"
    rb"[a-z0-9]{24,}|[a-f0-9]{16,}",
    re.IGNORECASE,
)


def _github_origin(line: bytes) -> bool:
    https = b"\turl = https://github.com/"
    ssh = b"\turl = git@github.com:"
    if line.startswith(https):
        slug = line[len(https):]
    elif line.startswith(ssh) and line.endswith(b".git"):
        slug = line[len(ssh):]
    else:
        return False
    owner, _, repo = slug.removesuffix(b".git").partition(b"/")
    return bool(_OWNER.fullmatch(owner) and _REPO.fullmatch(repo) and b".." not in repo
                and not repo.lower().endswith(b".git") and not _SECRET_NAME.search(slug))


def _allowed_git_config(content: bytes) -> bool:
    """Recognize complete canonical records. Never evaluate config, includes, or escapes."""
    eol = b"\r\n" if b"\r" in content else b"\n"
    if len(content) > 2048 or not content.isascii() or not content.endswith(eol):
        return False
    lines = content.removesuffix(eol).split(eol)
    if not 2 <= len(lines) <= 13 or lines.pop(0) != b"[core]":
        return False
    seen = set()
    while lines and _CORE.fullmatch(lines[0]):
        key = lines.pop(0).partition(b" = ")[0]
        if key in seen:
            return False
        seen.add(key)
    if b"\trepositoryformatversion" not in seen:
        return False
    if not lines:
        return True
    if (len(lines) not in {3, 6} or lines[0] != b'[remote "origin"]' or not _github_origin(lines[1])
            or lines[2] != b"\tfetch = +refs/heads/*:refs/remotes/origin/*"):
        return False
    return len(lines) == 3 or any(
        lines[3:] == [b'[branch "' + branch + b'"]', b"\tremote = origin", b"\tmerge = refs/heads/" + branch]
        for branch in (b"main", b"master")
    )


@contextmanager
def _locked_file(path: Path, access: int):
    """Pin a local file without following a reparse point or allowing replacement."""
    import msvcrt

    create = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
    create.argtypes = (ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                       ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p)
    create.restype = ctypes.c_void_p
    # FILE_SHARE_READ, OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT.
    handle = create(str(path), access, 1, None, 3, 0x00200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise PermissionError("Cannot lock a sandbox file")
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))
        raise
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not os.path.samestat(info, local_path(path).lstat())):
            raise PermissionError("Invalid sandbox file identity")
        yield stream, ctypes.c_void_p(handle)


def _plain_git_config(path: Path, stack: ExitStack) -> bool:
    """Hold an approved minimal repository configuration immutable until job teardown."""
    if not path.is_file():
        return False
    with ExitStack() as scope:
        try:
            stream, _ = scope.enter_context(_locked_file(path, 0x80000000))  # GENERIC_READ
            content = stream.read(2049)
        except OSError:
            return False
        if not _allowed_git_config(content):
            return False
        stack.enter_context(scope.pop_all())
        return True


def _windows_folders() -> tuple[Path, Path]:
    if sys.platform != "win32":
        raise OSError("Windows ProcessContainer is unavailable on this platform")
    buffer = ctypes.create_unicode_buffer(32768)
    size = ctypes.windll.kernel32.GetSystemWindowsDirectoryW(buffer, len(buffer))
    if not 0 < size < len(buffer):
        raise OSError("Cannot determine the Windows directory")
    windows = local_path(Path(buffer.value))
    # CSIDL_PROGRAM_FILES. A caller-supplied PATH or ProgramFiles variable
    # cannot select a new application installation to add to the grants.
    if ctypes.windll.shell32.SHGetFolderPathW(None, 0x26, None, 0, buffer):
        raise OSError("Cannot determine the application directory")
    return windows, local_path(Path(buffer.value))


def _pwsh(programs: Path) -> Path | None:
    standard = programs / "PowerShell/7"
    if (standard / "pwsh.exe").is_file():
        return local_path(standard)
    # Accept an installed WindowsApps package, never the per-user launcher
    # in LocalAppData\Microsoft\WindowsApps, or an arbitrary PATH directory.
    packages = programs / "WindowsApps"
    for raw in os.get_exec_path():
        candidate = Path(raw)
        if candidate == packages or not candidate.is_relative_to(packages):
            continue
        try:
            if (local_path(candidate) / "pwsh.exe").is_file():
                return candidate
        except OSError:
            continue
    return None


def _programs(windows: Path, programs: Path, *, parser: bool) -> tuple[list[Path], set[Path]]:
    """Only previously trusted installations contribute PATH entries and read grants."""
    system = windows / "System32"
    powershell = system / "WindowsPowerShell/v1.0"
    python = Path(sys.executable)
    base = local_path(Path(sys.base_prefix))
    directories = [python.parent, base]
    reads = {base}
    if sys.prefix != sys.base_prefix:
        venv = local_path(Path(sys.prefix))
        reads.update({venv / "Lib", venv / "Scripts", venv / "pyvenv.cfg"})
    if parser:
        return list(dict.fromkeys(directories)), reads
    directories[:0] = [system, powershell]
    reads.update({powershell, system / "cmd.exe"})
    for folder, relative in ((_pwsh(programs), "pwsh.exe"), (programs / "Git", "cmd/git.exe"),
                             (programs / "nodejs", "node.exe")):
        if folder and (folder / relative).is_file():
            reads.add(local_path(folder))
            directories.append((folder / relative).parent)
    return list(dict.fromkeys(directories)), reads


def _executable(sandbox: SandboxPolicy, cwd: Path, name: str, directories: list[Path]) -> Path:
    validate_name(name)
    requested = Path(name)
    filename = requested.name.casefold()
    if not requested.suffix:
        filename += ".exe"
    if not filename.endswith(".exe") or filename in {"wsl.exe", "wslhost.exe", "wslg.exe", "bash.exe", "py.exe"}:
        raise PermissionError("Unsupported sandbox executable")
    for directory in directories:
        candidate = directory / filename
        if requested != candidate and name.casefold() not in {filename, filename[:-4]}:
            continue
        # System files can legitimately be hard linked into WinSxS.
        if candidate.is_file():
            local_path(directory)
            if candidate.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise PermissionError("Application aliases cannot be launched in the sandbox")
            return candidate
    # A workspace program runs under the same grants as any other command.
    # Its directory is never appended to PATH or the native filesystem rules.
    candidate = workspace_path(sandbox, name, cwd, must_exist=True, write=False)
    if candidate.suffix.casefold() != ".exe" or not candidate.is_file():
        raise PermissionError("The sandbox executable is not available")
    return candidate


def _environment(windows: Path, temp: Path, directories: list[Path], env: dict[str, str] | None) -> list[str]:
    # Environment names on Windows are case insensitive.
    values = {
        "SYSTEMROOT": str(windows), "WINDIR": str(windows), "SYSTEMDRIVE": windows.drive,
        "COMSPEC": str(windows / "System32/cmd.exe"), "PATH": os.pathsep.join(map(str, directories)),
        "PATHEXT": ".COM;.EXE;.BAT;.CMD", "NODEFAULTCURRENTDIRECTORYINEXEPATH": "1",
        "USERPROFILE": str(temp), "HOME": str(temp), "HOMEDRIVE": temp.drive, "HOMEPATH": str(temp)[2:],
        "APPDATA": str(temp), "LOCALAPPDATA": str(temp), "TEMP": str(temp), "TMP": str(temp), "TMPDIR": str(temp),
        "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1", "POWERSHELL_TELEMETRY_OPTOUT": "1",
        "POWERSHELL_UPDATECHECK": "Off",
    }
    seen = set(values)
    for key, value in (env or {}).items():
        if (not isinstance(key, str) or not _ENV_NAME.fullmatch(key) or key.upper() in seen
                or _RESERVED.search(key.upper()) or not isinstance(value, str) or "\0" in value):
            raise PermissionError("The supplied environment contains an invalid or reserved name or value")
        seen.add(key.upper())
        values[key] = value
    return [f"{name}={values[name]}" for name in sorted(values, key=str.upper)]


def _discard(path: Path, original: os.stat_result | None = None) -> None:
    """Remove this job's private scratch tree without changing ACLs or traversing links."""
    try:
        info = path.lstat()
        if original is not None and not os.path.samestat(info, original):
            raise PermissionError("Temporary directory identity changed")
        if stat.S_ISDIR(info.st_mode):
            if not info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                for entry in path.iterdir():
                    _discard(entry)
            path.rmdir()
        elif stat.S_ISREG(info.st_mode) and info.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY:
            # DELETE | FILE_READ_ATTRIBUTES. FileDispositionInfoEx can remove
            # a single-link readonly file without modifying its attributes.
            with _locked_file(path, 0x10080) as (_, handle):
                flags = ctypes.c_uint32(0x11)  # DELETE | IGNORE_READONLY_ATTRIBUTE
                if not ctypes.windll.kernel32.SetFileInformationByHandle(handle, 21, ctypes.byref(flags), 4):
                    raise PermissionError("Cannot remove readonly temporary file")
        else:
            path.unlink()
    except FileNotFoundError:
        return
    except (OSError, RecursionError):
        raise OSError("Sandbox temporary files could not be removed.") from None


@contextmanager
def prepare_launch(sandbox: SandboxPolicy, argv: list[str], cwd: Path, env: dict[str, str] | None,
                   timeout: float) -> Iterator[dict]:
    if (not sandbox.restricted or not argv or not argv[0]
            or not all(isinstance(arg, str) and "\0" not in arg for arg in argv)
            or not math.isfinite(timeout) or not 0 < timeout <= 3600):
        raise ValueError("Invalid sandbox launch request")
    parser = isinstance(sandbox, ParserPolicy)
    if parser:
        if env:
            raise PermissionError("Parser environment overrides are prohibited")
        rules = sandbox.filesystem(argv)
    else:
        cwd = workspace_path(sandbox, str(cwd), cwd, must_exist=True, write=False)
        if not cwd.is_dir():
            raise ValueError("The sandbox working directory is not available")
        rules = filesystem_rules(sandbox)
    windows, programs = _windows_folders()
    # A shell may launch another process. Direct-command classification alone
    # doesn't cover Windows' own WSL launchers or their child processes.
    for candidate in (windows / "System32/wsl.exe", windows / "System32/bash.exe",
                      windows / "SysWOW64/wsl.exe", windows / "SysWOW64/bash.exe", programs / "WSL"):
        if candidate.exists():
            rules["deniedPaths"].append(str(candidate))
    directories, reads = _programs(windows, programs, parser=parser)
    executable = Path(sys.executable) if parser else _executable(sandbox, cwd, argv[0], directories)
    for folder in reads:
        if any(folder.is_relative_to(blocked) for blocked in rules["deniedPaths"]):
            raise PermissionError("A trusted tool installation overlaps a protected directory")
    rules["readonlyPaths"] = sorted(set(rules["readonlyPaths"]) | set(map(str, reads)))
    parent = local_path(Path(tempfile.gettempdir()))
    if any(parent.is_relative_to(root) for root in (*sandbox.roots, sandbox.data_dir)):
        raise PermissionError("The command temporary directory overlaps the workspace or Aster data")
    with ExitStack() as stack:
        for raw in list(rules["deniedPaths"]):
            if Path(raw).parts[-2:] == (".git", "config") and _plain_git_config(Path(raw), stack):
                rules["deniedPaths"].remove(raw)
        temp = Path(tempfile.mkdtemp(prefix="aster-mxc-", dir=parent))
        stack.callback(_discard, temp, temp.lstat())
        rules["readwritePaths"].append(str(temp))
        if parser:
            cwd = temp
        yield {
            "version": "1.0.0", "containment": "processcontainer", "telemetry": {"enabled": False},
            "fallback": {"allowDaclMutation": False},
            "process": {
                "commandLine": subprocess.list2cmdline([str(executable), *argv[1:]]),
                "cwd": str(cwd), "timeout": math.ceil(timeout * 1000),
                "inheritDefaultEnv": False, "env": _environment(windows, temp, directories, env),
            },
            "filesystem": rules,
            "network": {"ingress": {"default": "deny", "hostLoopback": "deny"},
                        "egress": {"default": "allow" if sandbox.network_access else "deny"}},
            # PowerShell requires Win32k. Isolate the desktop and disable
            # clipboard, input injection, IME and desktop/system controls.
            "processContainer": {"ui": {"isolation": "container", "desktopSystemControl": False,
                                        "ime": False, "systemSettings": "none"}},
            "ui": {"disable": False, "clipboard": "none", "injection": False},
        }
