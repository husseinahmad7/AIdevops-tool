# Operational boundaries

```mermaid
flowchart LR
  CLI[Human CLI] --> SSH[Restricted SSH gateway]
  MCP[Local MCP with agent key] --> SSH
  SSH --> API[Host policy and canonical plans]
  API --> DB[(SQLite journal and approvals)]
  DB --> RUN[Single locked executor]
  RUN --> DOCKER[Docker Compose and owned resources]
  RUN --> PROXY[Traefik generation routes]
  RUN --> BACKUP[PostgreSQL adapter and encrypted Restic repository]
  ART[Podman content-addressed release] --> SSH
```

The host is the authority. Its public identity, environment assignments, principal
capabilities, secret scopes, automatic recipes, and approval expiration cannot be
overridden by request parameters. A human reviews a canonical plan; admission
checks its policy, artifact, runtime, secret, and deployment-generation bindings,
consumes approval, and records an operation in one SQLite transaction.

An operation is an asynchronous command. SSH loss does not own its lifetime.
Principal plus request ID identifies admission; repeating it returns the same
operation. The systemd worker observes the durable queue. An OS lock serializes
host mutations, including routing, recovery, and collection. SQLite uses WAL and
FULL synchronization; intent precedes each effect and the observed checkpoint
follows it. Recovery after interruption inspects existing resources before acting.

This is a sequence of compensatable steps, not a distributed transaction.
Immutable artifacts make the executable input reproducible. Private generation
networks separate blue/green aliases. Stable resources have independent immutable
contracts. Worker/scheduler handover disables restart and verifies termination
before replacement. Jobs have durable intent/success receipts; ambiguity stops
execution instead of claiming exactly-once side effects.

HTTP promotion checks every router and a real routed response. Group convergence
is observed, not globally atomic. The application declares compatibility across
mixed code, data, and messages. Immediate compensation holds the same host lock
and preserves other stacks' routes. A later rollback is a new authorized command
against current data. Data restore is separate, explicit maintenance.

Backup upload, isolated rehearsal and live restore have different plan hashes.
The last two bind the full snapshot ID and ledger metadata to the reviewed
repository and current release. Both restore into network-isolated storage.
Only a restore plan can enter live cutover. Rehearsal records its receipt
after cleanup, leaving the original backup operation and live generation intact.

| Condition | Recorded behavior |
| --- | --- |
| Approval missing, expired, consumed, or drifted | Admission fails; no rollout starts |
| Client disconnects | Host continues; reconnect using the existing operation |
| Runner is killed or host reboots | Worker resumes journal; uncertain jobs stop for reconciliation |
| Readiness or routed verification fails | Action remains failed; recovery outcome is recorded separately |
| Rehearsal assertion fails | Remove owned scratch data and fail without changing the live database |
| Rehearsal cleanup is uncertain | Stop with `needs_attention` and withhold a new verification receipt |
| Restore fails after data maintenance starts | Stop with `needs_attention`; preserve original storage |
| Runtime/provider is unreachable | Error/unknown observation; never synthetic success |
| Audit or artifact quota is reached | Block new mutations; retain execution evidence |

The daemon stays available across Docker service restarts. Docker availability is
checked for admission and effects. MCP grants no shell, approval, policy editing,
or secret-reading tools. Its server rejects administrative SSH credentials;
skills describe workflows and confer no authority.
