import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .errors import require


def canonical(value) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()


def digest(value) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def file_hash(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".pending-")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def read_json(path: Path):
    return json.loads(path.read_text())


def safe_name(value: str) -> str:
    require(
        bool(re.fullmatch(r"[a-z][a-z0-9-]{0,39}", value)),
        "invalid_name",
        "Invalid resource name",
    )
    return value


def safe_hash(value: str) -> str:
    require(
        bool(re.fullmatch(r"[0-9a-f]{64}", value)),
        "invalid_digest",
        "Invalid content digest",
    )
    return value


def safe_id(value: str) -> str:
    require(
        bool(re.fullmatch(r"[0-9a-f]{32}", value)),
        "invalid_id",
        "Invalid operation identifier",
    )
    return value


def project_path(root: Path, relative: str) -> Path:
    require(
        not Path(relative).is_absolute(),
        "unsafe_path",
        "Project paths must be relative",
    )
    candidate = (root / relative).resolve()
    require(
        candidate.is_relative_to(root.resolve()),
        "unsafe_path",
        "Path escapes the project",
    )
    return candidate


def memory_bytes(value) -> int:
    if type(value) is int:
        require(value > 0, "memory_limit", "Memory limit must be positive")
        return value
    match = re.fullmatch(r"([0-9]+)([kmgt](?:i?b)?|b)?", str(value).lower())
    require(match is not None, "memory_limit", "A concrete memory limit is required")
    units = {"": 1, "b": 1, "k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4}
    suffix = (match[2] or "").replace("ib", "").rstrip("b")
    amount = int(match[1])
    require(amount > 0, "memory_limit", "Memory limit must be positive")
    return amount * units[suffix]
