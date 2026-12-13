# Data, logs, and retention

## PostgreSQL backup and restore

Configure one application database in `aidevops.yml`. The adapter covers PostgreSQL
15–18, matching the original image/client. It records locale, encoding, extensions,
roles, and recovery assertions. Custom tablespaces are rejected.

Provision immutable secret versions for the Restic password and any provider
credentials. Then set the host-owned `backup` policy:

```json
{
  "repository": "s3:https://storage.example.com/backups/demo",
  "off_host": true,
  "recovery_material_external": true,
  "password_ref": "restic@IMMUTABLE_VERSION",
  "environment": {
    "AWS_ACCESS_KEY_ID": "storage-key@IMMUTABLE_VERSION",
    "AWS_SECRET_ACCESS_KEY": "storage-secret@IMMUTABLE_VERSION"
  },
  "keep_daily": 7
}
```

SFTP repository syntax is `sftp:user@backup-host:/repository`. Initialize the
encrypted repository with Restic through your existing trusted administration
workflow. Production requires a declared off-host S3/SFTP destination. The tool
cannot infer physical fault-domain independence from a URL: the operator must
ensure storage is independent. Retain the password, provider/SSH access, and
recovery credentials outside the source host and independently of this repository.

```bash
aidevops backup --stack demo --target production
aidevops approve PLAN_HASH --target production
aidevops apply PLAN_HASH --target production
aidevops backups --stack demo --target production
```

A backup includes a consistent logical dump, global roles, checksummed metadata,
a consistent SQLite backup, policy, referenced application secrets, and active/
last-good executable artifacts. It does not tar live PostgreSQL data files. It
does not claim consistency across multiple independently dumped databases or
other writable application storage. Uploaded snapshots initially have
`verified=false`.
Dumping requires private local workspace. Admission estimates space from database
and referenced artifact sizes; concurrent database growth can still exhaust it.
Successful upload/restore removes plaintext payloads. Interrupted workspaces and
preserved original data volumes require inspected administrator cleanup.

After upload, retention keeps the newest snapshot on each of the last `keep_daily`
dates and protects the most recent restore-verified snapshot. It forgets only
exact snapshot IDs in this stack's ledger with both expected repository tags.
Snapshot metadata binds the repository identity and configured location. Changing
repositories preserves the old ledger but does not prune through the new provider.
Restore requires the original destination and matching repository identity.
Retention failure makes the operation fail while the uploaded snapshot remains
visible in the ledger.

```bash
aidevops restore --stack demo --snapshot FULL_SNAPSHOT_ID --target production
aidevops approve PLAN_HASH --target production
aidevops apply PLAN_HASH --target production
```

Applying a restore is destructive maintenance. The runner downloads and verifies
the selected stack-owned snapshot, initializes an isolated same-image PostgreSQL
container on fresh storage with no network, restores roles/data, and checks
single-SELECT boolean assertions. Only after those checks does it quiesce writers
and switch database storage. Original storage remains available and old database
containers are removed/fenced, not left restartable. Failure stops for inspection;
it does not automatically rewind data. This is not a read-only rehearsal command.

## Timers

For automatic daily backups, add the stack to `scheduled_backup` and give the
non-enrollable `_scheduler` principal read/plan/apply access to that stack. The
root policy itself authorizes the bounded backup recipe. Configure and verify
the destination before installing timers:

```bash
sudo /opt/aidevops/venv/bin/aidevops-host install-timers
```

Daily backup timers use 02:00 UTC with up to 15 minutes of jitter and catch up
after downtime. Admission uses a per-stack/day/policy request identity. Check
backup results in the durable ledger; scheduler admission alone is not proof of
a successful snapshot.

## Container and file logs

Managed containers use Docker's `local` driver with `max-size=10m`, `max-file=5`,
compression, and a bounded nonblocking buffer. This avoids application stdout
blocking at the cost of possible drops; log completeness is not guaranteed.
Changing global Docker defaults and restarting Docker are not necessary.

`verify` and `verify_stack` return `log_policy_match` per live service. A true
value means Docker reported the expected driver and all five configured options.
False identifies different settings. Null means there was no configuration to
compare. This field is diagnostic and separate from the service health result.
It cannot establish that every message arrived or a rotation already took place.
See Docker's [local driver options](https://docs.docker.com/engine/logging/drivers/local/)
and [non-blocking delivery behavior](https://docs.docker.com/engine/logging/configure/#configure-the-delivery-mode-of-log-messages-from-container-to-log-driver).

Bounded tails are labelled by container/service/generation. Before removing old
containers the runner retains a bounded, best-effort-redacted diagnostic snapshot.
Audit/operation records are separate from application logs. Their quota blocks
new mutations rather than silently deleting execution evidence.

Optional `file_logs` entries declare literal non-symlink paths below
`/var/log/aidevops/STACK`, a managed service, rotation size/count, and a supported
HUP/USR1/USR2 reopen signal. The operator must provision the path and ensure that
the application supports reopening. The runner uses native logrotate with rename
and reopen, never copytruncate or external rotation of Docker's internal files.
This hook rotates already provisioned host-visible application files. It does not
add writable host binds from a project; stdout/stderr is the default supported
path. If an application writes inside its own named data volume, an administrator
must first expose its log directory at the declared host location.

Search indexing and archive retention are optional. Existing Elasticsearch/log
analysis services remain available through the legacy profile.

## Artifact storage and collection

Artifact uploads are bounded by host quota and free-space reserve. With
`gc_enabled=true`, hourly maintenance retains current/last-good releases, recent
releases, unexpired approvals, active/uncertain operations, and backup references.
Collection is blocked while reconciliation is outstanding. Fresh unreferenced
blobs have a grace period for uploads. It never deletes application volumes or
uses `docker system prune`. Only recorded tool-imported image tags with no
external tags or container references are eligible; old owned connectivity can
be disconnected only when no application endpoint uses it.
Successful rollout retirement removes inactive owned generation networks and
completed old jobs even when artifact collection is disabled. Durable job receipts
remain in the journal; ephemeral connectivity must not accumulate address pools.
`rollback_seconds` is a minimum artifact retention window measured from the last
current/previous reference. It does not keep an old HTTP container serving traffic;
rollback starts the retained definition against current data.

## Host-loss procedure

Recover through a trusted admin channel with independently available Restic/SSH
credentials. Restore the encrypted runner bundle to a private directory; verify
its checksums. Install the matching runner, restore policy and immutable secret/
artifact versions, and use SQLite's consistent backup file rather than copying
WAL fragments. Re-establish the trusted SSH host identity/inventory deliberately.
Inspect in-flight operations before enabling mutation timers. Restore the database
on fresh storage and validate application assertions before exposing traffic.
The runner-state snapshot precedes the backup's final ledger entry: reconcile old
admissions, verify and register the chosen repository snapshot in the ledger, and
reload retained images before creating the new restore plan. This release does
not provide an automatic host-state importer.

This procedure requires an operator-led recovery exercise for the actual hosting
and backup provider. A successful local restore test is not proof of an off-host
disaster-recovery exercise or point-in-time recovery.
