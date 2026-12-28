"""RFC 9457 error responses."""

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from nuruiq_engine.logs import correlation_id


class Problem(Exception):
    """An error that is safe to describe to the caller."""

    def __init__(self, status: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status, self.code, self.detail = status, code, detail


def problem_response(status: int, code: str, detail: str) -> JSONResponse:
    return JSONResponse(
        {
            "type": f"urn:nuruiq:problem:{code}",
            "title": code.replace("_", " ").capitalize(),
            "status": status,
            "detail": detail,
            "correlation_id": correlation_id.get(),
        },
        status_code=status,
        media_type="application/problem+json",
    )


async def handle_problem(request: Request, error: Exception) -> JSONResponse:
    assert isinstance(error, Problem)  # noqa: S101
    return problem_response(error.status, error.code, error.detail)


async def handle_validation(request: Request, error: Exception) -> JSONResponse:
    assert isinstance(error, RequestValidationError)  # noqa: S101
    # Names of fields only: never echo what was sent.
    fields = sorted({".".join(map(str, e["loc"])) for e in error.errors()})
    return problem_response(422, "invalid_request", "Invalid: " + ", ".join(fields))
