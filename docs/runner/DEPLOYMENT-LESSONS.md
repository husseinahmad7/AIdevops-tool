# Deployment lessons applied, 2026-12-02

The review used the owner's Farah Events deployment records and
`husseinahmad7/schooms` on GitHub. These are observations of documentation,
workflows, and recorded results, not a new deployment of either application.
Private addresses, credentials, database names, and customer data are omitted.

## Evidence and resulting changes

| Observation | Consequence for AIdevops |
| --- | --- |
| Farah distinguishes prepared artifacts, VPS handoff, runtime verification, and public acceptance. A passing build did not prove the handoff worked. | Keep operation receipts separate from `verify` observations. Include host, release, generation, timestamps, and current container evidence. |
| Farah's CI investigation recorded about eight minutes elapsed but roughly 65 aggregate runner-minutes for one run. | Select affected CI lanes, run formatting once, and cancel superseded PR checks. Elapsed time alone cannot estimate billing. |
| Farah's routing notes describe reload convergence races. | Require two consecutive complete routed verification sweeps, with bounded retries of observations. Do not retry migrations or cutovers as probes. |
| Schooms promotes the tested commit and compiled browser assets together. Its staging smoke test exercises authenticated login. | Add expected JSON values, headers, and asset byte checksums. Public GET checks cover declared contracts; authenticated browser acceptance remains an application-specific test. |
| Schooms preserves `.env`, private files, writable storage, and runtime ownership across deployment. | Continue immutable host secret references and stable resource contracts. Do not copy production state into release artifacts or make writable HTTP volumes implicitly replica-safe. |
| Schooms has long-running queue jobs and separate staging side-effect controls. | Honor the supported worker drain window (1–600 seconds), including the child-command timeout, and Docker healthchecks. A running process is weaker evidence than a heartbeat healthcheck. Keep staging secrets and external effects isolated. |
| Both applications need recovery that preserves accepted writes. | Application rollback runs old code against current data. Database restoration stays separate, destructive maintenance with its own host authorization. |

