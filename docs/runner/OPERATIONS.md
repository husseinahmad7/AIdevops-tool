# Data, logs, and retention

## PostgreSQL backup and restore

Configure one application database in `aidevops.yml`. The adapter covers PostgreSQL
15–18, matching the original image/client. It records locale, encoding, extensions,
roles, and recovery assertions. Custom tablespaces are rejected.

Provision immutable secret versions for the Restic password and any provider
credentials. Configure the host-owned `backup` policy using your own secret
references and repository address.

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

For [Restic over SFTP](https://restic.readthedocs.io/en/stable/030_preparing_a_new_repo.html),
use `sftp:user@backup-host:/repository`. Pin the SSH host key and test unattended
key-based access from the host runner account. Initialize the encrypted
repository with Restic through your existing trusted administration workflow.
Production requires a declared off-host S3/SFTP destination. Check that the
storage remains available after losing the source server. The URL alone
cannot establish that. Retain the password, provider/SSH access, and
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

Dumping requires private local workspace. The runner estimates space from
database and artifact sizes. Concurrent growth can still exhaust it.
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

## Rehearse a snapshot

Use the full 64-character snapshot ID from `backups`. Configure at least one
boolean SQL assertion that checks real application data. The default
`SELECT 1` checks connectivity only. The example checks that the events table
contains at least one row. Have the approving operator review the database,
image, snapshot, repository identity and `live_storage_cutover: false`
before authorizing the plan on the host.

```bash
aidevops backups --stack demo --target production
aidevops rehearse --stack demo --snapshot FULL_SNAPSHOT_ID --target production
aidevops approve REHEARSAL_PLAN_HASH --target production
aidevops apply REHEARSAL_PLAN_HASH --target production
aidevops backups --stack demo --target production
aidevops verify --stack demo --target production
```

The runner verifies the repository identity, snapshot tags, file manifest and
checksums. It restores roles and data into a fresh, network-isolated PostgreSQL
container and checks the configured assertions, major version, locale and
extensions. The live volume, writers, routes and release stay in place. Allow
disk space for both the download and a second database. The rehearsal holds
the host mutation lock and shares CPU, memory and disk with the application.

The runner removes its scratch container, volume and downloaded data before
recording success. A cancellation takes effect at a safe boundary. A cleanup
failure requires inspection and leaves the operation in `needs_attention`.
Match `verification_operation` to the operation you just ran and check
`verification_action` and `verified_at`. An older successful verification
stays visible if a later attempt fails. The original backup operation stays
in `operation`. Earlier versions may have no verification receipt.

## Replace live storage

**This operation interrupts writers and replaces live data.** Prepare for
the loss of writes made after the snapshot. A rehearsal approval cannot
authorize this plan. Use the new hash returned by `restore`.

```bash
aidevops restore --stack demo --snapshot FULL_SNAPSHOT_ID --target production
aidevops approve RESTORE_PLAN_HASH --target production
aidevops apply RESTORE_PLAN_HASH --target production
aidevops verify --stack demo --target production
```

The runner repeats the isolated checks before quiescing writers and switching
database storage. It preserves the original volume and fences the old database
container against restart. A verification receipt records the isolated check
only. Check the operation result and current service health to confirm cutover.
Failure stops for inspection without automatically rewinding data.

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

Keep recovery work on an isolated replacement host until checks pass. The
[separate-server drill](DISASTER-LAB.md) uses a known, synthetic, single-stack
backup. Its bootstrap code is a test fixture. Production recovery requires
operator review and a provider-specific runbook.

1. Fence the old server and its writers. Record the last accepted writes,
   recovery point and intended traffic switch. Obtain the exact snapshot ID,
   repository identity, password and provider access independently.
2. Provision a clean host with the matching runner. Keep ingress private,
   timers disabled and the worker stopped. Verify the encrypted repository,
   restore into a private directory, and check the manifest, metadata,
   database image, roles, extensions and expected application artifacts.
3. Restore the consistent SQLite backup, referenced artifacts and immutable
   secret versions. Check SQLite integrity. Establish a new SSH identity,
   local inventory, root policy and principals. Revoke copied approvals.
   Review all in-flight operations before starting any worker. Never blindly
   replay a migration or an uncertain operation.
4. The SQLite copy predates the backup's final ledger entry. Reconcile that
   admission using the independent snapshot and repository receipts. Verify
   and register the exact snapshot, reload the sealed images and review a
   new restore plan on the replacement host. There is no general-purpose
   automatic host-state importer.
5. Apply the separately authorized restore on fresh storage. Check actual
   data, migration receipts, scheduler count, worker health, both read and
   write paths and TLS from a second client. Compare against the expected
   recovery point. Reconcile later writes before reopening traffic.
6. Confirm old writers remain fenced. Switch DNS or proxy routes, monitor
   external responses and re-enable backup timers. Remove temporary plaintext
   workspaces and drill-only access after verification.

A successful exercise with a single PostgreSQL database leaves other writable
volumes, queued side effects and point-in-time recovery to their own procedures.
