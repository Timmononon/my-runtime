"""Exact single-input authority for Aster's fixed document and image workers."""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path

from aster.domain import ToolResult
from aster.sandbox.paths import local_path
from aster.sandbox.policy import SandboxPolicy

_PACKAGE = Path(__file__).resolve().parents[1]
# Resolve the package from the trusted installation, including in editable
# builds. Do not add its parent or the user's working directory to sys.path.
_BOOTSTRAP = (
    "import importlib.util,runpy,sys;"
    "spec=importlib.util.spec_from_file_location('aster',sys.argv.pop(1));"
    "pkg=importlib.util.module_from_spec(spec);sys.modules['aster']=pkg;"
    "spec.loader.exec_module(pkg);runpy.run_module(sys.argv.pop(1),run_name='__main__')"
)


@dataclass(frozen=True, slots=True, kw_only=True)
class ParserPolicy(SandboxPolicy):
    source: Path
    target: Path | None
    arguments: tuple[str, ...]

    def command(self) -> list[str]:
        module = "aster.tools.images" if self.target else "aster.tools.documents"
        return [sys.executable, "-I", "-B", "-X", "utf8", "-c", _BOOTSTRAP,
                str(_PACKAGE / "__init__.py"), module, *self.arguments]

    def filesystem(self, argv: list[str]) -> dict[str, list[str]]:
        if (self.mode != "read-only" or self.network_access or self.roots or argv != self.command()
                or not local_path(self.source).is_file()):
            raise PermissionError("Invalid parser authority")
        output = []
        if self.target is not None:
            target = local_path(self.target)
            if not target.is_dir() or any(target.iterdir()):
                raise PermissionError("The parser requires a fresh output directory")
            output.append(str(target))
        return {"readonlyPaths": [str(self.source), str(local_path(_PACKAGE))], "readwritePaths": output,
                "deniedPaths": [str(self.data_dir)]}


def parser_denial(context) -> ToolResult | None:
    if not isinstance(context.services.get("sandbox"), SandboxPolicy):
        return ToolResult("A captured parser sandbox policy is required", True, "permission", "not_executed")
    return None


async def run_parser(supervisor, context, source: Path, options: dict, *, target: Path | None = None,
                     kind: str | None = None):
    """Only read_path's resolved single input and an application-created output are granted."""
    sandbox = context.services["sandbox"]
    if not source.is_file():
        raise PermissionError("The parser requires a regular file")
    if target is None:
        arguments = (str(source), str(options.get("max_units", 1000)), str(options.get("max_chars", 2_000_000)))
    else:
        if kind not in {"image_read", "pdf_read_pages"} or target.parent != context.artifact_dir:
            raise PermissionError("Invalid parser output")
        local_path(target, must_exist=False)
        target.mkdir(parents=True, exist_ok=False)
        arguments = (kind, str(source), str(target), json.dumps(options))
    policy = ParserPolicy(mode="read-only", network_access=False, roots=(), data_dir=sandbox.data_dir,
                          source=source, target=target, arguments=arguments)
    return await supervisor.run(
        policy.command(), cwd=context.cwd, artifact_dir=context.artifact_dir, cancel=context.cancel,
        timeout=options.get("timeout", 60 if target else 120), session_id=context.session_id,
        sandbox=policy if sandbox.restricted else sandbox,
        sandbox_guard=context.services.get("sandbox_guard"),
    )
