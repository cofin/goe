# SPDX-FileCopyrightText: 2026 The GOE Authors
# SPDX-License-Identifier: Apache-2.0

"""Native Vertebra exception classes and global error handlers for GOE Listener."""

from __future__ import annotations

from typing import Any

from vertebra import HTTPException, NotAuthorizedException, NotFoundException, ProblemDetailsException
from vertebra._vertebra import Response
from vertebra.framework.problem_details import create_problem_details_response

from goe.listener.schemas import ErrorMessage
from goe.serializers import encode_json_bytes

__all__ = (
    "ApplicationError",
    "CommandExecutionNotFound",
    "CredentialValidationError",
    "DatabaseConnectivityError",
    "HybridViewMetadataNotFoundError",
    "LogFileNotFoundError",
    "TableMetadataNotFound",
    "generic_exception_handler",
    "http_exception_handler",
)


class ApplicationError(HTTPException):
    """General listener application error."""

    status_code = 500
    detail = "An unexpected application error occurred."

    def __init__(
        self,
        status_code: int = 500,
        message: str = "",
        detail: str | None = None,
        *,
        headers: dict[str, str] | None = None,
        extra: dict[str, Any] | list[Any] | None = None,
    ) -> None:
        """Initialize an application HTTP error with explicit status code and detail message."""
        super().__init__(
            detail=detail or message or self.detail,
            status_code=status_code,
            headers=headers,
            extra=extra,
        )


class DatabaseConnectivityError(HTTPException):
    """Database connectivity error."""

    status_code = 500
    detail = "Could not connect to the backend database."

    def __init__(
        self,
        detail: str | None = None,
        *,
        headers: dict[str, str] | None = None,
        extra: dict[str, Any] | list[Any] | None = None,
    ) -> None:
        """Initialize a 500 database connectivity error preserving the default detail message."""
        super().__init__(
            detail=detail or self.detail,
            status_code=self.status_code,
            headers=headers,
            extra=extra,
        )


class HybridViewMetadataNotFoundError(NotFoundException):
    """Hybrid view metadata not found."""

    def __init__(self, hybrid_view: str) -> None:
        """Initialize a 404 error naming the missing hybrid view."""
        super().__init__(detail=f"No metadata found for {hybrid_view}")


class CredentialValidationError(NotAuthorizedException):
    """Authentication validation failure."""

    detail = "Could not validate credentials"

    def __init__(
        self,
        detail: str | None = None,
        *,
        headers: dict[str, str] | None = None,
        extra: dict[str, Any] | list[Any] | None = None,
    ) -> None:
        """Initialize a 401 credential validation error preserving the default detail message."""
        super().__init__(
            detail=detail or self.detail,
            status_code=self.status_code,
            headers=headers,
            extra=extra,
        )


class LogFileNotFoundError(NotFoundException):
    """Log file not found error."""

    def __init__(self, file_name: str) -> None:
        """Initialize a 404 error naming the missing execution log file."""
        super().__init__(detail=f"Log File {file_name} not found")


class CommandExecutionNotFound(NotFoundException):
    """Command execution not found."""

    def __init__(self, execution_id: str) -> None:
        """Initialize a 404 error naming the missing command execution identifier."""
        super().__init__(detail=f"Command Execution {execution_id} was not found")


class TableMetadataNotFound(ApplicationError):
    """Offload metadata not found for table."""

    def __init__(self, owner: str, table_name: str) -> None:
        """Initialize a 404 error naming the upper-cased owner and table."""
        super().__init__(
            status_code=404,
            message=f"Offload metadata not found for {owner.upper()}.{table_name.upper()}.",
        )


def generic_exception_handler(request: Any, exc: Exception) -> Response:
    """Handle generic unhandled exceptions and return a Vertebra JSON ErrorMessage response."""
    if isinstance(exc, HTTPException):
        return http_exception_handler(request, exc)
    detail = str(exc) or type(exc).__name__
    status_code = int(getattr(exc, "status_code", 500) or 500)
    return _build_error_response(request, detail=detail, status_code=status_code)


def http_exception_handler(request: Any, exc: HTTPException) -> Response:
    """Handle HTTPException and ProblemDetailsException instances with ErrorMessage compatibility."""
    if isinstance(exc, ProblemDetailsException):
        extra: dict[str, Any] = dict(exc.extra) if isinstance(exc.extra, dict) else {}
        extra.setdefault("status_code", exc.status_code)
        problem = ProblemDetailsException(
            detail=exc.detail,
            status_code=exc.status_code,
            type_=exc.type_,
            title=exc.title,
            instance=exc.instance,
            headers=exc.headers,
            extra=extra,
        )
        response: Response = create_problem_details_response(request, problem)
        return response
    return _build_error_response(
        request,
        detail=exc.detail,
        status_code=exc.status_code,
        headers=exc.headers,
    )


def _build_error_response(
    request: Any,
    *,
    detail: str,
    status_code: int,
    headers: dict[str, str] | None = None,
) -> Response:
    """Encode an ErrorMessage payload into a native Vertebra Response preserving headers and request_id."""
    body = encode_json_bytes(ErrorMessage(detail=detail, status_code=status_code))
    response_headers: list[tuple[str, str]] = list(headers.items()) if headers else []
    if not any(name.lower() == "content-type" for name, _ in response_headers):
        response_headers.append(("content-type", "application/json"))
    raw_id = getattr(request, "request_id", 0)
    request_id = int(raw_id) if raw_id is not None else 0
    return Response(
        status=status_code,
        body=body,
        headers=response_headers,
        request_id=request_id,
    )
