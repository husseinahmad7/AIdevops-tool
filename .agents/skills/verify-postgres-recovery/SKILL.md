---
name: verify-postgres-recovery
description: Inspect AIdevops PostgreSQL backup coverage and plan an isolated rehearsal without replacing live storage. Use for the configured PostgreSQL recovery adapter.
---

Inspect the stack and list backups. An upload is not proof that restoration worked. Check snapshot ownership, database/image/major, roles/extensions/locale, assertions, and the last observed verification result.

For a recovery check, use `inspect_stack` for the current release and `list_backups` for a full snapshot ID. Request `plan_operation` with `action="rehearse"` and the exact release and snapshot. Check `recovery_details.live_storage_cutover` is false. Review capacity for a full download and a second database. Require host-owned human authorization. Do not approve, modify policy, or substitute another snapshot through MCP.

Submit only the authorized hash. Wait for the terminal operation status and match `verification_operation`, `verification_action` and `verified_at` in the backup ledger. A previous successful receipt can outlive a newer failure. The rehearsal must remove its isolated resources and preserve the live database. Stop for inspection if cleanup is uncertain.

Only request `action="restore"` for an explicit decision to replace live storage. Require separate human approval for the new hash and account for writes since the snapshot. The runner repeats isolated checks before quiescing writers and switching storage. Preserve original data and fence old database containers against restart. Never copy live PostgreSQL volume files as a consistent backup.

Check independent availability of Restic credentials and secret recovery material. An encrypted repository containing its only key copy is not recoverable after host loss. Other volumes and databases need separate procedures; one PostgreSQL dump does not prove whole-stack consistency.

Report observed verification and cutover results. Stop for operator inspection on failed restoration or ambiguous migration state rather than automatically rewinding data.

Use `verify_stack` after cutover for fresh runtime and public HTTP contracts. Keep that evidence separate from isolated database assertions and backup verification. A healthy endpoint does not prove off-host recovery or whole-stack data consistency.
