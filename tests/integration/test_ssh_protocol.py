"""Optional laptop acceptance against an explicitly enrolled disposable host.

Set AIDEVOPS_SSH_TEST_TARGETS to an inventory containing `operator` and `agent`.
This performs an approved rollout of the current release; it never reboots a host.
"""

import os
import asyncio
import base64
import hashlib
import json
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from aidevops.client import target_client, wait
from aidevops.errors import OpsError
from aidevops.util import canonical

pytestmark = pytest.mark.skipif(
    not os.environ.get("AIDEVOPS_SSH_TEST_TARGETS"),
    reason="Requires enrolled operator/agent keys on an explicit disposable host",
)


def test_forced_gateway_cannot_be_used_as_a_shell():
    inventory = Path(os.environ["AIDEVOPS_SSH_TEST_TARGETS"])
    target = target_client(inventory, "agent").target
    args = [
        "ssh",
        "-T",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "BatchMode=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-i",
        target.identity,
        "-o",
        "UserKnownHostsFile=" + target.known_hosts,
        "-p",
        str(target.port),
        target.user + "@" + target.host,
        "printf shell-bypass",
    ]
    request = {
        "version": 1,
        "request_id": uuid.uuid4().hex,
        "method": "doctor",
        "params": {},
    }
    result = subprocess.run(
        args,
        input=canonical(request) + b"\n",
        capture_output=True,
        check=True,
        timeout=30,
    )
    assert b'"docker_engine":true' in result.stdout
    assert b"shell-bypass" not in result.stdout


def test_agent_authority_and_idempotent_submission_over_ssh():
    inventory = Path(os.environ["AIDEVOPS_SSH_TEST_TARGETS"])
    agent, operator = target_client(inventory, "agent"), target_client(
        inventory, "operator"
    )
    current = agent.call("inspect", {"stack": "demo"})["stack"]["release"]
    plan = agent.call("plan", {"release": current})["plan_hash"]
    with pytest.raises(OpsError) as denied:
        agent.call("approve", {"plan_hash": plan})
    assert denied.value.code == "forbidden"
    with pytest.raises(OpsError) as denied:
        agent.call("apply", {"plan_hash": plan}, request_id=plan[:32])
    assert denied.value.code == "authorization"
    operator.call("approve", {"plan_hash": plan})
    first = agent.call("apply", {"plan_hash": plan}, request_id=plan[:32])
    assert (
        agent.call("apply", {"plan_hash": plan}, request_id=plan[:32])["id"]
        == first["id"]
    )
    result = wait(agent, first["id"], timeout=300)
    assert result["status"] == "succeeded", result
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "aidevops.cli",
            "--targets",
            str(inventory),
            "status",
            first["id"],
            "--target",
            "agent",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0 and '"status": "succeeded"' in result.stdout


def test_binary_upload_roundtrip_over_restricted_ssh():
    client = target_client(Path(os.environ["AIDEVOPS_SSH_TEST_TARGETS"]), "agent")
    data = os.urandom(2 * 1024**2)
    checksum = hashlib.sha256(data).hexdigest()
    start = client.call(
        "upload_start", {"stack": "demo", "digest": checksum, "size": len(data)}
    )
    assert not start["present"]
    for offset in range(0, len(data), 1024**2):
        result = client.call(
            "upload_chunk",
            {
                "upload": start["upload"],
                "offset": offset,
                "data": base64.b64encode(data[offset : offset + 1024**2]).decode(),
            },
        )
        assert result["offset"] == offset + 1024**2
    assert (
        client.call("upload_finish", {"upload": start["upload"]})["digest"] == checksum
    )


def test_mcp_stdio_uses_agent_authority_and_refuses_human_keys():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def exercise():
        params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-m",
                "aidevops.mcp_server",
                "--targets",
                os.environ["AIDEVOPS_SSH_TEST_TARGETS"],
            ],
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                names = {tool.name for tool in (await session.list_tools()).tools}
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
                result = await session.call_tool(
                    "inspect_stack", {"target": "agent", "stack": "demo"}
                )
                assert json.loads(result.content[0].text)["stack"]["name"] == "demo"
                result = await session.call_tool(
                    "verify_stack", {"target": "agent", "stack": "demo"}
                )
                verified = json.loads(result.content[0].text)
                assert verified["success"] and verified["http_checks"], verified
                result = await session.call_tool(
                    "inspect_stack", {"target": "operator", "stack": "demo"}
                )
                assert (
                    json.loads(result.content[0].text)["error"]["code"]
                    == "mcp_credential"
                )

    asyncio.run(exercise())
