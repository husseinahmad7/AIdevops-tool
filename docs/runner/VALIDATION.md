# Validation

Run core contracts with `uv run pytest tests/core -q`. They exercise immutable
artifacts, canonical host authorization, request identity, drift, rollback outcomes,
Compose rejection, the MCP surface, and legacy false-success removal. Their
simulated runtime is not Docker evidence.

On a deliberately disposable real-Docker Linux host with Podman and Restic:

```bash
sudo env AIDEVOPS_DISPOSABLE_HOST=1 .venv/bin/python -m pytest tests/integration -q -s
```

The test refuses existing AIdevops workloads and non-Docker target engines. It
builds a real full-stack fixture, imports images without a target registry, checks
multi-service rollout under traffic, failed readiness and version contracts, scheduler fencing across
Docker restart, a PostgreSQL rehearsal that preserves a post-backup write, and
a separate restore that switches storage and returns to the backed-up count.
Fixtures are labelled and teardown is limited to their resources. Use only a
disposable host: Docker restart is intentional.

Alternatively, `AIDEVOPS_PREPARED_STORE=/path/to/store` consumes a sealed Podman
export produced on another machine. `AIDEVOPS_KEEP_FIXTURE=1` and
`AIDEVOPS_INTEGRATION_REPORT=/path/to/report.json` retain the lab for independent
systemd/SSH/reboot checks. The repository's Runner workflow supplies an ephemeral
Docker host in CI. It does not substitute a Podman daemon for the target.

The optional laptop protocol suite requires an already enrolled disposable host
with separate `operator` and `agent` entries. It performs an approved rollout of
the current release, tests admission retry identity, checks the forced-command
boundary, transfers binary chunks, and talks to the actual MCP stdio server:

```bash
AIDEVOPS_SSH_TEST_TARGETS=/private/test-targets.json \
  uv run pytest tests/integration/test_ssh_protocol.py -q
```

`AIDEVOPS_REUSE_FIXTURE=/private/report.json` with `AIDEVOPS_KEEP_FIXTURE=1`
reuses a retained disposable lab for targeted checks. Update its policy path if
installing the normal service moved the authoritative policy to `/etc/aidevops`.
The release workflow calls the complete Runner workflow before publishing.

## Separate-server validation, 2026-12-13

The [two-server drill](DISASTER-LAB.md) restored the application on a different
VM after the source job finished. It covers an encrypted repository transfer,
data and migration verification, a new write, and fresh ACME certificates
from a private test CA. Public DNS and the existing Pages certificate were
checked separately. See the [machine-readable evidence](disaster-2026-12-13.json).

