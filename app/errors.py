from uuid import UUID, uuid4

from fastapi import Request
from fastapi.responses import JSONResponse


class ApiError(Exception):
    def __init__(
        self, status_code: int, code: str, message: str, *, retryable: bool = False
    ):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retryable = retryable


def request_id(request: Request) -> UUID:
    return request.state.request_id


def error_response(error: ApiError, identifier: UUID, *, details=None) -> JSONResponse:
    headers = {"X-Request-ID": str(identifier)}
    if error.status_code == 401:
        headers["WWW-Authenticate"] = "Bearer"
    return JSONResponse(
        status_code=error.status_code,
        headers=headers,
        content={
            "request_id": str(identifier),
            "code": error.code,
            "retryable": error.retryable,
            "message": error.message,
            "details": details,
        },
    )


class ApiRequestMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        if scope["path"] == "/api/mcp":
            scope = {**scope, "path": "/api/mcp/"}

        identifier = uuid4()
        scope.setdefault("state", {})["request_id"] = identifier
        if scope["path"].startswith("/api/v1/") and scope["method"] in {
            "POST",
            "PUT",
            "PATCH",
        }:
            path = scope["path"]
            is_large_upload = path.endswith("/snapshots") or path.endswith(
                "/candidates"
            )
            max_body_bytes = 16 * 1024 * 1024 if is_large_upload else 256 * 1024
            limit_label = "16 MiB" if is_large_upload else "256 KiB"
            body = bytearray()
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                if len(body) + len(message.get("body", b"")) > max_body_bytes:
                    error = ApiError(
                        413,
                        "PAYLOAD_TOO_LARGE",
                        f"Maximum request body is {limit_label}",
                    )
                    await error_response(error, identifier)(scope, receive, send)
                    return
                body.extend(message.get("body", b""))
                if not message.get("more_body", False):
                    break

            async def receive_body():
                nonlocal body
                if body is None:
                    return await receive()
                message = {
                    "type": "http.request",
                    "body": bytes(body),
                    "more_body": False,
                }
                body = None
                return message
        else:
            receive_body = receive

        async def send_identified(message):
            if message["type"] == "http.response.start":
                headers = message.setdefault("headers", [])
                if not any(name.lower() == b"x-request-id" for name, _ in headers):
                    headers.append((b"x-request-id", str(identifier).encode("ascii")))
                if scope["path"].startswith("/api/v1/") and not any(
                    name.lower() == b"cache-control" for name, _ in headers
                ):
                    headers.append((b"cache-control", b"no-store"))
            await send(message)

        await self.app(scope, receive_body, send_identified)
