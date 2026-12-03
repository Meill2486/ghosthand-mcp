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
