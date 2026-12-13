import asyncio
import json

from aidevops.mcp_server import create_server


def test_default_tool_surface_has_no_approval_shell_or_local_build(tmp_path):
    targets = tmp_path / "targets.json"
    targets.write_text(json.dumps({"targets": {}}))
    server = create_server(targets, tmp_path / "store")
    tools = asyncio.run(server.list_tools())
    names = {tool.name for tool in tools}
    assert names == {
        "list_targets",
        "inspect_stack",
        "verify_stack",
        "plan_operation",
        "apply_plan",
        "operation_status",
        "tail_logs",
        "cancel_operation",
        "list_backups",
    }
    schema = next(tool for tool in tools if tool.name == "plan_operation").inputSchema
    assert "restore" in schema["properties"]["action"]["enum"]


def test_build_tool_is_only_registered_with_explicit_project_allowlist(tmp_path):
    targets = tmp_path / "targets.json"
    targets.write_text('{"targets":{}}')
    server = create_server(targets, tmp_path / "store", [tmp_path / "authorized"])
    names = {tool.name for tool in asyncio.run(server.list_tools())}
    assert "prepare_release" in names


def test_mcp_error_does_not_turn_unreachable_into_success(tmp_path, monkeypatch):
    from aidevops.errors import OpsError
    import aidevops.mcp_server as module

    def unreachable(*_):
        raise OpsError("unreachable", "No current observation")

    monkeypatch.setattr(module, "target_client", unreachable)
    targets = tmp_path / "targets.json"
    targets.write_text('{"targets":{}}')
    server = create_server(targets, tmp_path / "store")
    output = asyncio.run(
        server.call_tool("inspect_stack", {"target": "production", "stack": "demo"})
    )
    assert "unreachable" in str(output)
    assert "false" in str(output).lower()


def test_fresh_verification_uses_read_authority_and_refuses_human_credential(
    tmp_path, monkeypatch
):
    import aidevops.mcp_server as module

    calls = []

    class ReadClient:
        capabilities = ["read"]

        @property
        def host_info(self):
            return {"capabilities": self.capabilities}

        def call(self, method, params, **_):
            calls.append((method, params))
            return {"success": False, "status": "unknown", "observed_at": "fixture"}

    remote = ReadClient()
    monkeypatch.setattr(module, "target_client", lambda *_: remote)
    targets = tmp_path / "targets.json"
    targets.write_text('{"targets":{}}')
    server = create_server(targets, tmp_path / "store")
    output = asyncio.run(
        server.call_tool("verify_stack", {"target": "production", "stack": "demo"})
    )
    assert calls == [("verify", {"stack": "demo"})]
    assert "unknown" in str(output)
    remote.capabilities = ["read", "admin"]
    output = asyncio.run(
        server.call_tool("verify_stack", {"target": "production", "stack": "demo"})
    )
    assert "mcp_credential" in str(output)
    assert len(calls) == 1


def test_each_mcp_request_checks_host_identity_once(tmp_path, monkeypatch):
    from aidevops.client import SSHClient

    calls = []

    def observe(self, method, params=None, request_id=None):
        calls.append(method)
        return {"capabilities": ["read"]} if method == "doctor" else {"stack": None}

    targets = tmp_path / "targets.json"
    targets.write_text(
        json.dumps(
            {
                "targets": {
                    "demo": {
                        "host": "example.test",
                        "host_id": "test",
                        "user": "ado-agent",
                    }
                }
            }
        )
    )
    monkeypatch.setattr(SSHClient, "call", observe)
    server = create_server(targets, tmp_path / "store")
    for _ in range(2):
        asyncio.run(
            server.call_tool("inspect_stack", {"target": "demo", "stack": "demo"})
        )
    assert calls == ["doctor", "inspect", "doctor", "inspect"]
