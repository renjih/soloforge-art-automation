"""Structured domain error types for SoloForge Art Automation."""

from __future__ import annotations

from typing import Any


class SfartError(Exception):
    """Base error with a stable machine-readable code and optional details."""

    def __init__(
        self,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
        exit_code: int = 1,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
        self.exit_code = exit_code

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "error_code": self.code,
            "message": self.message,
        }
        if self.details:
            payload["details"] = self.details
        return payload


class ValidationError(SfartError):
    """Raised when CLI inputs, files, or parameters fail validation."""

    def __init__(
        self,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code=code, message=message, details=details, exit_code=2)


class StateError(SfartError):
    """Raised when a workflow state transition or policy gate is violated."""


class IntegrityError(SfartError):
    """Raised when stored artifact verification, receipt binding, or GLB validation fails."""
