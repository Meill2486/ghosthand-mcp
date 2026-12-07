from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from dotenv import dotenv_values

from .errors import GhosthandError
from .ssh_config import Endpoint, resolve_alias

OUTPUT_LIMIT = 20_000


@dataclass(frozen=True)
class Settings:
    """Configuration loaded from process environment and project dotenv files."""

    host: str
    user: str
    root: PurePosixPath
    known_hosts: str
    port: int = 22
    key: str | None = None
    key_passphrase: str | None = None
    password: str | None = None
    keepalive_interval: int = 30
    max_concurrent_exec: int = 4
    output_limit: int = OUTPUT_LIMIT
    target_name: str | None = None
    compat_full_content: bool = False
    jumps: tuple[Endpoint, ...] = ()
    identity_files: tuple[str, ...] | None = None
    command_blacklist: tuple[re.Pattern[str], ...] = ()

    def check_command(self, command: str) -> None:
        if any(rule.search(command) for rule in self.command_blacklist):
            raise GhosthandError("COMMAND_BLOCKED", "Command blocked by local policy")

    @property
    def target(self) -> str:
        return self.target_name or f"{self.user}@{self.host}:{self.port}"

    @classmethod
    def from_env(cls, cwd: Path | None = None) -> Settings:
        base_dir = cwd or Path.cwd()
        project_values: dict[str, str] = {}
        for filename in (".ghosthand.env", ".env"):
            env_path = base_dir / filename
            if env_path.is_file():
                try:
                    values = dotenv_values(
                        env_path, encoding="utf-8", interpolate=False
                    )
                except (OSError, UnicodeError) as exc:
                    raise GhosthandError(
                        "CONFIG_INVALID", f"Cannot read {filename} as UTF-8"
                    ) from exc
                for name, value in values.items():
                    if value is not None:
                        project_values.setdefault(name, value)

        def get(name: str, default: str = "") -> str:
            return os.environ.get(name) or project_values.get(name, default)

        host, user, root = (
            get(name).strip()
            for name in ("SSH_HOST", "SSH_USER", "REMOTE_PROJECT_ROOT")
        )
        alias = get("SSH_HOST_ALIAS").strip()
        if host and alias:
            raise GhosthandError(
                "CONFIG_INVALID", "SSH_HOST and SSH_HOST_ALIAS are mutually exclusive"
            )
        missing = [
            name
            for name, value in (
                ("SSH_HOST or SSH_HOST_ALIAS", host or alias),
                ("SSH_USER", user or alias),
                ("REMOTE_PROJECT_ROOT", root),
            )
            if not value
        ]
        if missing:
            raise GhosthandError(
                "CONFIG_MISSING",
                f"Missing required SSH configuration: {', '.join(missing)}. "
                "Set them via environment variables or .ghosthand.env / .env "
                "in the current project directory",
            )
        if not root.startswith("/") or "\0" in root:
            raise GhosthandError(
                "CONFIG_INVALID",
                "REMOTE_PROJECT_ROOT must be an absolute POSIX path (e.g. /srv/project)",
            )

        def get_int(name: str, default: int) -> int:
            try:
                return int(get(name) or default)
            except ValueError:
                raise GhosthandError(
                    "CONFIG_INVALID", f"{name} must be an integer"
                ) from None

        port = get_int("SSH_PORT", 22)
        if not 1 <= port <= 65535:
            raise GhosthandError(
                "CONFIG_INVALID", "SSH_PORT must be between 1 and 65535"
            )

        keepalive_interval = get_int("SSH_KEEPALIVE_INTERVAL", 30)
        if keepalive_interval < 0:
            raise GhosthandError(
                "CONFIG_INVALID", "SSH_KEEPALIVE_INTERVAL must be >= 0"
            )

        max_concurrent_exec = get_int("SSH_MAX_CONCURRENT_EXEC", 4)
        if max_concurrent_exec < 1:
            raise GhosthandError(
                "CONFIG_INVALID", "SSH_MAX_CONCURRENT_EXEC must be >= 1"
            )

        output_limit = get_int("SSH_MAX_OUTPUT_CHARS", OUTPUT_LIMIT)
        if output_limit < 100:
            raise GhosthandError(
                "CONFIG_INVALID", "SSH_MAX_OUTPUT_CHARS must be >= 100"
            )

        known_hosts = get("SSH_KNOWN_HOSTS").strip() or "~/.ssh/known_hosts"
        key = get("SSH_KEY_PATH").strip()
        compat_raw = get("SSH_MCP_COMPAT_FULL_CONTENT").strip().lower()
        command_blacklist: list[re.Pattern[str]] = []
        try:
            rules: object = json.loads(get("SSH_COMMAND_BLACKLIST").strip() or "[]")
            if not isinstance(rules, list):
                raise TypeError
            for rule in rules:
                if not isinstance(rule, str) or not rule.strip():
                    raise ValueError
                command_blacklist.append(re.compile(rule))
        except (TypeError, ValueError, re.error, OverflowError, RecursionError):
            raise GhosthandError(
                "CONFIG_INVALID",
                "SSH_COMMAND_BLACKLIST must be a JSON array of nonempty valid regex strings",
            ) from None

        jumps = ()
        identity_files = None
        if alias:
            endpoint, jumps = resolve_alias(
                alias, user, port if get("SSH_PORT") else None
            )
            host, user, port = endpoint.host, endpoint.user, endpoint.port
            identity_files = endpoint.keys

        return cls(
            command_blacklist=tuple(command_blacklist),
            jumps=jumps,
            identity_files=identity_files,
            host=host,
            user=user,
            root=PurePosixPath(root),
            known_hosts=str(Path(known_hosts).expanduser()),
            port=port,
            key=str(Path(key).expanduser()) if key else None,
            key_passphrase=get("SSH_KEY_PASSPHRASE") or None,
            password=get("SSH_PASSWORD") or None,
            keepalive_interval=keepalive_interval,
            max_concurrent_exec=max_concurrent_exec,
            output_limit=output_limit,
            target_name=get("SSH_TARGET_NAME").strip() or None,
            compat_full_content=compat_raw in ("1", "true", "yes", "on"),
        )