The [runner build](https://github.com/husseinahmad7/AIdevops-tool/actions/runs/49148620450)
passed 156 core cases on Python 3.11 and 3.13, built the wheel and source
package, and passed nine Docker and four SSH/MCP cases. The later lab setup fix
changed only the disposable test script. The older dated entries below record
the limits at their respective checkpoints.

## Optional reboot and recovery lab

From the repository's Actions tab, run [Recovery lab](https://github.com/husseinahmad7/AIdevops-tool/actions/workflows/recovery-lab.yml)
on `main`. This is a separate manual experiment. It requires a GitHub-hosted
Ubuntu runner with KVM access. GitHub [does not guarantee nested virtualization](https://docs.github.com/en/actions/concepts/runners/github-hosted-runners).
An unavailable guest leaves this evidence outstanding. Never run the provisioning
scripts on a workstation or a production server.

The lab checks the signed checksum list and digest of the [Ubuntu cloud image](https://cloud-images.ubuntu.com/noble/current/)
before boot. It records [cloud-init warnings](https://docs.cloud-init.io/en/latest/explanation/return_codes.html),
requires initialization to complete without errors and separately checks pinned
SSH access, hostname and privilege elevation. The parent generates ephemeral keys
and serves an encrypted Restic repository over restricted SFTP. The guest has
its own kernel, Docker, PostgreSQL, systemd and a test certificate authority.
The parent checks the repository with an independent password copy and tests
HTTPS through a TCP tunnel with hostname and CA validation enabled.

The lab schedules a guest reboot during the candidate's verification period.
It checks the new kernel boot ID, the original operation ID, a repeated
verification attempt, one observation of each completed step, a single
scheduler and the live data count. It sets the Restic cache aside before
rehearsing again under the installed systemd service. The test uses disposable
data and credentials. It publishes no repository, keys, database dumps or VM
images. A passing run covers a guest reboot and recovery across a VM boundary.
The runner and guest share one physical failure domain. Public DNS and ACME,
an independent provider, and rebuilding after complete host loss each need
their own exercise.

## Recovery validation, 2026-12-13

The [runner acceptance run](https://github.com/husseinahmad7/AIdevops-tool/actions/runs/49145285906)
tested [c1c7438](https://github.com/husseinahmad7/AIdevops-tool/commit/c1c7438a0f77ddcf240cc4e8e24c05fc4ce468d5).
Python 3.11 and 3.13 each passed 148 core tests and built both distributions.
The [disposable host job](https://github.com/husseinahmad7/AIdevops-tool/actions/runs/49145285906/job/151179450666)
passed nine real Docker cases in 272.10 seconds and four SSH/MCP cases in
41.44 seconds. The new PostgreSQL case checks that a write made after backup,
the live database container ID and the deployed release all survive rehearsal.
It also checks the verification receipt and removal of temporary resources.
This job uses local Restic storage and HTTP.

Two initial attempts to run the separate VM lab stopped before reboot. The
[first](https://github.com/husseinahmad7/AIdevops-tool/actions/runs/49145297153)
stopped on a cloud-init warning. The
[second](https://github.com/husseinahmad7/AIdevops-tool/actions/runs/49145525634)
completed a guest SFTP rehearsal and a parent-side HTTPS and repository check.
It sampled the previous route immediately after entering verification.
The lab now waits for both backends and HTTPS contracts to converge before
requesting a reboot. The production rollout loop already performs these checks.

The [recovery lab](https://github.com/husseinahmad7/AIdevops-tool/actions/runs/49146000791/job/151181696984)
passed on [e8c23e4](https://github.com/husseinahmad7/AIdevops-tool/commit/e8c23e40fd599a3e511f3ccd810bf827eb411f9e).
The runner source is identical to the acceptance build above. With two new
CI selection tests, the [core suite](https://github.com/husseinahmad7/AIdevops-tool/actions/runs/49145988099)
passed 150 cases on each Python version and both package builds completed.

Both boots reported clean cloud-init status. The guest used Docker 29.1.3, Compose 2.40.3,
Podman 4.9.3 and Restic 0.16.4. The parent verified the original HTTPS version
and read all 13 encrypted packs with `restic check --read-data`. After the
guest reboot, the installed service resumed the same deployment during
verification. The journal recorded each of the 11 completed steps once.
One scheduler was running. Rehearsing from SFTP again with a fresh cache
preserved the new release and the post-backup write. The parent's HTTPS check
then saw the candidate version.

See the [source digest and separate evidence records](recovery-2026-12-13.json).
The lab used private test certificates, a TCP tunnel and an SFTP repository
on the parent. Public HTTPS reachability and recovery from a physically
independent provider after host loss remain untested.

## Runner review, 2026-12-13

The [public acceptance run](https://github.com/husseinahmad7/AIdevops-tool/actions/runs/49122235333)
tested [commit 1b146ae](https://github.com/husseinahmad7/AIdevops-tool/commit/1b146ae219cfa4e290638010e34c67e233e5515e).
Both Python 3.11 and 3.13 passed 132 core tests and built source and wheel
packages. The disposable Ubuntu VM passed eight Docker cases in 236.23 seconds
and all four restricted SSH/MCP cases in 42.11 seconds. The timing covers the
individual test commands. It excludes image and environment setup outside them.

The new Docker case pauses the background worker while HTTP remains available.
Fresh verification fails, names the paused worker and still reports the HTTP
checks. After the worker resumes, the case requires fresh successful evidence.
The test also checks that Docker reports the expected log driver and options.

The CI workflow retains the disposable Docker fixture for a second test step.
It installs the host runner and enrolls separate, temporary operator and agent
keys. A dedicated SSH listener binds only to loopback. The tests exercise the
forced gateway, separate approval and request replay, binary transfer and real
stdio MCP inspection and verification. The CI bootstrap is for a fresh GitHub
VM only. Use the enrolled inventory procedure above for a separate test host.

No whole-host reboot, external network path, provider DNS or HTTPS, remote
backup destination or complete host-loss restore was exercised in this run.
The [evidence record](review-2026-12-13.json) identifies the tested source.

## Continuation evidence, 2026-12-02

### Public repository acceptance

The [public Runner workflow](https://github.com/husseinahmad7/AIdevops-tool/actions/runs/46842331172)
passed 102 core contracts on both Python 3.11 and 3.13, package builds, and all
seven real-Docker acceptance cases. Its seven Docker cases passed together in
229.21 seconds, including application-version rejection before cutover, fresh
stack verification, Docker restart fencing, PostgreSQL local restore/cutover,
and systemd runner restart recovery. Four SSH/MCP cases were skipped because no
enrolled disposable SSH targets were configured. Whole-host reboot, provider
ACME/HTTPS and off-host host-loss recovery were not exercised by this run.

An initial run failed during image preparation: Ubuntu's packaged Podman lacks
the newer pull-policy flag. Packaging now inspects local images first, pulls
missing or wrong-platform images with portable arguments, and tags the inspected
immutable ID. Matching local images remain usable without a registry. The failed
run remains visible; it was not reclassified as a passing native test.

The [publication evidence](publication-2026-12-02.json) binds the tested runner
source digest and commit. The introduction page is published separately through
GitHub Pages, with desktop/mobile browser, keyboard, copy, and reduced-motion
checks. Two automated GitHub HTML documentation requests were rate-limited;
their paths exist in the published repository. Pages itself and its assets
returned successfully.

### Earlier local continuation

The Farah/Schooms continuation passes 97 core tests on local Python 3.13,
including actual local HTTP exchanges for Host headers, version/schema assertions,
asset checksums, redirects, body limits, truncated responses, slow headers, and
routed convergence. Container, operation, approval and concurrency cases use
explicit simulators. Ruff, all pre-commit checks, actionlint, and wheel/source
distribution builds pass. The
[dated evidence record](validation-2026-12-02.json) binds the runner source digest.

All eleven integration tests were skipped locally by their explicit environment
guards. The updated seven-case Docker suite and four SSH/MCP cases still require
a deliberately disposable real Docker host and enrolled test credentials. The
new staged bridge-address probes, current verification RPC, and worker drain
timeout correction had no fresh native evidence at that checkpoint; the public
acceptance result above supersedes its Docker/systemd gap. The October results below apply
to their recorded source digest, not automatically to the current source.

## Recorded local evidence, 2026-10-29

The implementation was exercised on a separate Ubuntu 24.04 QEMU/KVM guest with
real Docker 29.1.3 and PostgreSQL 17, using actual Podman 5.8.6 exports from the
laptop. This was a disposable host with test-only keys, policy, and data.

- 54 core contracts passed on Python 3.13.16.
- All six Docker acceptance cases passed together: traffic-preserving blue/green,
  failed readiness with retained service, rollback without migration replay,
  scheduler fencing across Docker restart, PostgreSQL backup/isolated restore/data
  cutover, and systemd resume after a runner SIGKILL.
- All four SSH/MCP acceptance cases passed together against the installed service:
  forced command, separate approval, idempotent submission, binary transfer,
  actual stdio MCP discovery/inspection, and refusal of administrative credentials.
- The installed daemon remained active across a Docker service restart. Managed
  containers had the native bounded `local` log policy.
- The final candidate was rebooted during its verification step. The enabled
  service resumed the same operation to success, kept the stored event count,
  and left exactly one active scheduler and four owned stack networks.
- Wheel and source distribution builds, Ruff, and all pre-commit checks passed.

The [machine-readable evidence](validation-evidence.json) records the source
digest, versions, reboot identity change, and observed operation outcome.

Live testing found and corrected Podman's legacy archive links, Docker's local
manifest/config identity difference, an ignored routing filename extension,
gateway changes during network retirement, and retention mixing repositories.
A VM clock gap also produced a failed readiness/recovery observation; it stayed
failed and was reconciled explicitly before later tests. No failed action was
converted into a synthetic success.

Before production use, execute the provider-specific HTTPS/DNS path, off-host
S3/SFTP backup and host-loss recovery, the
PostgreSQL-major/image/extension matrix in use, file-log reopen behavior, and
cross-architecture builds if needed. Missing evidence remains missing; it is not
a passing deployment guarantee.
