from __future__ import annotations

import getpass
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, cast

from asyncssh.config import SSHClientConfig

from .errors import GhosthandError


def _reject_match(*_: object) -> None:
    raise GhosthandError("CONFIG_INVALID", "OpenSSH Match is unsupported")


class _AliasConfig(SSHClientConfig):
    # Match exec runs during parsing, even if its options are never used.
    _handlers: ClassVar[dict[str, tuple[str, Callable[..., None]]]] = {
        name: SSHClientConfig._handlers[name]
        for name in (
            "host",
            "include",
            "hostname",
            "user",
            "port",
            "identityfile",
            "proxyjump",
            "proxycommand",
        )
    }
    _handlers["match"] = ("Match", _reject_match)


@dataclass(frozen=True)
class Endpoint:
    host: str
    user: str
    port: int
    keys: tuple[str, ...] | None = None


def resolve_alias(
    alias: str, user: str, port: int | None
) -> tuple[Endpoint, tuple[Endpoint, ...]]:
    config = Path("~/.ssh/config").expanduser()
    local_user = getpass.getuser()

    def resolve(name: str, login: str, number: int | None) -> tuple[Endpoint, str]:
        options = _AliasConfig.load(
            None,
            config,
            False,
            False,
            False,
            local_user,
            login or (),
            name,
            number if number is not None else (),
        )
        if options.get("ProxyCommand"):
            raise GhosthandError("CONFIG_INVALID", "ProxyCommand is unsupported")
        resolved_port = cast(int, options.get("Port", 22))
        if not 1 <= resolved_port <= 65535:
            raise GhosthandError(
                "CONFIG_INVALID", "OpenSSH port must be between 1 and 65535"
            )
        identities = cast(list[str] | None, options.get("IdentityFile"))
        endpoint = Endpoint(
            cast(str, options.get("Hostname", name)),
            cast(str, options.get("User") or local_user),
            resolved_port,
            tuple(str(Path(key).expanduser()) for key in identities)
            if identities is not None
            else None,
        )
        return endpoint, cast(str, options.get("ProxyJump") or "")

    try:
        target, chain = resolve(alias, user, port)
        hops: list[Endpoint] = []
        for spec in chain.split(",") if chain else ():
            match = re.fullmatch(
                r"(?:(?P<user>[^@,:\s]+)@)?(?P<host>[\w.-]+)(?::(?P<port>[0-9]+))?",
                spec,
            )
            if not match:
                raise GhosthandError(
                    "CONFIG_INVALID", "Expected ProxyJump [user@]alias[:port]"
                )
            hop, nested = resolve(
                match["host"],
                match["user"] or "",
                int(match["port"]) if match["port"] else None,
            )
            if nested:
                raise GhosthandError(
                    "CONFIG_INVALID", "List all ProxyJump hops on the target"
                )
            hops.append(hop)
        return target, tuple(hops)
    except GhosthandError:
        raise
    except (OSError, ValueError, RecursionError) as exc:
        raise GhosthandError(
            "CONFIG_INVALID",
            "Cannot load OpenSSH alias configuration",
        ) from exc
