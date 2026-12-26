"""Errors in the exact shape OpenAI clients expect."""
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from .redis import REDIS_DOWN


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, param: str | None = None,
                 retry_after: int | None = None):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.param, self.retry_after = param, retry_after

    @property
    def body(self) -> dict:
        kind = {400: "invalid_request_error", 401: "authentication_error", 403: "permission_error",
                404: "invalid_request_error", 422: "invalid_request_error", 429: "rate_limit_error"}
        if self.code == "budget_exceeded":
            t = "insufficient_quota"
        else:
            t = kind.get(self.status, "api_error")
        return {"error": {"message": self.message, "type": t, "code": self.code, "param": self.param}}


def render(e: ApiError, headers: dict | None = None) -> JSONResponse:
    h = dict(headers or {})
    if e.retry_after is not None:
        h["Retry-After"] = str(max(1, int(e.retry_after)))
    return JSONResponse(e.body, status_code=e.status, headers=h)


REDIS_ERROR = ApiError(503, "platform_unavailable",
                       "The platform cannot check limits right now, so it is refusing requests. Try again shortly.",
                       retry_after=5)


def internal_error() -> ApiError:
    return ApiError(500, "internal_error", "Something went wrong on our side. Try again.")


def install(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api(_: Request, e: ApiError):
        return render(e)

    for exc in REDIS_DOWN:
        @app.exception_handler(exc)
        async def _redis(_: Request, e: Exception):
            return render(REDIS_ERROR)

    @app.exception_handler(HTTPException)
    async def _http(r: Request, e: HTTPException):
        code = {404: "not_found", 405: "method_not_allowed"}.get(e.status_code, "invalid_request")
        return render(ApiError(e.status_code, code, f"{r.method} {r.url.path} does not exist here." if e.status_code in (404, 405) else str(e.detail)))

    @app.exception_handler(RequestValidationError)
    async def _bad(_: Request, e: RequestValidationError):
        first = e.errors()[0]
        return render(ApiError(400, "invalid_request", str(first["msg"]), param=str(first["loc"][-1])))

    @app.exception_handler(Exception)
    async def _bug(_: Request, e: Exception):
        return render(internal_error())