Farah source checkout inspected: `f042657b026c72157297f6df95943423cf275ad6`.
Reviewed `ops/cd/README.md`, `qa/ci/CD-VERIFICATION.md`, and related deployment
records in the owner's local checkout. Additional uncommitted backup/retention
notes are design input, not proof that those mechanisms ran in production.
The CI usage example is linked to the
[recorded Farah run](https://github.com/husseinahmad7/farah-events/actions/runs/43381282025);
its recorded estimate is historical, not a current tariff or a measured saving
for this repository.

Schooms source inspected at immutable commit
`8ff15cc21e185f9d11fc9ecb336d5184fa0542d4`:
[production notes](https://github.com/husseinahmad7/schooms/blob/8ff15cc21e185f9d11fc9ecb336d5184fa0542d4/docs/production-deployment-2026-06-10.md),
[Linux hosting](https://github.com/husseinahmad7/schooms/blob/8ff15cc21e185f9d11fc9ecb336d5184fa0542d4/docs/hosting-linux-nginx-horizon.md),
and [CI workflow](https://github.com/husseinahmad7/schooms/blob/8ff15cc21e185f9d11fc9ecb336d5184fa0542d4/.github/workflows/ci.yml).
Deployment jobs are disabled in the inspected workflow; deployment notes alone
do not establish a currently active automatic pipeline.

## Declare the application's public contract

Add `verification` beside `services` in `aidevops.yml`:

```yaml
verification:
  api:
    - path: /health
      headers: {Content-Type: application/json}
      json_equals:
        /version: v2
        /schema: 79
  web:
    - path: /assets/app.CONTENT-HASH.js
      body_sha256: REPLACE_WITH_64_LOWERCASE_HEX_CHARACTERS
      max_bytes: 2097152
```

Replace the asset path and checksum with values from the actual compiled output.
Update version expectations together with the image's public version value.
Use a source/build identity rather than the sealed release hash inside its own
manifest. The executable [full-stack fixture](../../examples/full-stack/aidevops.yml)
includes working version checks without placeholder asset assertions.

Contracts are limited to eight additional checks per declared HTTP service.
Paths must be origin-relative ASCII paths. Checks issue GET only, accept exact
2xx statuses (200 by default), and never follow redirects or send credentials.
The existing readiness path still accepts any 2xx. Configure only read-only
endpoints: HTTP GET by itself does not guarantee an application has no side effects.

Header comparisons ignore header-name case and reject duplicate observed values.
JSON assertions use RFC 6901 pointers and exact scalar types, including a
distinction between `true` and `1`. Duplicate JSON keys and non-finite numbers
fail. Body checksums cover the bytes returned with `Accept-Encoding: identity`.
Bodies are limited to 64 KiB by default, configurable up to 2 MiB. Checks have
five-second request deadlines and bounded rollout retry windows. Expectations
must contain public values; secret values do not belong in artifacts.

Before cutover, the Linux Docker host probes the new container's inspected,
owned bridge address using its declared Host header. After cutover it checks
Traefik's selected backend, the generation response header, and the same contracts
through the routed endpoint. HTTPS retains certificate trust and hostname checks.
This does not replace provider DNS/TLS testing, browser acceptance, database
recovery assertions, or application-specific queue heartbeat checks.

## Ask for current evidence

```bash
aidevops --targets /path/to/agent-targets.json verify --target production --stack demo
```

The MCP equivalent is `verify_stack(target, stack)`. Both require only the host's
`read` capability. Output identifies the current release/generation and whether
each service has process-only, container-healthcheck, or historical job evidence.
Jobs are not rerun. HTTP results identify assertion categories and check indexes;
response bodies and asserted values are not returned.

The CLI exits 0 for `passed`, 2 for `failed` or `unknown`, and 1 for a request or
configuration error. A busy host, missing stack, unreachable HTTP endpoint, or
runtime/liveness change during observation is not success. Verification takes
the host lock without waiting, so deployment cannot cut over halfway through the
check. It does not change the historical operation outcome or authorize any action.

## CI selection and remaining adapter work

`scripts/select_ci.py` compares the tested checkout with a validated base SHA.
Deleted or moved files select both affected paths. Missing history, malformed
events, manual runs, and reusable release validation select full checks. Unknown
shared paths also select all lanes. A known docs-only change skips runner tests
and the legacy service matrix; formatting still runs once. Runtime/example changes
select core and real-Docker acceptance. Core-test changes select core checks.
Legacy changes select affected services plus core authorization contracts.
Version-tag release validation explicitly requests the complete runner suite.

These are job-selection changes, not measured billing savings. CI discovery and
formatting still consume runner resources. Provider evaluation is separately
recorded in [the dated free-service review](FREE-SERVICES.md).

Schooms uses native PHP-FPM, MariaDB, Redis, Horizon/Supervisor and, for on-premises
Windows, PM2. The current adapter operates Docker Compose and PostgreSQL recovery.
Supporting Schooms unchanged requires a distinct native-runtime adapter, a MariaDB
backup/restore adapter, long-job handover validation, writable-storage recovery,
and application-specific authenticated smoke tests. No automatic adoption,
native deployment support, or MariaDB restoration is claimed by this change.
Schooms' documented 7,800-second queue stop window also exceeds this adapter's
600-second drain limit; it requires explicit adapter work rather than copying
that workload into the current HTTP/worker lifecycle contract unchanged.

## Follow-up review, 2026-12-13

### Catch configuration problems before running a build

[Compose configuration validation](https://docs.docker.com/reference/cli/docker/compose/config/)
supports a quiet validation mode. AIdevops also needs to understand lifecycle
roles, secrets and capacity declarations, so its offline `check` command uses
the same compiler as `package`. See the [local check guide](README.md#check-a-folder-offline).
The host repeats lifecycle checks on uploaded releases. For example, a disabled
healthcheck cannot satisfy `service_healthy`, and only an actual job can
satisfy a completion dependency. Docker documents the
[dependency conditions](https://docs.docker.com/compose/how-tos/startup-order/)
and [healthcheck overrides](https://docs.docker.com/reference/compose-file/workload-spec/).

### Keep checking after the first good HTTP response

[Kamal's proxy documentation](https://kamal-deploy.org/docs/configuration/proxy/#healthcheck)
describes a readiness poll that ends after startup. For a stack with a scheduler
and workers, HTTP can still serve a correct version while background processing
has stalled. Docker distinguishes [paused and restarting states](https://docs.docker.com/reference/cli/docker/container/ls/#status)
from [healthcheck results](https://docs.docker.com/reference/dockerfile/#healthcheck).
The runner checks both signals, the expected image and generation, and competing
worker or scheduler instances before cutover and after routed checks during the
soak period. Failed recovery still requires operator attention.

The fixture refreshes a container-local heartbeat file only after its database
transaction commits. A Docker healthcheck looks for a heartbeat less than ten
seconds old. Its retries govern when Docker marks the container unhealthy. In a
real queue application, tie this signal to useful progress and choose timeouts
for the workload. The CLI and MCP `verify` observations remain on demand. They
do not replace monitoring for missed schedules or failures after the soak.

### Avoid duplicate work without reusing stale evidence

On the full-stack example, a command-recording test counts one Podman build
for the four application roles, plus three image exports total including
PostgreSQL and ingress. The previous loop invoked four builds and six exports.
The test changes build arguments and targets to verify that those split the
builds. These are invocation counts, not a measurement of wall-clock or cost
savings. A new invocation starts with an empty in-memory cache.

Fresh verification uses two Docker inventory snapshots per successful request,
one on each side of the HTTP checks. Each supplies both the runtime fingerprint
and liveness evidence. A change between them returns `unknown`. Inspecting a
stack takes one snapshot. The client checks host identity once per MCP tool
call that contacts the host and discards the client after that call.
