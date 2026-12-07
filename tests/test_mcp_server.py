# pyright: standard
import json
import sys
from hashlib import sha256

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult, TextContent

from ghosthand.mcp_server import create_server
from ghosthand.project import SSHProject
from ghosthand.settings import OUTPUT_LIMIT


@pytest.mark.parametrize("tool", ["ssh_exec", "ssh_job_start"])
async def test_blocked_command_before_ssh(tool, project_env, monkeypatch, remote):
    _, connect, connection, _ = remote
    monkeypatch.setenv("SSH_HOST", "example.invalid")
    monkeypatch.setenv("SSH_USER", "tester")
    monkeypatch.setenv("REMOTE_PROJECT_ROOT", "/srv/project")
    monkeypatch.setenv("SSH_PASSWORD", "private-password")
    monkeypatch.setenv("SSH_COMMAND_BLACKLIST", '["private-[0-9]{2,4}"]')
    result = await create_server(SSHProject()).call_tool(
        tool, {"command": "echo private-123", "cwd": "src"}
    )
    assert isinstance(result, CallToolResult) and result.isError
    payload = result.structuredContent
    assert payload is not None and payload["error_code"] == "COMMAND_BLOCKED"
    assert payload["details"] == {
        "request_id": payload["details"]["request_id"],
        "target": "tester@example.invalid:22",
        "cwd": "src",
    }
    text = result.content[0]
    assert isinstance(text, TextContent) and json.loads(text.text) == payload
    assert "private" not in text.text
    connect.assert_not_called()
    connection.create_process.assert_not_called()
    connection.start_sftp_client.assert_not_called()


@pytest.mark.parametrize(
    "replacement", ["edited", "文" * OUTPUT_LIMIT], ids=["short", "long"]
)
async def test_patch_result_and_diff(remote, mock_files, replacement):
    project, _, _, sftp = remote
    original = b"\xef\xbb\xbfprivate context\r\nold\r\nend"
    expected = original.replace(b"old", replacement.encode())
    _, writer = mock_files(sftp, original)
    result = await create_server(project).call_tool(
        "ssh_patch_file",
        {
            "rel_path": "file",
            "edits": [
                {"old_text": "old\r\n", "new_text": "first\r\n"},
                {"old_text": "first", "new_text": replacement},
            ],
            "expected_sha256": sha256(original).hexdigest(),
        },
    )
    assert isinstance(result, CallToolResult)
    assert not result.isError
    payload = result.structuredContent
    assert payload is not None
    writer.write.assert_awaited_once_with(expected)
    assert payload["sha256"] == sha256(expected).hexdigest()
    diff = f"--- a/file\n+++ b/file\n@@ -2 +2 @@\n-old\r\n+{replacement}\r\n"
    assert payload["diff"] == diff[:OUTPUT_LIMIT]
    assert payload["diff_truncated"] == (len(diff) > OUTPUT_LIMIT)
    text = result.content[0]
    assert isinstance(text, TextContent) and replacement not in text.text


@pytest.mark.parametrize(
    "args",
    [
        {"edits": []},
        {"edits": '[{"old_text":"x","new_text":"private replacement"}]'},
        {"edits": [{"old_text": "", "new_text": "private replacement"}]},
        {
            "edits": [
                {
                    "old_text": "x",
                    "new_text": "private replacement",
                    "replace_all": True,
                }
            ]
        },
        {"edits": [{"old_text": "x"}]},
        {},
    ],
)
async def test_patch_argument_validation(remote, args):
    project, connect, _, _ = remote
    arguments = {
        "rel_path": "file",
        "edits": [{"old_text": "x", "new_text": "private replacement"}],
    }
    if args:
        arguments.update(expected_sha256="0" * 64, **args)
    result = await create_server(project).call_tool("ssh_patch_file", arguments)
    assert isinstance(result, CallToolResult) and result.isError
    assert result.structuredContent is not None
    assert result.structuredContent["error_code"] == "INVALID_ARGUMENT"
    assert "private replacement" not in str(result)
    connect.assert_not_awaited()


@pytest.mark.parametrize(
    ("name", "arguments", "unknown"),
    [
        ("ssh_exec", {"command": "true"}, "timeOut"),
        ("ssh_search", {"pattern": "text"}, "includeHidden"),
        ("ssh_read_file", {"rel_path": "file.txt"}, "startLine"),
        ("ssh_write_file", {"rel_path": "file.txt", "content": "new"}, "createOnly"),
        (
            "ssh_write_file",
            {"rel_path": "file.txt", "content": "new"},
            "expectedSha256",
        ),
    ],
)
async def test_unknown_tool_argument_rejected_before_ssh(
    remote, name, arguments, unknown
):
    project, connect, _, sftp = remote
    server = create_server(project)
    result = await server.call_tool(name, {**arguments, unknown: True})
    assert isinstance(result, CallToolResult)
    assert result.structuredContent is not None
    assert result.isError
    assert result.structuredContent["error_code"] == "INVALID_ARGUMENT"
    assert result.structuredContent["details"]["fields"] == [[unknown]]
    connect.assert_not_awaited()
    sftp.open.assert_not_called()


