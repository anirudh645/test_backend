"""Middleware: observability run tracking, local token auth, rate limit, and body size limit."""

from __future__ import annotations

import hmac
import time
from collections import deque
from threading import Lock
from typing import Callable

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware

from ..config import SettingsManager
from ..observability import get_observer
from .errors import error_response

PUBLIC_PATHS = frozenset({"/health", "/docs", "/redoc", "/openapi.json"})


class SlidingWindowRateLimiter:
    """Simple in-memory per-client sliding 60-second request limiter."""

    def __init__(self, window_seconds: float = 60.0) -> None:
        self._window = window_seconds
        self._lock = Lock()
        self._hits: dict[str, deque[float]] = {}

    def check(self, client_key: str, limit: int) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - self._window
        with self._lock:
            bucket = self._hits.setdefault(client_key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                retry_after = max(1, int(self._window - (now - bucket[0])) + 1)
                return False, retry_after
            bucket.append(now)
            return True, 0


class AssistantMiddleware(BaseHTTPMiddleware):
    """Single ordered middleware wrapping every request with observability and guards."""

    def __init__(
        self,
        app,
        *,
        settings_manager: SettingsManager,
        api_version: str = "1",
        rate_limiter: SlidingWindowRateLimiter | None = None,
        serve_spa: bool = False,
    ) -> None:
        super().__init__(app)
        self._settings_manager = settings_manager
        self._api_version = api_version
        self._rate_limiter = rate_limiter or SlidingWindowRateLimiter()
        self._serve_spa = serve_spa

    def _extract_token(self, request: Request) -> str | None:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        header_token = request.headers.get("x-api-token")
        return header_token.strip() if header_token else None

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        observer = get_observer()
        path = request.url.path
        method = request.method
        settings = self._settings_manager.get()

        with observer.run_context(label="http_request", metadata={"method": method, "path": path}) as run_id:
            with observer.span("api", f"{method} {path}") as span:
                # 1. Request body size check (header fast-path + actual body check)
                cl_header = request.headers.get("content-length")
                if cl_header:
                    try:
                        if int(cl_header) > settings.max_request_size_bytes:
                            span.status = "error"
                            resp = error_response(
                                413,
                                "payload_too_large",
                                f"Request body exceeds limit of {settings.max_request_size_bytes} bytes.",
                            )
                            return self._stamp(resp, run_id)
                    except ValueError:
                        pass

                # 2. Local API token auth (protect all /api/* and non-public routes)
                is_spa_get = (
                    self._serve_spa
                    and method == "GET"
                    and path != "/api"
                    and not path.startswith("/api/")
                )
                if not is_spa_get and path not in PUBLIC_PATHS and not path.startswith("/docs/"):
                    expected_token = settings.api_token
                    if not expected_token:
                        span.status = "error"
                        resp = error_response(
                            503,
                            "auth_not_configured",
                            "ASSISTANT_API_TOKEN is not configured. Set it in .env and restart.",
                        )
                        return self._stamp(resp, run_id)

                    provided = self._extract_token(request)
                    if not provided or not hmac.compare_digest(provided, expected_token):
                        span.status = "error"
                        resp = error_response(
                            401,
                            "unauthorized",
                            "Missing or invalid local API token.",
                        )
                        return self._stamp(resp, run_id)

                    # 3. Rate limit check (skip public /health)
                    client_host = request.client.host if request.client else "local"
                    allowed, retry_after = self._rate_limiter.check(
                        client_host, settings.rate_limit_per_minute
                    )
                    if not allowed:
                        span.status = "error"
                        resp = error_response(
                            429,
                            "rate_limit_exceeded",
                            f"Rate limit of {settings.rate_limit_per_minute} requests/minute exceeded.",
                            details={"retry_after_seconds": retry_after},
                            headers={"Retry-After": str(retry_after)},
                        )
                        return self._stamp(resp, run_id)

                # Enforce actual byte length for chunked/missing Content-Length requests
                if method in {"POST", "PUT", "PATCH"}:
                    body = await request.body()
                    if len(body) > settings.max_request_size_bytes:
                        span.status = "error"
                        resp = error_response(
                            413,
                            "payload_too_large",
                            f"Request body exceeds limit of {settings.max_request_size_bytes} bytes.",
                        )
                        return self._stamp(resp, run_id)

                response = await call_next(request)
                span.annotate(status_code=response.status_code)
                if response.status_code >= 400:
                    span.status = "error"
                return self._stamp(response, run_id)

    def _stamp(self, response: Response, run_id: str) -> Response:
        response.headers["X-Run-ID"] = run_id
        response.headers["X-API-Version"] = self._api_version
        return response
