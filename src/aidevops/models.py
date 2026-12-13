import math
import re
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    field_validator,
    model_serializer,
    model_validator,
)

from .util import safe_name


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


def http_path(value):
    if (
        not value.startswith("/")
        or value.startswith("//")
        or len(value) > 2048
        or any(ord(c) <= 32 or ord(c) >= 127 or c in "#\\" for c in value)
    ):
        raise ValueError("Use an ASCII origin-relative HTTP path without fragments")
    return value


class HttpCheck(Model):
    """Public, bounded GET assertions. No caller-selected origin or credentials."""

    model_config = ConfigDict(extra="forbid", strict=True)
    path: str
    status: int = Field(default=200, ge=200, le=299)
    headers: dict[str, str] = Field(default_factory=dict, max_length=16)
    json_equals: dict[str, str | int | float | bool | None] = Field(
        default_factory=dict, max_length=16
    )
    body_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    max_bytes: int = Field(default=65536, ge=1, le=2 * 1024 * 1024)

    @field_validator("path")
    @classmethod
    def path_valid(cls, value):
        return http_path(value)

    @field_validator("headers")
    @classmethod
    def headers_valid(cls, value):
        if len({k.lower() for k in value}) != len(value):
            raise ValueError("Duplicate response header names")
        for key, expected in value.items():
            if (
                not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}", key)
                or len(expected) > 2048
                or any(ord(c) < 32 or ord(c) > 126 for c in expected)
                or key.lower() in {"set-cookie", "authorization", "proxy-authorization"}
            ):
                raise ValueError(
                    "Use public response headers without control characters"
                )
        return value

    @field_validator("json_equals")
    @classmethod
    def pointers_valid(cls, value):
        for pointer, expected in value.items():
            if (
                len(pointer) > 512
                or (pointer and not pointer.startswith("/"))
                or re.search(r"~(?![01])", pointer)
                or any(ord(c) < 32 for c in pointer)
                or (isinstance(expected, str) and len(expected) > 2048)
                or (isinstance(expected, float) and not math.isfinite(expected))
            ):
                raise ValueError(
                    "Use RFC 6901 pointers and finite public scalar values"
                )
        return value


class ServicePolicy(Model):
    role: Literal["http", "worker", "scheduler", "job", "stateful"]
    replica_safe: bool = False
    port: int | None = Field(default=None, ge=1, le=65535)
    domain: str | None = None
    readiness_path: str = "/health"
    drain_seconds: int = Field(default=30, ge=1, le=600)
    public_environment: list[str] = Field(default_factory=list)
    secrets: dict[str, str] = Field(default_factory=dict)
    readiness_attempts: int = Field(default=30, ge=1, le=300)

    @field_validator("domain")
    @classmethod
    def domain_valid(cls, value):
        import re

        if value is not None and not re.fullmatch(
            r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", value
        ):
            raise ValueError("Domain must be a hostname")
        return value

    @field_validator("readiness_path")
    @classmethod
    def path_valid(cls, value):
        return http_path(value)


class Database(Model):
    service: str
    name: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_-]{0,62}$")
    user: str = Field(default="postgres", pattern=r"^[A-Za-z_][A-Za-z0-9_-]{0,62}$")
    assertions: list[str] = Field(default_factory=lambda: ["SELECT 1"])


class StackSpec(Model):
    version: Literal[1] = 1
    stack: str
    services: dict[str, ServicePolicy] = Field(min_length=1, max_length=64)
    mixed_versions_compatible: bool = False
    data_backward_compatible: bool = False
    queue_backward_compatible: bool = False
    soak_seconds: int = Field(default=30, ge=1, le=3600)
    rollback_seconds: int = Field(default=300, ge=0, le=86400)
    database: Database | None = None
    public_files: list[str] = Field(default_factory=list)
    secret_files: dict[str, str] = Field(default_factory=dict)
    verification: dict[str, list[HttpCheck]] = Field(
        default_factory=dict, max_length=64
    )

    @model_validator(mode="after")
    def verification_targets(self):
        if any(
            name not in self.services
            or self.services[name].role != "http"
            or not 1 <= len(checks) <= 8
            for name, checks in self.verification.items()
        ):
            raise ValueError("Verification needs 1–8 checks per declared HTTP service")
        return self

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        value = handler(self)
        # Existing sealed release identities must survive an upgrade unchanged.
        if not self.verification:
            value.pop("verification", None)
        return value

    @field_validator("stack")
    @classmethod
    def name_valid(cls, value):
        return safe_name(value)


