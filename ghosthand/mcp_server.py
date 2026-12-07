from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.fastmcp.tools import Tool
from mcp.types import CallToolResult, TextContent
from pydantic import ValidationError

from .errors import GhosthandError
from .project import SSHProject

TOOL_DESCRIPTIONS = {
    "ssh_sudo_exec": (
        "Run one remote command as root. Pass argv as an argument array whose first item "
        "is the absolute path to the executable. Only this tool requires the MCP server "
        "process to run on Windows with an interactive desktop. A server process running "
        "on Linux or WSL cannot display the approval window. Each approval covers one "
        "command. Ask the user to review the command in the local Windows approval window "
        "and enter their password only there. Never include the password in chat, tool "
        "arguments, or the command. If the result reports process_state=unknown, run a "
        "read-only check of the remote state before deciding whether to retry. Never "
        "retry automatically."
    ),
}


def _summarize_result(name: str, payload: dict[str, Any]) -> str:
    if name in ("ssh_exec", "ssh_sudo_exec"):
        paging = f" output_id={payload['output_id']}" if "output_id" in payload else ""
        return (
            f"target={payload['target']} cwd={payload['cwd']} "
            f"exit_code={payload['exit_code']} process_state={payload['process_state']} "
            f"timed_out={payload['timed_out']} duration_ms={payload['duration_ms']}{paging}"
        )
    if name.startswith("ssh_job_"):
        return f"job_id={payload['job_id']} state={payload['state']} exit_code={payload['exit_code']}"
    if name == "ssh_output":
        return (
            f"target={payload['target']} output_id={payload['output_id']} "
            f"stream={payload['stream']} offset={payload['offset']} "
            f"next_offset={payload['next_offset']} cached_chars={payload['cached_chars']} "
            f"total_chars={payload['total_chars']}"
        )
    if name == "ssh_ls":
        return (
            f"target={payload['target']} path={payload['path']} "
            f"entries={len(payload['entries'])} truncated={payload['truncated']} "
            f"skipped_entries={payload['skipped_entries']}"
        )
    if name == "ssh_search":
        return (
            f"target={payload['target']} path={payload['path']} "
            f"matches={len(payload['matches'])} truncated={payload['truncated']} "
            f"exit_code={payload['exit_code']}"
        )
    if name == "ssh_read_file":
        return (
            f"target={payload['target']} path={payload['path']} "
            f"total_lines={payload['total_lines']} sha256={payload['sha256']} "
            f"content_truncated={payload['content_truncated']}"
        )
    if name in ("ssh_write_file", "ssh_patch_file"):
        return (
            f"target={payload['target']} path={payload['path']} "
            f"bytes_written={payload['bytes_written']} sha256={payload['sha256']} "
            f"atomic_method={payload['atomic_method']}"
        )
    return json.dumps(payload, ensure_ascii=False)


class GhosthandMCP(FastMCP):
    def __init__(self, project: SSHProject, **kwargs: Any):
        self.project = project
        super().__init__("ghosthand-mcp", **kwargs)

    async def call_tool(self, name: str, arguments: dict[str, Any]):  # pyright: ignore[reportIncompatibleMethodOverride]
        try:
            # FastMCP otherwise parses string arguments as JSON before model validation.
            if name == "ssh_patch_file" and isinstance(arguments.get("edits"), str):
                raise ValidationError.from_exception_data(
                    name, [{"type": "list_type", "loc": ("edits",), "input": None}]
                )
            result = await super().call_tool(name, arguments)
        except (ToolError, ValidationError) as exc:
            cause = exc if isinstance(exc, ValidationError) else exc.__cause__
            if isinstance(cause, GhosthandError):
                payload = cause.payload()
            elif isinstance(cause, ValidationError):
                location, parameter, default = {
                    "ssh_exec": ("cwd", "cwd", "."),
                    "ssh_sudo_exec": ("cwd", "cwd", "."),
                    "ssh_job_start": ("cwd", "cwd", "."),
                    "ssh_job_status": ("job_id", "job_id", None),
                    "ssh_job_kill": ("job_id", "job_id", None),
                    "ssh_output": ("output_id", "output_id", None),
                    "ssh_search": ("path", "sub_path", "."),
                    "ssh_ls": ("path", "rel_path", "."),
                }.get(name, ("path", "rel_path", None))
                value = arguments.get(parameter, default)
                details = self.project._request_details(
                    location, value if isinstance(value, str) else None, load=True
                )
                details["fields"] = [
                    list(error["loc"]) for error in cause.errors(include_input=False)
                ]
                payload = GhosthandError(
                    "INVALID_ARGUMENT", "Invalid tool arguments", **details
                ).payload()
            else:
                raise
            return CallToolResult(
                content=[
                    TextContent(
                        type="text", text=json.dumps(payload, ensure_ascii=False)
                    )
                ],
                structuredContent=payload,
                isError=True,
            )

        if not isinstance(result, tuple) or not isinstance(result[1], dict):
            return result
        payload = result[1]
        cfg = self.project.__dict__.get("settings")
        compat_full = cfg.compat_full_content if cfg is not None else False
        summary = (
            json.dumps(payload, ensure_ascii=False)
            if compat_full
            else _summarize_result(name, payload)
        )
        return CallToolResult(
            content=[TextContent(type="text", text=summary)],
            structuredContent=payload,
            isError=name == "ssh_sudo_exec" and "error_code" in payload,
        )


def create_server(project: SSHProject | None = None) -> FastMCP:
    target = project if project is not None else SSHProject()

    @asynccontextmanager
    async def lifespan(_server: FastMCP):
        try:
            yield
        finally:
            await target._close()

    tools = []
    functions: list[Callable[..., Any]] = [
        target.ssh_exec,
        target.ssh_output,
        target.ssh_job_start,
        target.ssh_job_status,
        target.ssh_job_kill,
        target.ssh_search,
        target.ssh_ls,
        target.ssh_read_file,
        target.ssh_write_file,
        target.ssh_patch_file,
    ]
    if target.sudo_enabled:
        functions.append(target.ssh_sudo_exec)
    for fn in functions:
        tool = Tool.from_function(fn, description=TOOL_DESCRIPTIONS.get(fn.__name__))
        model = tool.fn_metadata.arg_model
        model.model_config["extra"] = "forbid"
        model.model_rebuild(force=True)
        tool.parameters = model.model_json_schema(by_alias=True)
        tools.append(tool)
    return GhosthandMCP(target, tools=tools, lifespan=lifespan)
