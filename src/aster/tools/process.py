from __future__ import annotations

import asyncio
import base64
import math
import os
import shlex
import shutil
import subprocess
import uuid
from pathlib import Path

from jsonschema import validate

from aster.domain import ToolContext, ToolResult, ToolSpec
from aster.platform.filesystem import scoped_path
from aster.platform.processes import ProcessSupervisor
from aster.sandbox import SandboxPolicy
from aster.sandbox.paths import workspace_path
from aster.tools.files import TEXT, schema


def _host_executable(executable: str, cwd: Path) -> str:
    """Resolve an explicit full-access command without Windows' implicit current-directory search."""
    if os.name != "nt":
        found = shutil.which(executable)
        if found:
            return found
        raise FileNotFoundError
    suffix = "" if Path(executable).suffix else ".exe"
    binary = Path(executable + suffix)
    if binary.is_absolute() or binary.parent != Path(".") or any(c in executable for c in "\\/"):
        options = [cwd / binary]
    else:
        options = [Path(item) / binary for item in os.get_exec_path() if Path(item).is_absolute()]
    for candidate in options:
        if candidate.is_file():
            return str(candidate.resolve(strict=True))
    raise FileNotFoundError


class ProcessTool:
    def __init__(self, supervisor: ProcessSupervisor, *, shell=False):
        self.supervisor, self.shell = supervisor, shell
        common = {"cwd": TEXT, "timeout": {"type": "number", "minimum": 0.1, "maximum": 3600},
                  "env": {"type": "object", "additionalProperties": {"type": "string"}}, "encoding": TEXT,
                  "skill_name": TEXT}
        if shell:
            properties = {**common, "backend": {"enum": ["powershell7", "powershell51", "wsl"]},
                          "script": TEXT, "distribution": TEXT, "linux_cwd": TEXT,
                          "conda_environment": TEXT, "conda_executable": TEXT}
            required = ["backend", "script"]
        else:
            properties = {**common, "executable": TEXT, "argv": {"type": "array", "items": {"type": "string"}}}
            required = ["executable", "argv"]
        self.spec = ToolSpec("shell_exec" if shell else "process_exec",
                             "Execute a bounded explicitly selected shell" if shell else "Execute a program with explicit argv",
                             schema(properties, required), risk="execute", timeout_seconds=3615, resource="process")

    async def execute(self, arguments: dict, context: ToolContext) -> ToolResult:
        policy = context.services.get("sandbox")
        data = {}

        def reject(message: str, category: str = "permission") -> ToolResult:
            return ToolResult(message, True, category, "not_executed", data=data)

        try:
            validate(arguments, self.spec.parameters)
            if self.shell and arguments["backend"] == "wsl" and (
                    not arguments.get("distribution") or not arguments.get("linux_cwd", "").startswith("/")):
                return reject("WSL requires explicit distribution and absolute linux_cwd", "validation")
            if not isinstance(policy, SandboxPolicy):
                return reject("A captured command sandbox policy is required")
            data["sandbox"] = {"mode": policy.mode, "backend": "mxc" if policy.restricted else "host",
                               "network_access": policy.network_access}
            if reason := policy.denial(self.spec.name, arguments):
                return reject(reason)
            if context.cancel.is_set():
                return reject("Cancelled before command preparation", "cancelled")
            raw_cwd = arguments.get("cwd", str(context.cwd))
            cwd = (workspace_path(policy, raw_cwd, context.cwd, must_exist=True, write=False)
                   if policy.restricted else scoped_path(raw_cwd, context, must_exist=True))
            # Resolve the scoped working path before validating it as a directory.
            # A readable file path is not a valid child process working directory.
            if not cwd.is_dir():
                return reject("cwd must be a directory", "validation")
            on_cancel = None
            if self.shell:
                backend = arguments["backend"]
                if backend in {"powershell7", "powershell51"}:
                    executable = "pwsh" if backend == "powershell7" else "powershell"
                    script = ("[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
                              "$OutputEncoding = [Console]::OutputEncoding; $ErrorActionPreference='Stop';\n")
                    if policy.restricted:
                        # Windows PowerShell can choose C:\ when the working directory has a
                        # denied ancestor. Bind only the actual child cwd, never a parent.
                        script += (
                            "if ((Get-Location).ProviderPath -ne [Environment]::CurrentDirectory) { "
                            "New-PSDrive -Name Aster -PSProvider FileSystem "
                            "-Root ([Environment]::CurrentDirectory) | Out-Null; "
                            "Set-Location -LiteralPath 'Aster:/'; "
                            "if ((Get-Location).ProviderPath.TrimEnd([char]92) -ne [Environment]::CurrentDirectory) "
                            "{ throw 'Sandbox working directory unavailable' } }\n"
                        )
                    script += arguments["script"]
                    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
                    argv = [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]
                else:
                    executable = _host_executable("wsl", cwd)
                    script = arguments["script"]
                    if arguments.get("conda_environment"):
                        script = shlex.quote(arguments.get("conda_executable", "conda")) + \
                                 " run --no-capture-output -n " + shlex.quote(arguments["conda_environment"]) + \
                                 " bash -c " + shlex.quote(script)
                    # The per-invocation marker scopes cleanup to the launched setsid group,
                    # rather than other processes sharing the selected WSL distribution.
                    marker = f"/tmp/aster-{uuid.uuid4().hex}.pid"
                    wrapper = (f"setsid bash -c {shlex.quote(script)} & child=$!; printf '%s' \"$child\" > {marker}; "
                               f"wait \"$child\"; code=$?; rm -f -- {marker}; exit \"$code\"")
                    argv = [executable, "--distribution", arguments["distribution"], "--cd", arguments["linux_cwd"],
                            "--exec", "bash", "-c", wrapper]

                    def cleanup():
                        command = (f"if test -f {marker}; then p=$(cat -- {marker}); "
                                   "case $p in ''|*[!0-9]*) exit 2;; esac; "
                                   f"kill -TERM -- -\"$p\" 2>/dev/null; sleep 0.2; kill -KILL -- -\"$p\" 2>/dev/null; rm -f -- {marker}; fi")
                        completed = subprocess.run([executable, "--distribution", arguments["distribution"],
                                                    "--exec", "bash", "-c", command],
                                                   check=False, capture_output=True, timeout=5,
                                                   creationflags=0x08000000)
                        if completed.returncode:
                            raise RuntimeError("WSL process-group cleanup did not confirm success")
                    on_cancel = cleanup
            else:
                argv = [arguments["executable"], *arguments["argv"]]
            if any("\0" in value for value in argv) or not math.isfinite(arguments.get("timeout", 60)):
                return reject("Invalid command or timeout", "validation")
            if not policy.restricted:
                argv[0] = _host_executable(argv[0], cwd)
            environment = dict(arguments.get("env", {}))
            scope = context.services.get("skill_scope")
            if skill := arguments.get("skill_name"):
                if scope is None:
                    return reject("Command requires an activated Skill")
                if policy.restricted:
                    scope.check_command_environment(skill)
                else:
                    # Environment overrides belong to this invocation; the supervisor copies the parent environment.
                    # Skill-scoped additions reach the child without changing Runtime-wide variables.
                    environment = scope.environment(environment, skill_name=skill)
            encoding = arguments.get("encoding", "utf-8")
            b"test".decode(encoding, errors="replace")
        except PermissionError:
            return reject("Sandbox workspace or Skill environment access denied")
        except FileNotFoundError:
            return reject("Requested command or workspace was not found", "validation")
        except Exception:  # noqa: BLE001 - validators can echo command arguments and secret values
            return reject("Invalid command, environment, encoding or working directory", "validation")
        try:
            before = {}
            if policy.isolated_worker and (context.services.get("task_binding") or {}).get("required_writes"):
                from aster.tasks.workspaces import output_hashes
                before = await asyncio.to_thread(output_hashes, context)
            result = await self.supervisor.run(argv, cwd=cwd, artifact_dir=context.artifact_dir,
                                               cancel=context.cancel, env=environment,
                                               timeout=arguments.get("timeout", 60),
                                               encoding=encoding, on_cancel=on_cancel, sandbox=policy,
                                               sandbox_guard=context.services.get("sandbox_guard"),
                                               session_id=context.session_id)
            for item in result.artifacts:
                item.update(session_id=context.session_id, run_id=context.run_id, mime_type="text/plain")
            category = ("cancelled" if result.cancelled else "timeout" if result.timed_out else
                        "sandbox" if policy.restricted and result.not_executed else "process")
            # Cancellation and timeout remain failures even if a child reports exit code zero.
            # A started interrupted process can have effects whose outcome is still unknown.
            failed = (result.cancelled or result.timed_out or result.error or result.exit_code != 0
                      or result.unknown or result.not_executed)
            uncertain = result.unknown or (result.pid and (result.cancelled or result.timed_out or result.error))
            outcome = "unknown" if uncertain else "not_executed" if result.not_executed else "known"
            if before and not failed and not uncertain and result.pid:
                after = await asyncio.to_thread(output_hashes, context)
                data["declared_outputs"] = [
                    {"path": name, "sha256": digest, "before_sha256": before[name]}
                    for name, digest in after.items() if digest and name in before and digest != before[name]
                ]
            return ToolResult(f"exit_code={result.exit_code}; elapsed={result.duration:.2f}s\n"
                              f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
                              + (f"\nerror: {result.error}" if result.error else ""), bool(failed),
                              category if failed else None,
                              outcome, result.artifacts, {**data, "exit_code": result.exit_code, "pid": result.pid,
                                                 "cancelled": result.cancelled, "timed_out": result.timed_out})
        except Exception:  # noqa: BLE001 - a failure after dispatch never proves absence of effects
            return ToolResult("Command supervision failed. Verify effects before proceeding.",
                              True, "process", "unknown", data=data)