async def test_stdio_lists_default_tools(project_env, remote_root, server_script):
    (project_env / ".ghosthand.env").write_text("SSH_MCP_ENABLE_SUDO=1\n")
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(server_script)],
        cwd=project_env,
        env={
            "SSH_HOST": "example.invalid",
            "SSH_USER": "developer",
            "REMOTE_PROJECT_ROOT": remote_root,
        },
    )
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer) as session,
    ):
        await session.initialize()
        tools = await session.list_tools()
        assert all(
            tool.inputSchema["additionalProperties"] is False for tool in tools.tools
        )
        assert {tool.name for tool in tools.tools} == {
            "ssh_exec",
            "ssh_job_start",
            "ssh_job_status",
            "ssh_job_kill",
            "ssh_output",
            "ssh_search",
            "ssh_ls",
            "ssh_read_file",
            "ssh_write_file",
            "ssh_patch_file",
        }
        result = await session.call_tool("ssh_read_file", {"rel_path": "../outside"})
        assert result.isError
        assert result.structuredContent is not None
        assert result.structuredContent["error_code"] == "PATH_OUTSIDE_ROOT"
        text = result.content[0]
        assert isinstance(text, TextContent)
        assert result.structuredContent == json.loads(text.text)
        invalid = await session.call_tool("ssh_exec", {"timeout": [1]})
        assert invalid.isError
        assert invalid.structuredContent is not None
        assert invalid.structuredContent["error_code"] == "INVALID_ARGUMENT"
        assert invalid.structuredContent["details"]["cwd"] == "."
        invalid = await session.call_tool(
            "ssh_output", {"output_id": "id", "stream": "stdin"}
        )
        assert invalid.isError
        assert invalid.structuredContent is not None
        assert invalid.structuredContent["error_code"] == "INVALID_ARGUMENT"
        assert invalid.structuredContent["details"]["output_id"] == "id"


async def test_stdio_lists_sudo_guidance_when_enabled(project_env, server_script):
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(server_script)],
        cwd=project_env,
        env={"SSH_MCP_ENABLE_SUDO": "1"},
    )
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer) as session,
    ):
        await session.initialize()
        tools = await session.list_tools()

    descriptions = {tool.name: tool.description for tool in tools.tools}
    assert set(descriptions) == {
        "ssh_exec",
        "ssh_job_start",
        "ssh_job_status",
        "ssh_job_kill",
        "ssh_output",
        "ssh_search",
        "ssh_ls",
        "ssh_read_file",
        "ssh_write_file",
        "ssh_sudo_exec",
        "ssh_patch_file",
    }
    sudo_description = descriptions["ssh_sudo_exec"]
    assert sudo_description is not None
    for phrase in (
        "argv as an argument array",
        "first item is the absolute path to the executable",
        "Only this tool requires the MCP server process",
        "Windows with an interactive desktop",
        "Linux or WSL cannot display the approval window",
        "Each approval covers one command",
        "review the command in the local Windows approval window",
        "enter their password only there",
        "Never include the password in chat, tool arguments, or the command",
        "process_state=unknown",
        "read-only check of the remote state before deciding whether to retry",
        "Never retry automatically",
    ):
        assert phrase in sudo_description


async def test_stdio_defers_missing_settings_until_tool_call(
    project_env, server_script
):
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(server_script)],
        cwd=project_env,
        env={},
    )
    calls = {
        "ssh_exec": {"command": "true"},
        "ssh_job_start": {"command": "true"},
        "ssh_job_status": {"job_id": "a" * 32},
        "ssh_job_kill": {"job_id": "a" * 32},
        "ssh_output": {"output_id": "id"},
        "ssh_search": {"pattern": "needle"},
        "ssh_ls": {},
        "ssh_read_file": {"rel_path": "file.txt"},
        "ssh_write_file": {"rel_path": "file.txt", "content": "text"},
        "ssh_patch_file": {
            "rel_path": "file.txt",
            "edits": [{"old_text": "a", "new_text": "b"}],
            "expected_sha256": "0" * 64,
        },
    }
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer) as session,
    ):
        await session.initialize()
        tools = await session.list_tools()
        assert {tool.name for tool in tools.tools} == set(calls)

        for name, arguments in calls.items():
            result = await session.call_tool(name, arguments)
            assert result.isError
            payload = result.structuredContent
            assert payload is not None
            assert payload["error_code"] == "CONFIG_MISSING"
            assert "Missing required SSH configuration" in payload["message"]
            assert ".ghosthand.env" in payload["message"]


async def test_stdio_loads_project_dotenv_with_precedence(
    project_env, remote_root, server_script
):
    (project_env / ".env").write_text(
        "SSH_HOST=from-dotenv.invalid\n"
        "SSH_USER=dotenv-user\n"
        f"REMOTE_PROJECT_ROOT={remote_root}\n",
        encoding="utf-8",
    )
    (project_env / ".ghosthand.env").write_text(
        "SSH_HOST=from-ghosthand.invalid\n",
        encoding="utf-8",
    )
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(server_script)],
        cwd=project_env,
        env={"SSH_USER": "from-env"},
    )
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer) as session,
    ):
        await session.initialize()
        tools = await session.list_tools()
        assert len(tools.tools) == 10
        result = await session.call_tool("ssh_read_file", {"rel_path": "../outside"})
        assert result.isError
        assert result.structuredContent is not None
        assert result.structuredContent["error_code"] == "PATH_OUTSIDE_ROOT"
