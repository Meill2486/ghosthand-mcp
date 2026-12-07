from typing import Any

import asyncssh

RECONNECT_ERRORS = (
    asyncssh.ConnectionLost,
    asyncssh.DisconnectError,
    asyncssh.SFTPConnectionLost,
    asyncssh.SFTPNoConnection,
    ConnectionError,
)
MISSING_PATH = (asyncssh.SFTPNoSuchFile, asyncssh.SFTPNoSuchPath)


class GhosthandError(ValueError):
    """Structured machine-readable error preserving ValueError compatibility."""

    def __init__(self, error_code: str, message: str, **details: Any):
        super().__init__(message)
        self.error_code = error_code
        self.details = details

    def payload(self) -> dict[str, Any]:
        return {
            "error_code": self.error_code,
            "message": str(self),
            "details": self.details,
        }
