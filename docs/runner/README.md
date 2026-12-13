# CLI and durable host runner

AIdevops packages a local Compose application with Podman, transfers sealed images
over SSH, and operates real Docker on the target. Git providers and registries are
optional for application deployment. The laptop, an LLM, and the legacy services
are not in the application's traffic path.

The [deployment lessons](DEPLOYMENT-LESSONS.md) explain the Farah/Schooms review,
application/asset verification, and selective CI. See the
[dated free-service review](FREE-SERVICES.md) for provider terms and integration limits.

## Check a folder offline

From this checkout, install the CLI and try the example before enrolling a server.

```bash
uv sync --locked --extra mcp
uv run aidevops check examples/full-stack
```

The command reads local Compose, lifecycle and referenced project files. It
reports service roles, healthcheck declarations, additional HTTP check counts,
secret binding counts and total candidate HTTP memory in bytes. It leaves the
store untouched and runs without a container engine, SSH or a Git provider.
The fixture reports 201326592 bytes (192 MiB) and four placeholder bindings.
Replace those bindings with the reference from `secret-put` before deployment.

For CI, use `aidevops check PROJECT --platform linux/amd64 --strict`. A valid
configuration exits 0. Invalid input exits 1. With `--strict`, warnings exit 2
and remain available under `data.warnings` in stdout JSON. The JSON `ok` field
indicates that the check ran. Warnings flag example secret references,
readiness-only HTTP checks, absent Compose worker or scheduler healthchecks,
and undeclared upgrade compatibility. A Dockerfile may supply its own check.
Review the actual image and workload before declaring compatibility.

Local checks cannot establish that an image builds, a host has the referenced
secrets or sufficient capacity, or a release will run. The host independently
validates uploaded releases and checks live preconditions at admission.

## Development

```bash
uv sync --extra dev --extra mcp
uv run pytest tests/core -q
uv run ruff check src tests/core tests/integration
uv run aidevops --help
uv run python -m build
```

The initial release is an implementation to validate on disposable infrastructure
before adopting a production application. See [validation](VALIDATION.md) for
evidence and remaining environment checks. Unit simulations do not prove Docker
or PostgreSQL behavior.

## Prepare a host

Use a systemd Linux server with Python 3.11+, real Docker Engine/CLI 28+, Docker Compose
v2, SSH, and free ingress ports. The Docker unit must be `docker.service`.
Install Restic for backups and logrotate only when using file-log rotation.
Podman belongs on the laptop; the host deliberately rejects Podman as its runtime.

Build the wheel locally with `uv run python -m build` after installing the dev
extra above. Copy the wheel from `dist/` to the host over a trusted channel.
For an attested release, use
`gh attestation verify WHEEL --repo husseinahmad7/AIdevops-tool` to verify
publisher identity in addition to checking the artifact digest.

On the host, create a root-owned installation and configure a unique public host
identity and stack/environment assignments using [the example policy](../../examples/host-policy.json):

```bash
sudo python3 -m venv /opt/aidevops/venv
sudo /opt/aidevops/venv/bin/pip install /path/to/aidevops_tool-0.1.0-py3-none-any.whl
sudo /opt/aidevops/venv/bin/aidevops-host install --policy /root/host-policy.json
sudo /opt/aidevops/venv/bin/aidevops-host enroll operator --public-key /path/to/operator.pub
sudo /opt/aidevops/venv/bin/aidevops-host enroll agent --public-key /path/to/agent.pub
```

`install` validates root ownership and writes the systemd unit. `enroll` creates
a dedicated `ado-PRINCIPAL` account, root-owned authorized keys, a forced command,
and an exact sudoers entry. It does not grant a general privileged SSH shell.
The `_scheduler` principal is reserved for root-invoked timers and cannot be enrolled.

Create a private laptop target inventory from [the example](../../examples/targets.json).
Use `ado-operator` for human administration and `ado-agent` for MCP. Store private
keys in SSH's normal protected storage, never in the project or prompts. Verify
the server's SSH host key through your existing trusted administration channel;
the client always requires known-host verification.

```bash
aidevops --targets /path/to/targets.json doctor --target production
```

The returned public `host_id` must match the local inventory. Assignments and
permissions are host-owned; callers cannot relabel production as development.

### Choose the HTTPS certificate source

The host policy defaults to `"tls": true` for Traefik ACME with the HTTP
challenge. Configure public DNS, inbound access and the host's own route to
each service domain. Reserve `"tls": false` for isolated HTTP testing.