class Image(Model):
    blob: str = Field(pattern=r"^[0-9a-f]{64}$")
    size: int = Field(gt=0)
    image_id: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    platform: str = Field(pattern=r"^linux/(amd64|arm64)(/v[0-9]+)?$")
    volumes: list[str] = Field(default_factory=list)


class Release(Model):
    version: Literal[1] = 1
    spec: StackSpec
    compose: dict[str, Any]
    images: dict[str, Image]
    configs: dict[str, str] = Field(default_factory=dict)
    builder: Literal["podman"] = "podman"


class Grant(Model):
    capabilities: list[Literal["read", "plan", "apply", "approve", "admin"]]
    stacks: list[str]


class BackupPolicy(Model):
    repository: str
    off_host: bool
    recovery_material_external: bool
    password_ref: str
    environment: dict[str, str] = Field(default_factory=dict)
    keep_daily: int = Field(default=7, ge=1, le=365)


class FileLog(Model):
    stack: str
    service: str
    path: str
    reopen_signal: Literal["HUP", "USR1", "USR2"]
    size: str = Field(default="10M", pattern=r"^[1-9][0-9]{0,3}[kMG]$")
    keep: int = Field(default=5, ge=1, le=30)


class AcmeDirectory(Model):
    """Host-owned issuer selection, including a private ACME directory."""

    directory: HttpUrl
    ca_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @field_validator("directory")
    @classmethod
    def https_directory(cls, url):
        if url.scheme != "https" or any(
            part is not None
            for part in (url.username, url.password, url.query, url.fragment)
        ):
            raise ValueError(
                "Use an HTTPS ACME directory without credentials, query or fragment"
            )
        return url


class HostPolicy(Model):
    version: Literal[1] = 1
    host_id: str
    stacks: dict[str, Literal["development", "staging", "production"]]
    principals: dict[str, Grant]
    auto_deploy: list[str] = Field(default_factory=list)
    approval_seconds: int = Field(default=900, ge=30, le=86400)
    reserve_bytes: int = Field(default=1024**3, ge=16 * 1024**2)
    audit_limit_bytes: int = Field(default=256 * 1024**2, ge=1024**2)
    backup: BackupPolicy | None = None
    # The runner owns these bindings; callers cannot substitute endpoints.
    http_port: int = Field(default=80, ge=1, le=65535)
    https_port: int = Field(default=443, ge=1, le=65535)
    tls: bool | Literal["provided"] | AcmeDirectory = True
    local_only: bool = False
    admin_port: int = Field(default=18080, ge=1024, le=65535)
    max_artifact_bytes: int = Field(default=20 * 1024**3, ge=1024**2)
    gc_enabled: bool = False
    keep_releases: int = Field(default=3, ge=2, le=100)
    scheduled_backup: list[str] = Field(default_factory=list)
    file_logs: list[FileLog] = Field(default_factory=list)


class Request(Model):
    version: Literal[1] = 1
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    method: str
    params: dict[str, Any] = Field(default_factory=dict)


Action = Literal["deploy", "rollback", "maintenance", "backup", "rehearse", "restore"]
DATA_ACTIONS = {"backup", "rehearse", "restore"}
SNAPSHOT_ACTIONS = {"rehearse", "restore"}


class Plan(Model):
    version: Literal[1] = 1
    host_id: str
    stack: str
    environment: str
    action: Action
    release: str
    previous_release: str | None
    expected_generation: int
    policy_digest: str
    observed_fingerprint: str
    secret_fingerprint: str
    snapshot: str | None = None
    changes: list[str]
    downtime: str
    permitted_recovery: list[str]
    service_changes: list[dict[str, Any]] = Field(default_factory=list)
    recovery_details: dict[str, Any] = Field(default_factory=dict)
