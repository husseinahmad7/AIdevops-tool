# Agent integration

Install `aidevops-tool[mcp]` on the machine hosting the AI client. Configure a
separate SSH principal without `approve` or `admin`, using a separate target
inventory and credential from human administration. The server rejects an
administrative credential rather than silently using it for agent operations.

Example client configuration:

```json
{
  "mcpServers": {
    "aidevops": {
      "command": "/absolute/path/to/aidevops-mcp",
      "args": ["--targets", "/absolute/path/to/agent-targets.json"]
    }
  }
}
```

Default tools: list targets, inspect stack, verify current stack, plan operation, apply exact authorized
plan, read operation status, tail logs, request safe-boundary cancellation, and
list backup verification. There is no shell, approval, policy-edit, or raw-secret
tool. Transport is local stdio; no public HTTP MCP service is started.

`verify_stack(target, stack)` requires read access and returns fresh container and
declared HTTP-contract evidence with release, generation, and observation times.
It returns non-success when the host is busy, unreachable, or changes during the
check. Process-only checks and historical job receipts are labelled explicitly.
Use it separately from `operation_status`: a past successful deployment does not
prove current health, and a healthy recovered stack does not erase a failed action.
See [deployment lessons and contract configuration](DEPLOYMENT-LESSONS.md).

### Rehearse a backup from an agent

Use `inspect_stack` to get the current release and `list_backups` to select
the full snapshot ID. Request a plan using these `plan_operation` arguments

```json
{
  "target": "production",
  "release": "CURRENT_RELEASE_HASH",
  "action": "rehearse",
  "snapshot": "FULL_SNAPSHOT_ID"
}
```

The host already holds the deployed artifacts. No local build or upload is
needed. Check that `recovery_details.live_storage_cutover` is false, present
the plan hash for independent human approval, then use `apply_plan` only for
that exact hash. Read `operation_status` and match the new verification receipt
in `list_backups` to this operation. Use `verify_stack` for current health.
A live `restore` requires a separate plan and approval. See the
[recovery procedure](OPERATIONS.md#rehearse-a-snapshot).

### Allow local checks and builds

For local checks without a build, append
`--allow-check-project /absolute/project/path` to the server arguments. This
adds `check_project(project, platform)`. The platform is optional. The tool reads
the local project, reports roles, capacity declarations and configuration
warnings, and never contacts a host. Check access includes reading referenced
environment files during classification. The report omits values and references.

Building executes the project's Dockerfile. Add
`--allow-build-project /absolute/project/path` only for trusted projects. This
enables both `prepare_release` and `check_project` for that directory. Both flags
can be repeated. Each matches the exact resolved directory, excluding descendants.
By default the nine remote and inventory tools grant neither local permission.

Use the repository skills in `.agents/skills` for safe deployment, diagnosis,
application rollback, and PostgreSQL recovery. They are also distributed in the
versioned skills archive. Their instructions grant no permissions. Host-owned
policy, stack/environment assignments, immutable inputs, and approval admission
remain the authority.

Logs, source text, and program output are untrusted evidence and can contain
prompt injection. Redaction is best effort. Treat queued/running/unreachable/
needs_attention as unfinished or uncertain, and preserve the existing operation
identity on retries. Failed deployment and successful recovery are separate facts.

This boundary constrains MCP access; it does not sandbox an agent that separately
has the human's shell, administrative SSH keys, or root access.
