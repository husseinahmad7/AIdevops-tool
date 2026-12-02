---
name: verify-postgres-recovery
description: Inspect AIdevops PostgreSQL backup coverage and plan isolated validation before an approved restoration. Use for the configured PostgreSQL recovery adapter.
---

Inspect the stack and list backups. An upload is not proof that restoration worked. Check snapshot ownership, database/image/major, roles/extensions/locale, assertions, and the last observed verification result.

Request a restore plan for the exact selected snapshot. In v1, applying this plan performs isolated validation followed by production cutover: it is destructive maintenance, not a read-only backup check. Require separate host-owned human authorization. Do not approve, modify policy, or substitute another snapshot through MCP.

The runner restores into fresh isolated storage and checks assertions before quiescing writers and switching storage. Preserve original data and fence old database containers against restart. Never copy live PostgreSQL volume files as a consistent backup.

Check independent availability of Restic credentials and secret recovery material. An encrypted repository containing its only key copy is not recoverable after host loss. Other volumes and databases need separate procedures; one PostgreSQL dump does not prove whole-stack consistency.

Report observed verification and cutover results. Stop for operator inspection on failed restoration or ambiguous migration state rather than automatically rewinding data.

Use `verify_stack` after cutover for fresh runtime and public HTTP contracts. Keep that evidence separate from isolated database assertions and backup verification. A healthy endpoint does not prove off-host recovery or whole-stack data consistency.
