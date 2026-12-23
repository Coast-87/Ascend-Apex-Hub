#!/usr/bin/env python3
"""Local loopback-only receiver for the CANNJudge Cookie browser extension.

SECURITY INVARIANTS:
- Binds strictly to 127.0.0.1 (never sends CANNJudge cookies to Ascend Apex Hub).
- Requires a random Bearer token stored with mode 0600.
- Rejects cross-origin requests from regular http(s) web pages.
- Refuses writing the same CANNJudge account into both main and probe slots by default.
- Never logs raw cookie values or full user_id strings.
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import secrets
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

BASE_URL = "https://cannjudge.cn"
DEFAULT_PORT = 18765
DEFAULT_MAIN_PATH = Path.home() / ".cannjudge" / "session.json"
DEFAULT_PROBE_PATH = Path.home() / ".cannjudge" / "probe_session.json"
DEFAULT_TOKEN_FILE = Path.home() / ".cannjudge" / ".ext-receiver.token"
MAX_BODY_BYTES = 256 * 1024
ALLOWED_ORIGIN_PREFIXES = ("chrome-extension://", "moz-extension://", "extension://")
_SAFE_EXTENSION_ORIGIN_RE = re.compile(
    r"^(?:chrome-extension|moz-extension|extension)://[A-Za-z0-9._-]{1,128}$"
)


def sanitize_allowed_origin(origin: str | None) -> str | None:
    """Validate and sanitize a browser-extension Origin header value."""
    if not origin or "\r" in origin or "\n" in origin:
        return None
    match = _SAFE_EXTENSION_ORIGIN_RE.fullmatch(origin)
    if not match:
        return None
    return match.group(0).replace("\r", "").replace("\n", "")


def mask_user_id(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return "****"
    if len(text) <= 4:
        return "****"
    return f"****{text[-4:]}"


def format_expiry_iso(cookies: list[dict[str, Any]]) -> str | None:
    auth = next(
        (
            c
            for c in cookies
            if isinstance(c, dict) and c.get("name") == "cannjudge_auth"
        ),
        None,
    )
    if not auth:
        return None
    exp = auth.get("expires")
    if isinstance(exp, (int, float)) and exp > 0:
        return datetime.fromtimestamp(exp, tz=timezone.utc).isoformat()
    return None


def normalize_cookie(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or "").strip()
    value = raw.get("value")
    domain = str(raw.get("domain") or "").strip().lower()
    if not name or value is None or not str(value):
        return None
    if domain != "cannjudge.cn" and not domain.endswith(".cannjudge.cn"):
        return None
    raw_exp = raw.get("expires")
    if raw_exp is None:
        raw_exp = raw.get("expirationDate")
    expires = (
        int(raw_exp) if isinstance(raw_exp, (int, float)) and raw_exp > 0 else None
    )
    return {
        "version": 0,
        "name": name,
        "value": str(value),
        "port": None,
        "port_specified": False,
        "domain": domain,
        "domain_specified": True,
        "domain_initial_dot": domain.startswith("."),
        "path": str(raw.get("path") or "/"),
        "path_specified": True,
        "secure": bool(raw.get("secure")),
        "expires": expires,
        "discard": expires is None,
        "comment": None,
        "comment_url": None,
        "rest": {},
        "rfc2109": False,
    }


def read_slot_summary(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"exists": False, "user_id_masked": None, "expires_at": None}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {"exists": True, "user_id_masked": None, "expires_at": None}
    if not isinstance(raw, dict):
        return {"exists": True, "user_id_masked": None, "expires_at": None}
    cookies = raw.get("cookies") if isinstance(raw.get("cookies"), list) else []
    return {
        "exists": True,
        "user_id_masked": mask_user_id(str(raw.get("user_id") or "")),
        "expires_at": format_expiry_iso(cookies),
    }


def read_slot_user_id(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return ""
    if not isinstance(raw, dict):
        return ""
    return str(raw.get("user_id") or "").strip()


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.stat().st_mode & 0o077:
        try:
            path.parent.chmod(0o700)
        except OSError:
            pass
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_or_create_token(token_file: Path) -> str:
    if token_file.is_file():
        existing = token_file.read_text(encoding="utf-8").strip()
        if len(existing) >= 32:
            return existing
    token = secrets.token_hex(24)
    token_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        token_file.parent.chmod(0o700)
    except OSError:
        pass
    token_file.write_text(token + "\n", encoding="utf-8")
    token_file.chmod(0o600)
    return token


def format_bjt(iso_str: str | None) -> str:
    if not iso_str:
        return "未知"
    dt = datetime.fromisoformat(iso_str).astimezone(timezone(timedelta(hours=8)))
    return dt.strftime("%Y-%m-%d %H:%M 北京时间")


class ReceiverState:
    def __init__(
        self,
        *,
        token: str,
        slots: dict[str, Path],
        allow_same_account: bool = False,
        require_auth_cookie: bool = False,
    ) -> None:
        self.token = token
        self.slots = slots
        self.allow_same_account = allow_same_account
        self.require_auth_cookie = require_auth_cookie


def make_handler(state: ReceiverState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            # Suppress default request logging to avoid leaking metadata unexpectedly.
            return

        def _is_allowed_origin(self, origin: str | None) -> bool:
            if not origin:
                return True
            return sanitize_allowed_origin(origin) is not None

        def _send_json(self, code: int, body: dict[str, Any]) -> None:
            safe_origin = sanitize_allowed_origin(self.headers.get("Origin"))
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            if safe_origin:
                self.send_header(
                    "Access-Control-Allow-Origin",
                    safe_origin.replace("\r", "").replace("\n", ""),
                )
                self.send_header("Vary", "Origin")
                self.send_header(
                    "Access-Control-Allow-Headers", "Authorization, Content-Type"
                )
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.end_headers()
            self.wfile.write(raw)

        def _authorized(self) -> bool:
            auth = (self.headers.get("Authorization") or "").strip()
            if not auth.startswith("Bearer "):
                return False
            provided = auth[len("Bearer ") :].strip()
            return bool(provided) and hmac.compare_digest(provided, state.token)

        def do_OPTIONS(self) -> None:
            origin = self.headers.get("Origin")
            if not self._is_allowed_origin(origin):
                self._send_json(403, {"error": "拒绝来自普通网页的跨站请求"})
                return
            self._send_json(200, {"ok": True})

        def do_GET(self) -> None:
            origin = self.headers.get("Origin")
            if not self._is_allowed_origin(origin):
                self._send_json(403, {"error": "拒绝来自普通网页的跨站请求"})
                return
            if self.path != "/health":
                self._send_json(404, {"error": "接口不存在"})
                return
            resp: dict[str, Any] = {"ok": True}
            if self._authorized():
                resp["slots"] = {
                    name: read_slot_summary(path) for name, path in state.slots.items()
                }
            self._send_json(200, resp)

        def do_POST(self) -> None:
            origin = self.headers.get("Origin")
            if not self._is_allowed_origin(origin):
                self._send_json(403, {"error": "拒绝来自普通网页的跨站请求"})
                return
            if self.path != "/v1/session":
                self._send_json(404, {"error": "接口不存在"})
                return
            if not self._authorized():
                self._send_json(401, {"error": "配对口令无效，请核对 Bearer Token"})
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(400, {"error": "Content-Length 无效"})
                return
            if length <= 0 or length > MAX_BODY_BYTES:
                self._send_json(400, {"error": "请求体大小无效"})
                return
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._send_json(400, {"error": "JSON 解析失败"})
                return
            if not isinstance(payload, dict):
                self._send_json(400, {"error": "请求体必须是 JSON 对象"})
                return

            slot = str(payload.get("slot") or "").strip()
            if slot not in state.slots:
                self._send_json(400, {"error": "slot 必须是 main 或 probe"})
                return

            user_id = str(payload.get("user_id") or "").strip()
            if not user_id:
                self._send_json(400, {"error": "缺少 user_id"})
                return

            raw_cookies = payload.get("cookies")
            if not isinstance(raw_cookies, list):
                self._send_json(400, {"error": "cookies 必须是数组"})
                return

            cookies = [
                item for item in (normalize_cookie(c) for c in raw_cookies) if item
            ]
            auth_storage: dict[str, str] = {}
            raw_storage = payload.get("auth_storage")
            if isinstance(raw_storage, dict):
                for k, v in list(raw_storage.items())[:32]:
                    key = str(k or "").strip()
                    if key and isinstance(v, str) and 0 < len(v) <= 16384:
                        auth_storage[key] = v

            has_auth_cookie = any(c["name"] == "cannjudge_auth" for c in cookies)
            if state.require_auth_cookie and not has_auth_cookie:
                self._send_json(
                    400, {"error": "缺少 cannjudge.cn 的 cannjudge_auth Cookie"}
                )
                return
            if not cookies and not auth_storage:
                self._send_json(
                    400, {"error": "未收到有效的 cannjudge.cn Cookie 或认证 Token"}
                )
                return

            if not state.allow_same_account:
                other_slot = "probe" if slot == "main" else "main"
                other_uid = read_slot_user_id(state.slots[other_slot])
                if other_uid and hmac.compare_digest(other_uid, user_id):
                    self._send_json(
                        409,
                        {
                            "error": (
                                f"账号隔离拦截：{slot} 与 {other_slot} 不能使用同一个 "
                                f"CANNJudge 账号（{mask_user_id(user_id)}）"
                            )
                        },
                    )
                    return

            session_doc: dict[str, Any] = {
                "version": 1,
                "base_url": BASE_URL,
                "user_id": user_id,
                "logged_in_at": time.time(),
                "cookies": cookies,
            }
            if auth_storage:
                session_doc["auth_storage"] = auth_storage
            target_path = state.slots[slot]
            atomic_write_json(target_path, session_doc)
            expires_at = format_expiry_iso(cookies)
            masked = mask_user_id(user_id)
            warning = (
                None
                if has_auth_cookie
                else "未包含 cannjudge_auth Cookie，当前 apex_edge.py 仅使用 Cookie 头请求，请确认是否能正常提测"
            )
            warn_suffix = f" [WARN: {warning}]" if warning else ""
            print(
                f"[OK] 已更新槽位 {slot} -> {target_path} "
                f"(user_id={masked}, cookies={len(cookies)}, storage_keys={len(auth_storage)}, "
                f"到期={format_bjt(expires_at)}){warn_suffix}",
                flush=True,
            )
            resp_body: dict[str, Any] = {
                "ok": True,
                "slot": slot,
                "user_id_masked": masked,
                "cookie_count": len(cookies),
                "storage_key_count": len(auth_storage),
                "expires_at": expires_at,
            }
            if warning:
                resp_body["warning"] = warning
            self._send_json(200, resp_body)

    return Handler


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Local loopback-only receiver for CANNJudge Cookie extension."
    )
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--main-path", type=Path, default=DEFAULT_MAIN_PATH)
    ap.add_argument("--probe-path", type=Path, default=DEFAULT_PROBE_PATH)
    ap.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE)
    ap.add_argument(
        "--allow-same-account",
        action="store_true",
        help="Allow writing the same CANNJudge account into both main and probe.",
    )
    ap.add_argument(
        "--require-auth-cookie",
        action="store_true",
        help="Reject payloads that do not include the cannjudge_auth cookie.",
    )
    args = ap.parse_args()

    if not (1 <= args.port <= 65535):
        raise SystemExit("端口必须在 1..65535 之间")

    token = load_or_create_token(args.token_file.expanduser())
    slots = {
        "main": args.main_path.expanduser().resolve(),
        "probe": args.probe_path.expanduser().resolve(),
    }
    state = ReceiverState(
        token=token,
        slots=slots,
        allow_same_account=bool(args.allow_same_account),
        require_auth_cookie=bool(args.require_auth_cookie),
    )

    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(state))
    print(
        f"CANNJudge Cookie 本地接收器已启动：http://127.0.0.1:{args.port}", flush=True
    )
    print(f"  main  -> {slots['main']}", flush=True)
    print(f"  probe -> {slots['probe']}", flush=True)
    print(f"  token file -> {args.token_file.expanduser()}", flush=True)
    print(f"  Bearer Token: {token}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
