"""Conservative content-copy limits shared by workspace copies and checkpoints."""
from __future__ import annotations

import re
from pathlib import Path, PureWindowsPath

from aster.sandbox.paths import validate_name

MAX_FILES = 10_000
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024

_PRIVATE = frozenset({
    ".aster", ".git", ".hg", ".svn", ".agents", ".codex", ".claude", ".gemini", ".ssh",
    ".aws", ".azure", ".kube", ".gnupg", ".docker", ".config", ".npmrc", ".pypirc", ".netrc",
    ".git-credentials", ".gitmodules", ".envrc", ".yarnrc", ".npm", "agents.md",
    ".idea", ".vscode", ".vs", ".venv", "venv", "node_modules", "site-packages",
    "build", "dist", "artifacts", "__pycache__", ".cache", ".pytest_cache", ".ruff_cache",
    ".mypy_cache", ".tox", ".vite", ".next", "target", "coverage", ".gradle",
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "desktop.ini", "thumbs.db",
})
_SKIP = (".pem", ".key", ".pfx", ".p12", ".kdbx", ".keystore", ".jks", ".asc", ".der", ".gpg",
         ".dll", ".exe", ".so", ".dylib", ".pyd", ".pyc", ".aster.lock", ".tmp", ".log",
         ".db", ".sqlite", ".sqlite3", ".db-shm", ".db-wal")
_PRIVATE_NAME = re.compile(
    r"(?:^|[-_.])(?:credentials?|secrets?|passwords?|(?:access|refresh|auth)[._-]?tokens?|"
    r"tokens?|cookies?|api[._-]?keys?|private[._-]?keys?|client[._-]?secrets?)(?:[-_.]|$)", re.IGNORECASE,
)
_SECRET = re.compile(
    rb"-----BEGIN (?:[A-Z0-9 ]{1,32} )?PRIVATE KEY-----"
    rb"|(?:^|[^\w])(?:gh[pousr]_[A-Za-z0-9]{32,255}|github_pat_[A-Za-z0-9_]{32,255}|"
    rb"sk-[a-zA-Z0-9_-]{28,255}|AKIA[A-Z0-9]{16})(?:$|[^\w])"
    rb"|(?i:(?:api[._-]?key|access[._-]?token|password|client[._-]?secret|authorization)"
    rb"""["']?[ \t]{0,12}[:=][ \t]{0,12}["']?(?:bearer )?[a-zA-Z0-9+_./=-]{18,255})""",
)
_NEEDLES = (b"begin ", b"gh", b"github_pat_", b"sk-", b"akia", b"api", b"access", b"password",
            b"client", b"authorization")


def protected_path(relative: Path | str) -> bool:
    """Exclude reserved paths at *any* depth. A false result is never a path grant."""
    path = PureWindowsPath(relative)
    if path.anchor or not path.parts:
        return True
    try:
        validate_name(str(path))
    except (ValueError, OSError):
        return True
    for part in path.parts:
        name = part.casefold()
        if (name in _PRIVATE or name.startswith((".env", ".secrets", ".credential"))
                or name.endswith(_SKIP) or _PRIVATE_NAME.search(name)):
            return True
    return False


def contains_secret(content: bytes) -> bool:
    """Also skip obvious key material in ordinary files. Not a general secret detector."""
    if content.startswith((b"\xff\xfe", b"\xfe\xff")):
        content = content.decode("utf-16", errors="ignore").encode("utf-8")
    # Avoid a regular expression search through every byte of large numerical inputs.
    normalized = content.lower()
    return any(needle in normalized for needle in _NEEDLES) and bool(_SECRET.search(content))
