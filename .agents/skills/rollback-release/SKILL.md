---
name: rollback-release
description: Plan and observe an AIdevops application rollback to a retained release. Use for application recovery; database restoration is separate.
---

Inspect the current stack and select the exact retained release requested by the user. Request a rollback plan against current host state; never replay an old routing snapshot or reuse a deployment approval.

Check backward data and queue compatibility, secret-version availability, and worker handover. Old code must read data written by the newer release. A matching schema alone is insufficient evidence.

Apply only the host-authorized plan. Later rollback changes only the selected stack's owned routes and preserves subsequent deployments of other stacks. Never delete volumes or rewind PostgreSQL implicitly.

Track the operation through terminal observations. Report action and recovery outcomes separately. Missing or inconclusive observations remain unresolved even if an HTTP endpoint currently answers.

After the operation settles, call `verify_stack` and check the retained release identity against the observed result. Its HTTP contracts and container checks describe current application evidence, not a database rewind or independent restore validation.
