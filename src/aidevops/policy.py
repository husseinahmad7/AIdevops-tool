import hashlib
import os
import re
import uuid
from pathlib import Path

from .compose import SECRET_REF
from .errors import require
from .models import HostPolicy
from .util import atomic_write, canonical, digest, safe_name


class Policy:
    def __init__(self, path: Path, *, trusted_test=False):
        self.path = path
        if not trusted_test:
            require(
                path.stat().st_uid == 0 and path.stat().st_mode & 0o022 == 0,
                "policy_permissions",
                "Host policy must be root-owned and not group/world writable",
            )
        self.value = HostPolicy.model_validate_json(path.read_text())
        self.fingerprint = digest(self.value.model_dump(mode="json"))

    def allow(self, principal, capability, stack=None):
        grant = self.value.principals.get(principal)
        require(grant is not None, "forbidden", "Principal is not enrolled")
        require(
            capability in grant.capabilities or "admin" in grant.capabilities,
            "forbidden",
            f"Capability required: {capability}",
        )
        if stack is not None:
            require(
                stack in self.value.stacks
                and (stack in grant.stacks or "*" in grant.stacks),
                "forbidden",
                "Stack is outside the principal scope",
            )

    def environment(self, stack):
        require(
            stack in self.value.stacks,
            "stack_assignment",
            "An administrator must assign this stack to an environment",
        )
        return self.value.stacks[stack]


class Secrets:
    def __init__(self, root: Path):
        self.root = root / "secrets"
        self.root.mkdir(exist_ok=True, mode=0o700)

    def put(self, name, value, *, stack):
        safe_name(stack)
        require(
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name) is not None,
            "secret_name",
            "Invalid secret name",
        )
        require(
            isinstance(value, str) and 0 < len(value.encode()) <= 1024**2,
            "secret_size",
            "Secret must contain 1 byte to 1 MiB",
        )
        version = uuid.uuid4().hex
        ref = name + "@" + version
        atomic_write(self.root / ref, value.encode())
        atomic_write(self.root / (".scope-" + ref), canonical({"stack": stack}))
        return ref

    def allow(self, refs, stack):
        import json

        for ref in refs:
            require(
                bool(SECRET_REF.fullmatch(ref)),
                "secret_reference",
                "Invalid immutable secret reference",
            )
            scope = self.root / (".scope-" + ref)
            require(
                scope.is_file()
                and not scope.is_symlink()
                and json.loads(scope.read_text()) == {"stack": stack},
                "secret_scope",
                "Secret reference is outside this stack's host-owned scope",
            )

    def get(self, ref):
        require(
            bool(SECRET_REF.fullmatch(ref)),
            "secret_reference",
            "Invalid immutable secret reference",
        )
        path = self.root / ref
        require(
            path.is_file()
            and not path.is_symlink()
            and path.stat().st_mode & 0o077 == 0,
            "secret_missing",
            "Secret is missing or its permissions are unsafe",
        )
        return path.read_text()

    def fingerprint(self, refs):
        return self.fingerprint_data({ref: self.get(ref) for ref in refs})

    def fingerprint_data(self, value):
        # This private host HMAC prevents exposing hashes of low-entropy secret values.
        import fcntl
        import hmac

        key_path = self.root / ".integrity-key"
        fd = os.open(key_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+b") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            key = stream.read()
            if not key:
                key = os.urandom(32)
                stream.write(key)
                stream.flush()
                os.fsync(stream.fileno())
            require(len(key) == 32, "integrity_key", "Invalid private integrity key")
            return hmac.new(key, canonical(value), hashlib.sha256).hexdigest()

    def redact(self, text):
        for path in self.root.iterdir():
            if path.name.startswith(".") or not path.is_file():
                continue
            value = path.read_text()
            if value:
                text = text.replace(value, "[REDACTED]")
        return text