For a different [ACME directory](https://doc.traefik.io/traefik/v3.6/reference/install-configuration/tls/certificate-resolvers/acme/),
set the host's `tls` value before creating ingress. For example, the
[Let's Encrypt staging service](https://letsencrypt.org/docs/staging-environment/)
can validate a domain on an isolated test host.

```json
{
  "tls": {
    "directory": "https://acme-staging-v02.api.letsencrypt.org/directory"
  }
}
```

Use an HTTPS URL without credentials, query parameters or fragments.
Traefik uses [HTTP-01](https://letsencrypt.org/docs/challenge-types/) on
port 80. Check every published A and AAAA address. DNS-01 is an external
option with a DNS-capable client and the provided-certificate mode below.

For a private directory, install its TLS trust anchor in the root-owned
`/var/lib/aidevops/ingress/acme-authority.pem` and put the file's lowercase
SHA-256 digest in `tls.ca_sha256`. The runner checks the digest and mounts
the file read-only. Each custom issuer configuration has separate account
and certificate storage. Changing issuers requires planned ingress maintenance.

Trust for the directory and trust for the issued service certificates are
separate. The runner's HTTPS checks still require trusted, hostname-matching
service certificates. Staging certificates will fail normal public trust
checks. Keep any test roots confined to the disposable test client.

To manage certificates yourself, set `"tls": "provided"` **before creating
the ingress**. Install one matching, unencrypted PEM key and certificate
chain covering every routed hostname. Keep them outside the project and
release store. For the default host state directory, run on the server

```bash
sudo install -d -o root -g root -m 700 /var/lib/aidevops/ingress/provided
sudo install -o root -g root -m 600 /secure/path/fullchain.pem /var/lib/aidevops/ingress/provided/fullchain.pem
sudo install -o root -g root -m 600 /secure/path/privkey.pem /var/lib/aidevops/ingress/provided/privkey.pem
```

Use regular files. The runner checks ownership, permissions and the key pair.
It mounts the directory read-only and configures [Traefik's file-based TLS certificates](https://doc.traefik.io/traefik/v3.6/reference/routing-configuration/http/tls/tls-certificates/).
Both the host and clients must trust the issuing CA. Routed HTTPS probes
validate the hostname and chain. For a private CA, provision its trust anchor
separately. You own renewal, ingress reload and verification after replacement.
Changing the certificate source of an existing ingress requires host maintenance.

## Package and deploy

Start with [the full-stack example](../../examples/full-stack), or run
`aidevops init PROJECT --stack NAME` interactively. Classify each service and each
environment/configuration value. Public environment values must be explicit;
other values require versioned secret references.

Provision a secret through the human credential, without passing it as a command argument:

```bash
aidevops --targets /path/to/targets.json secret-put database --stack demo --target production
```

The interactive value is not echoed. Noninteractive use reads stdin, or accepts
`--from-file FILE`. Copy only the returned `name@version` reference into
`aidevops.yml`. The example's zero-valued reference is a placeholder, not a usable secret.
Each version is bound to its stack on the host. Knowing another stack's reference
does not grant access, and configured backup credentials cannot be mounted into
application services.

```bash
aidevops check PROJECT --platform linux/amd64
aidevops --store /path/outside/project/artifacts package PROJECT --platform linux/amd64
aidevops --store /path/outside/project/artifacts --targets /path/to/targets.json plan --release RELEASE_HASH --target production
aidevops --targets /path/to/targets.json approve PLAN_HASH --target production
aidevops --targets /path/to/targets.json apply PLAN_HASH --target production
```

Packaging reuses identical build definitions and identical source image
references within one invocation. Services retain their own command, environment
and lifecycle. Changing the Dockerfile, context, build arguments or target
selects a distinct build. A new invocation resolves inputs again. Each seal
checks every service's claimed metadata against the verified archive, reading
each shared image blob once for that seal.

`plan` uploads sealed artifacts and returns a canonical host-owned plan with
before/after service definitions, immutable image identities, secret references,
expected interruption, preconditions, and recovery scope. No runtime secrets are
returned. `approve` needs its own capability; `apply` cannot approve itself.

Sealed image identities are SHA-256 digests of the exported configuration. Docker
29's containerd image store may assign a different local manifest identity. The
runner re-exports and verifies the imported configuration before recording that
mapping, then executes the immutable local ID. It never executes a mutable bundle tag.

The human convenience path is:

```bash
aidevops --targets /path/to/targets.json deploy PROJECT --platform linux/amd64 --target production --approve
```

This prints the exact plan and requests approval through the authenticated human
credential. Without `--approve`, only an existing approval or a root-configured
bounded automatic policy can admit execution. Automatic deployment excludes jobs
and initial deployment; it cannot change the shared ingress image.

After observing the operation, request current application evidence separately:

```bash
aidevops --targets /path/to/targets.json verify --target production --stack demo
```

Declare expected version/schema JSON, public response headers, or asset SHA-256
checks under `verification` in `aidevops.yml`. The host checks these before cutover
and through the routed endpoint. Empty verification configuration preserves old
sealed release identities. `verify` requires read access, returns timestamped
evidence, and exits nonzero on failed or unknown observations. It does not run
jobs, change state, or substitute for authenticated browser and recovery testing.

Admission consumes authorization atomically. Retry the same plan through the same
principal to retrieve its operation; do not generate a fresh deployment after SSH
loss. `--no-wait` reports admission only. Waiting `deploy`/`apply` exits nonzero for
failed, cancelled, or needs-attention outcomes, even if recovery succeeded.

## Supported Compose contract

V1 supports up to 64 services and a 512 KiB compiled manifest: local Dockerfile
contexts, targets, public build arguments, one target platform, classified
environment/env_file, commands/entrypoints, healthchecks, required dependency
conditions, owned bridge networks, default-driver named volumes, and declared
read-only configuration files. `package --build-secret ID=FILE` explicitly grants
the local builder access to a secret mount. Compose build-secret declarations
alone do not grant local file access. Symlinked contexts, remote contexts, and
unsupported BuildKit options fail closed. Privileged emulation is never installed.

HTTP services declare internal port, hostname, readiness path, replica safety,
and `mem_limit`. Ingress publishes ports; remove per-service published ports.
Each HTTP service needs its own hostname. Avoid stack names with overlapping
route prefixes such as `demo` and `demo--ops`. The host rejects plans that could
replace another stack's routes. If upgrading the runner invalidates a pending
plan's runtime fingerprint, inspect the changes and request a fresh plan.
Readiness must represent useful service readiness, not a constant success page.
Configure DNS and reachability before HTTPS promotion. Existing ingress is not
silently replaced. Production TLS verifies hostname and trust normally.
Ingress keeps Docker's stable bridge as its default gateway; temporary generation
connections have lower gateway priority. This prevents address-pool retirement
from changing the proxy's published-port path.

Application networks are private per generation. Stable dependencies attach to
the corresponding logical networks, without introducing blue/green application
alias ambiguity. Stable reverse dependencies and direct HTTP-to-worker discovery
are unsupported; use a stable queue. HTTP services cannot write shared volumes.
Image-declared volumes must be mapped explicitly. Anonymous/custom/external
volumes and implicit adoption are rejected.

Stable resources are keyed independently of release generation. Initial creation
is supported; changing a stable image, configuration, environment, secrets, mounts,
or network contract requires a dedicated adapter. Same-major database upgrades
are not silently applied. Current maintenance covers controlled stateless
replacement, explicit migration jobs, and PostgreSQL backup/restore.

Jobs require explicit approval and durable execution receipts. Ambiguous jobs
are not replayed after interruption. Application rollback skips historical
migrations and requires their recorded success. Queue delivery semantics and
application idempotency remain application responsibilities.

The tool manages a new owned namespace. Importing existing unmanaged resources
and data is a separate migration project; it does not infer ownership from names.

## Recovery and operations

```bash
aidevops status OPERATION --target production
aidevops inspect --stack demo --target production
aidevops logs --stack demo --service api --tail 100 --target production
aidevops cancel OPERATION --target production
aidevops rollback --stack demo --release RETAINED_HASH --target production
```

For database recovery, [rehearse a selected snapshot](OPERATIONS.md#rehearse-a-snapshot)
before considering a separately approved live restore.

Rollback returns a new reviewable plan based on current state and changes only
this stack's routes. Application rollback never implies a database rewind.
Immediate recovery may use the pre-operation routing snapshot only while the
same operation retains the exclusive host mutation lock.

Workers and schedulers are fenced by disabling restart, draining/stopping,
verifying termination, and removing the inactive container before replacement.
Definitions and images remain available for recovery. HTTP cutover is a group
transition with observed convergence, not a globally atomic switch. Compatibility
must include old code reading newly written data and mixed queue/message versions.

`needs_attention` blocks further mutations. A human administrator can `resume`
under the admitted policy after inspection. An ambiguous job still will not be
blindly recreated. After manual data/runtime reconciliation, `acknowledge` requires
a reason and the fresh fingerprint from `inspect`; it records
`operator_acknowledged`, not verified automated recovery. These actions are not MCP tools.

See [architecture](ARCHITECTURE.md), [PostgreSQL and retention](OPERATIONS.md),
[MCP setup](MCP.md), and [validation evidence](VALIDATION.md).
