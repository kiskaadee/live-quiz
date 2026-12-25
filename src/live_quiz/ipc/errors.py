"""Domain exception types for private UDS IPC communication."""

from __future__ import annotations

from typing import Any

from live_quiz.schemas import CliError, CliErrorCode, exit_code_for_error


class IpcDomainError(Exception):
    """Structured IPC error mapped directly to a CliErrorCode and process exit code."""

    def __init__(
        self,
        code: CliErrorCode,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code: CliErrorCode = code
        self.message: str = message
        self.details: dict[str, Any] | None = details

    @property
    def exit_code(self) -> int:
        """Return the deterministic non-zero exit code for this error code."""
        return exit_code_for_error(self.code)

    def to_cli_error(self) -> CliError:
        """Convert this exception into a serializable CliError contract model."""
        return CliError(code=self.code, message=self.message, details=self.details)
