"""Consistent, safe API error envelope and exception handlers."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from ..config_validation import ConfigError, RestartRequiredError
from ..logging_setup import redact_data, redact_text
from ..observability import current_run_id
from ..llm import (
    AllFallbacksExhaustedError,
    MissingAPIKeyError,
    ModelUnavailableError,
)
from ..repositories import EntityNotFoundError, VersionConflictError
from ..services import AccessDeniedError, HookValidationError, UploadError


def error_response(
    status_code: int,
    code: str,
    message: str,
    *,
    details: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    payload = {
        "error": {
            "code": code,
            "message": redact_text(message),
            "details": redact_data(details) if details else {},
            "run_id": current_run_id(),
        }
    }
    return JSONResponse(status_code=status_code, content=payload, headers=headers)


class IdempotencyConflictError(RuntimeError):
    """Raised when an Idempotency-Key is reused with a different request payload."""


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(EntityNotFoundError)
    async def _not_found(_request: Request, exc: EntityNotFoundError) -> JSONResponse:
        return error_response(
            404,
            "not_found",
            str(exc),
            details={"entity_type": exc.entity_type, "entity_id": exc.entity_id},
        )

    @app.exception_handler(FileNotFoundError)
    async def _file_not_found(_request: Request, exc: FileNotFoundError) -> JSONResponse:
        return error_response(404, "file_not_found", str(exc))

    @app.exception_handler(VersionConflictError)
    async def _version_conflict(_request: Request, exc: VersionConflictError) -> JSONResponse:
        return error_response(
            409,
            "version_conflict",
            str(exc),
            details={
                "entity_type": exc.entity_type,
                "entity_id": exc.entity_id,
                "expected_version": exc.expected_version,
                "actual_version": exc.actual_version,
                "current": exc.current_snapshot,
            },
        )

    @app.exception_handler(IdempotencyConflictError)
    async def _idem_conflict(_request: Request, exc: IdempotencyConflictError) -> JSONResponse:
        return error_response(409, "idempotency_conflict", str(exc))

    @app.exception_handler(RestartRequiredError)
    async def _restart_required(_request: Request, exc: RestartRequiredError) -> JSONResponse:
        return error_response(
            409,
            "restart_required",
            str(exc),
            details={"fields": exc.fields},
        )

    @app.exception_handler(ConfigError)
    async def _config_error(_request: Request, exc: ConfigError) -> JSONResponse:
        return error_response(
            400,
            "invalid_setting",
            str(exc),
            details={"field": exc.field} if exc.field else {},
        )

    @app.exception_handler(HookValidationError)
    async def _hook_error(_request: Request, exc: HookValidationError) -> JSONResponse:
        return error_response(400, "invalid_hook_target", str(exc))

    @app.exception_handler(UploadError)
    async def _upload_error(_request: Request, exc: UploadError) -> JSONResponse:
        return error_response(400, "upload_error", str(exc))

    @app.exception_handler(MissingAPIKeyError)
    async def _missing_key(_request: Request, exc: MissingAPIKeyError) -> JSONResponse:
        return error_response(503, "missing_api_key", str(exc))

    @app.exception_handler(ModelUnavailableError)
    async def _model_unavail(_request: Request, exc: ModelUnavailableError) -> JSONResponse:
        return error_response(400, "model_unavailable", str(exc))

    @app.exception_handler(AllFallbacksExhaustedError)
    async def _exhausted(_request: Request, exc: AllFallbacksExhaustedError) -> JSONResponse:
        return error_response(
            502,
            "all_fallbacks_exhausted",
            str(exc),
            details={"attempts": exc.attempts},
        )

    @app.exception_handler(AccessDeniedError)
    async def _access_denied(_request: Request, exc: AccessDeniedError) -> JSONResponse:
        return error_response(403, "access_denied", str(exc))

    @app.exception_handler(ValueError)
    async def _value_error(_request: Request, exc: ValueError) -> JSONResponse:
        return error_response(400, "bad_request", str(exc))

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
        safe_errors = [
            {"loc": list(err.get("loc", [])), "msg": err.get("msg", ""), "type": err.get("type", "")}
            for err in exc.errors()
        ]
        return error_response(
            422,
            "validation_error",
            "Request payload failed validation.",
            details={"issues": safe_errors},
        )

    @app.exception_handler(Exception)
    async def _unhandled(_request: Request, _exc: Exception) -> JSONResponse:
        # Never expose internal stack traces, secrets, or host paths to API callers.
        return error_response(
            500,
            "internal_error",
            "An unexpected internal error occurred. Check local logs using the run_id.",
        )
