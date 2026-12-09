import http.client
import ipaddress
import json
import re
import time
from datetime import UTC
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID

from .protocol import release_file_path

MAX_RESPONSE_BYTES = 1024 * 1024
ERROR_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")


class HubError(Exception):
    def __init__(self, code: str, *, retryable: bool, retry_after: float = 0):
        super().__init__(code)
        self.code = code
        self.retryable = retryable
        self.retry_after = retry_after


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def normalize_origin(value: str) -> str:
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except ValueError as exc:
        raise ValueError("Hub URL must be an HTTPS or loopback HTTP origin") from exc
    if (
        not host
        or parts.scheme not in {"http", "https"}
        or parts.username is not None
        or parts.password is not None
        or parts.path not in {"", "/"}
        or parts.query
        or parts.fragment
    ):
        raise ValueError("Hub URL must be an HTTPS or loopback HTTP origin")
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if parts.scheme == "http" and not loopback:
        raise ValueError("HTTP is permitted only for a loopback Hub")
    netloc = f"[{host}]" if ":" in host else host
    default_port = 443 if parts.scheme == "https" else 80
    if port is not None and port != default_port:
        netloc += f":{port}"
    return urlunsplit((parts.scheme, netloc, "", "", ""))


def retry_after_seconds(value: str | None) -> float:
    if not value:
        return 0
    try:
        if value.isascii() and value.isdecimal():
            return min(int(value), 86400)
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=UTC)
        return max(0, min(retry_at.timestamp() - time.time(), 86400))
    except (TypeError, ValueError, OverflowError):
        return 0


def _error_from_response(response: HTTPError) -> HubError:
    code = f"HTTP_{response.code}"
    with response:
        try:
            payload = json.loads(response.read(8192))
            reported = payload.get("code") if isinstance(payload, dict) else None
            if isinstance(reported, str) and ERROR_CODE.fullmatch(reported):
                code = reported
        except (
            ValueError,
            UnicodeError,
            OSError,
            http.client.HTTPException,
            RecursionError,
        ):
            pass
    return HubError(
        code,
        retryable=response.code in {408, 425, 429} or 500 <= response.code <= 599,
        retry_after=retry_after_seconds(response.headers.get("Retry-After")),
    )


class HubClient:
    def __init__(self, origin: str, token: str, *, timeout: float = 10):
        self.origin = normalize_origin(origin)
        if (
            not token
            or len(token) > 4096
            or not all(33 <= ord(char) <= 126 for char in token)
        ):
            raise ValueError("Set a valid APEX_HUB_TOKEN in the environment")
        self._token = token
        self._timeout = timeout
        self._opener = build_opener(ProxyHandler({}), NoRedirect())

    def _request(self, path: str, body: bytes | None = None, *, accept: str) -> bytes:
        headers = {"Authorization": f"Bearer {self._token}", "Accept": accept}
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = Request(f"{self.origin}{path}", data=body, headers=headers)
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                payload = response.read(MAX_RESPONSE_BYTES + 1)
        except HTTPError as exc:
            raise _error_from_response(exc) from None
        except (URLError, OSError, http.client.HTTPException):
            raise HubError("HUB_UNREACHABLE", retryable=True) from None
        if len(payload) > MAX_RESPONSE_BYTES:
            raise HubError("RESPONSE_TOO_LARGE", retryable=True)
        return payload

    def _json(self, path: str, body: bytes | None = None) -> dict:
        payload = self._request(path, body, accept="application/json")
        try:
            result = json.loads(payload)
        except (ValueError, UnicodeError, RecursionError):
            raise HubError("INVALID_HUB_RESPONSE", retryable=True) from None
        if not isinstance(result, dict):
            raise HubError("INVALID_HUB_RESPONSE", retryable=True)
        return result

    def status(self) -> dict:
        return self._json("/api/v1/status")

    def submit_distillation(self, payload: bytes) -> dict:
        result = self._json("/api/v1/distillation-batches", payload)
        # A malformed success can follow a committed write, so retry with the same key.
        try:
            UUID(result["batch_id"])
            proposal_ids = result["proposal_ids"]
            if not isinstance(proposal_ids, list):
                raise ValueError
            for proposal_id in proposal_ids:
                UUID(proposal_id)
        except (AttributeError, KeyError, TypeError, ValueError):
            raise HubError("INVALID_RECEIPT", retryable=True) from None
        if result.get("status") != "server_received" or not isinstance(
            result.get("replayed"), bool
        ):
            raise HubError("INVALID_RECEIPT", retryable=True)
        return {
            "batch_id": result["batch_id"],
            "status": "server_received",
            "proposal_ids": proposal_ids,
            "replayed": result["replayed"],
        }

    def proposal_status(self, proposal_id: UUID) -> dict:
        return self._json(f"/api/v1/proposals/{proposal_id}")

    def latest_release(self) -> dict:
        return self._json("/api/v1/releases/latest")

    def release_file(self, seq: int, file_id: str) -> bytes:
        if not isinstance(seq, int) or seq < 1:
            raise ValueError("Invalid release sequence")
        release_file_path(file_id)
        return self._request(f"/api/v1/releases/{seq}/files/{file_id}", accept="*/*")


def profile_identity(status: dict) -> tuple[str, str]:
    try:
        return str(UUID(status["space_id"])), str(UUID(status["team_id"]))
    except (AttributeError, KeyError, TypeError, ValueError):
        raise HubError("INVALID_HUB_IDENTITY", retryable=True) from None
