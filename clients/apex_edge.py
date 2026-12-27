#!/usr/bin/env python3
"""Ascend Apex universal single-file edge client (NPU runner, judge submitter, skill sync).

Uses only Python 3.9+ standard library for core operation.
Optional `cryptography` package is imported lazily ONLY when verifying Ed25519
signatures during `sync-skill --pubkey-b64`.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import io
import ipaddress
import json
import math
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID

UTC = timezone.utc  # noqa: UP017 (macOS system Python 3.9 compatibility)

MAX_JSON_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_SNAPSHOT_BYTES = 256 * 1024 * 1024
DEFAULT_SESSION_PATH = "~/.cannjudge/session.json"
DEFAULT_SKILL_TARGET = "~/.gemini/config/skills/ascend-apex-thin/SKILL.md"
DEFAULT_CONTEST_KIT_DIR = "~/.gemini/config/skills/ascendc-op-contest-kit"
PROBE_NAME = "ascend-apex-probe"
DEFAULT_PROBE_DIR = "~/.gemini/config/skills/" + PROBE_NAME
SKILL_META_FILENAME = ".apex_skill_meta.json"
DEFAULT_SKILL_SYNC_INTERVAL_SEC = 300.0
DEFAULT_STATE_DIR = "~/.apex-edge"
EDGE_TMP_PREFIX = "apex_edge_"
CANNJUDGE_BASE_URL = "https://cannjudge.cn"
CANNJUDGE_PROBLEM_OBJECT_IDS: dict[str, str] = {
    "2322": "6ad9857c3ff2fef7e8fd34ab",
    "2323": "6ad9878b3ff2fef7e8fe31c1",
    "2325": "6ad9a6b63ff2fef7e80bf2ab",
    "2326": "6ad9a82a3ff2fef7e80ca549",
    "2327": "6ad9a9933ff2fef7e80d562e",
    "2328": "6ad9ab403ff2fef7e80e2a1d",
    "2329": "6ad9acd63ff2fef7e80ed46e",
    "2330": "6ad9af1f3ff2fef7e80fec69",
    "2331": "6ad9b1783ff2fef7e81136f2",
    "2332": "6ad9b33d3ff2fef7e8129852",
}
CANNJUDGE_TERMINAL_STATUSES = frozenset(
    {
        "Pass",
        "Fail",
        "Accepted",
        "Wrong Answer",
        "Compile Error",
        "Runtime Error",
        "Error",
        "Time Limit Exceeded",
        "Memory Limit Exceeded",
        "System Error",
    }
)

FORBIDDEN_SECRET_KEYS = frozenset(
    {
        "cannjudge_auth",
        "cookie",
        "cookies",
        "raw_cookie",
        "set_cookie",
        "session_cookie",
        "auth_cookie",
        "authorization",
        "password",
        "passwd",
        "secret",
    }
)

SOC_SPECS: dict[str, dict[str, int]] = {
    "910B1": {"aiv_cores": 48, "ub_kb": 192, "l2_mb": 192},
    "910B2": {"aiv_cores": 48, "ub_kb": 192, "l2_mb": 192},
    "910B3": {"aiv_cores": 40, "ub_kb": 192, "l2_mb": 192},
    "910B4": {"aiv_cores": 40, "ub_kb": 192, "l2_mb": 192},
    "910B4-1": {"aiv_cores": 40, "ub_kb": 192, "l2_mb": 192},
    "910A": {"aiv_cores": 32, "ub_kb": 256, "l2_mb": 32},
    "310P": {"aiv_cores": 16, "ub_kb": 256, "l2_mb": 16},
}

_STOP_REQUESTED = False


def _handle_signal(signum: int, _frame: Any) -> None:
    global _STOP_REQUESTED
    _STOP_REQUESTED = True


class EdgeError(RuntimeError):
    """Structured client error for hub communication or edge execution."""

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        retryable: bool = False,
        status_code: int | None = None,
    ):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.status_code = status_code


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def normalize_origin(value: str) -> str:
    """Validate and normalize Hub origin: HTTPS or loopback HTTP only."""
    try:
        parts = urlsplit(value.strip())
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
        loopback = host.lower() == "localhost"
    if parts.scheme == "http" and not loopback:
        raise ValueError("Plain HTTP is permitted only for loopback Hub addresses")
    netloc = f"[{host}]" if ":" in host else host
    default_port = 443 if parts.scheme == "https" else 80
    if port is not None and port != default_port:
        netloc += f":{port}"
    return urlunsplit((parts.scheme, netloc, "", "", ""))


def _validate_token(token: str) -> str:
    cleaned = token.strip()
    if (
        not cleaned
        or len(cleaned) > 4096
        or not all(33 <= ord(ch) <= 126 for ch in cleaned)
    ):
        raise ValueError("Provide a valid --token or APEX_HUB_TOKEN")
    return cleaned


def _strip_secret_fields(obj: Any) -> Any:
    """Recursively drop cookie/secret keys and block raw cookie strings before HTTP upload."""
    if isinstance(obj, dict):
        sanitized: dict[str, Any] = {}
        for key, value in obj.items():
            key_lower = str(key).lower()
            if key_lower in FORBIDDEN_SECRET_KEYS or "cookie" in key_lower:
                if key_lower != "cookie_expires_at":
                    continue
            sanitized[key] = _strip_secret_fields(value)
        return sanitized
    if isinstance(obj, list):
        return [_strip_secret_fields(item) for item in obj]
    if isinstance(obj, str):
        if "cannjudge_auth=" in obj.lower():
            raise EdgeError(
                "SECRET_LEAK_BLOCKED",
                "Refusing to transmit raw CANNJudge cookie material to Hub",
            )
    return obj


class EdgeHubClient:
    """Minimal stdlib-only HTTP client for Ascend Apex Hub APIs."""

    def __init__(self, origin: str, token: str, *, timeout: float = 30.0):
        self.origin = normalize_origin(origin)
        self._token = _validate_token(token)
        self._local_probe = None
        self.allow_probe_enrollment = False
        self.timeout = timeout
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    def _bearer(self, path):
        if self._local_probe is not None:
            return self._local_probe.bearer(path)
        return self._token

    def _build_url(self, path_or_url: str) -> str:
        if path_or_url.startswith("http://") or path_or_url.startswith("https://"):
            target_parts = urlsplit(path_or_url)
            origin_parts = urlsplit(self.origin)
            if (
                target_parts.scheme != origin_parts.scheme
                or target_parts.netloc != origin_parts.netloc
            ):
                raise EdgeError(
                    "CROSS_ORIGIN_BLOCKED",
                    "Refusing to send Hub credentials to a different origin",
                )
            return path_or_url
        if not path_or_url.startswith("/"):
            path_or_url = "/" + path_or_url
        return f"{self.origin}{path_or_url}"

    def request_bytes(
        self,
        method: str,
        path_or_url: str,
        *,
        body: bytes | None = None,
        accept: str = "application/json",
        content_type: str | None = None,
        timeout: float | None = None,
    ) -> tuple[bytes, dict[str, str]]:
        headers = {
            "Authorization": f"Bearer {self._bearer(path_or_url)}",
            "Accept": accept,
            "User-Agent": "apex-edge/1.0",
        }
        if content_type:
            headers["Content-Type"] = content_type
        req = Request(
            self._build_url(path_or_url),
            data=body,
            headers=headers,
            method=method.upper(),
        )
        try:
            with self._opener.open(req, timeout=timeout or self.timeout) as resp:
                data = resp.read(MAX_JSON_RESPONSE_BYTES + 1)
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
        except HTTPError as exc:
            detail = ""
            code = f"HTTP_{exc.code}"
            try:
                raw = exc.read(8192)
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
                if isinstance(parsed, dict):
                    code = str(parsed.get("code") or code)
                    detail = str(parsed.get("detail") or parsed.get("message") or "")
            except Exception:
                pass
            finally:
                exc.close()
            retryable = exc.code in {408, 425, 429} or 500 <= exc.code <= 599
            raise EdgeError(
                code, detail, retryable=retryable, status_code=exc.code
            ) from None
        except (URLError, OSError, http.client.HTTPException) as exc:
            raise EdgeError("HUB_UNREACHABLE", str(exc), retryable=True) from None
        if len(data) > MAX_JSON_RESPONSE_BYTES:
            raise EdgeError(
                "RESPONSE_TOO_LARGE", "Response exceeded limit", retryable=True
            )
        return data, resp_headers

    def request_json(
        self,
        method: str,
        path_or_url: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        body: bytes | None = None
        content_type: str | None = None
        if payload is not None:
            safe_payload = _strip_secret_fields(payload)
            body = json.dumps(
                safe_payload, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
            content_type = "application/json"
        raw, _ = self.request_bytes(
            method,
            path_or_url,
            body=body,
            accept="application/json",
            content_type=content_type,
            timeout=timeout,
        )
        if not raw.strip():
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise EdgeError("INVALID_HUB_RESPONSE", str(exc), retryable=True) from None
        if not isinstance(parsed, dict):
            raise EdgeError(
                "INVALID_HUB_RESPONSE", "Expected JSON object", retryable=True
            )
        return parsed

    def download_file(
        self,
        path_or_url: str,
        dest: Path,
        *,
        expected_sha256: str | None = None,
        timeout: float | None = None,
    ) -> str:
        headers = {
            "Authorization": f"Bearer {self._bearer(path_or_url)}",
            "Accept": "application/octet-stream, application/gzip, */*",
            "User-Agent": "apex-edge/1.0",
        }
        req = Request(self._build_url(path_or_url), headers=headers, method="GET")
        hasher = hashlib.sha256()
        total = 0
        try:
            with self._opener.open(
                req, timeout=timeout or max(self.timeout, 60.0)
            ) as resp:
                with dest.open("wb") as fh:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_SNAPSHOT_BYTES:
                            raise EdgeError(
                                "SNAPSHOT_TOO_LARGE", "Snapshot exceeds 256 MiB limit"
                            )
                        hasher.update(chunk)
                        fh.write(chunk)
        except HTTPError as exc:
            exc.close()
            raise EdgeError(
                f"HTTP_{exc.code}",
                f"Failed to download snapshot from {path_or_url}",
                retryable=exc.code in {408, 429} or 500 <= exc.code <= 599,
            ) from None
        except (URLError, OSError, http.client.HTTPException) as exc:
            raise EdgeError(
                "SNAPSHOT_DOWNLOAD_FAILED", str(exc), retryable=True
            ) from None
        digest = hasher.hexdigest()
        if expected_sha256 and digest.lower() != expected_sha256.lower():
            raise EdgeError(
                "SNAPSHOT_CHECKSUM_MISMATCH",
                f"Expected {expected_sha256}, got {digest}",
            )
        return digest


def _run_shell_probe(
    shell_cmd: str,
    *,
    mode: str,
    ssh_host: str | None,
    timeout: float = 15.0,
) -> tuple[int, str, str]:
    if mode == "ssh":
        if not ssh_host:
            raise ValueError("--ssh-host is required when --mode=ssh")
        cmd = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            ssh_host,
            shell_cmd,
        ]
    else:
        cmd = ["sh", "-c", shell_cmd]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, "", str(exc)


def _match_soc_spec(soc_name: str) -> dict[str, int]:
    upper = soc_name.upper()
    for key in sorted(SOC_SPECS, key=len, reverse=True):
        if key in upper:
            return SOC_SPECS[key]
    return {"aiv_cores": 0, "ub_kb": 192, "l2_mb": 192}


def probe_npu_env(mode: str, device_id: int, ssh_host: str | None) -> dict[str, Any]:
    """Dynamically probe local or SSH Ascend environment with graceful dev fallback."""
    if mode not in {"local", "ssh", "auto"}:
        raise ValueError(f"Unsupported mode: {mode}")
    effective_mode = (
        "ssh"
        if (mode == "auto" and ssh_host)
        else ("local" if mode == "auto" else mode)
    )
    if effective_mode == "ssh" and not ssh_host:
        raise ValueError("--ssh-host is required when --mode=ssh")

    probe_script = (
        "echo __HOST__=$(uname -n 2>/dev/null || echo unknown); "
        'CANN_DIR="${ASCEND_HOME_PATH:-${ASCEND_TOOLKIT_HOME:-}}"; '
        'if [ -z "$CANN_DIR" ]; then '
        "  for d in /usr/local/Ascend/cann-* /usr/local/Ascend/ascend-toolkit/latest; do "
        '    if [ -d "$d" ]; then CANN_DIR="$d"; break; fi; '
        "  done; "
        "fi; "
        'echo __CANN_HOME__="$CANN_DIR"; '
        'CANN_VER=""; '
        'if [ -n "$CANN_DIR" ]; then '
        '  for vf in "$CANN_DIR/version.cfg" "$CANN_DIR/runtime/version.info" '
        '"$CANN_DIR/aarch64-linux/ascend_toolkit_install.info"; do '
        '    if [ -f "$vf" ]; then CANN_VER=$(head -n 3 "$vf" | tr "\\n" " "); break; fi; '
        "  done; "
        "fi; "
        'echo __CANN_VER__="$CANN_VER"; '
        f"if command -v npu-smi >/dev/null 2>&1; then "
        f"  echo __NPU_SMI__=1; "
        f"  npu-smi info -t board -i {int(device_id)} 2>/dev/null || npu-smi info 2>/dev/null || true; "
        f"else echo __NPU_SMI__=0; fi"
    )

    rc, stdout, _stderr = _run_shell_probe(
        probe_script,
        mode=effective_mode,
        ssh_host=ssh_host,
        timeout=15.0,
    )

    hostname = socket.gethostname()
    cann_home = ""
    cann_version = "unknown"
    npu_smi_available = False
    soc_name = "unknown-dev"

    if rc == 0 and stdout:
        for line in stdout.splitlines():
            if line.startswith("__HOST__="):
                val = line.split("=", 1)[1].strip()
                if val:
                    hostname = val
            elif line.startswith("__CANN_HOME__="):
                cann_home = line.split("=", 1)[1].strip()
            elif line.startswith("__CANN_VER__="):
                raw_ver = line.split("=", 1)[1].strip()
                match = re.search(r"(\d+\.\d+\.\d+(?:\.[A-Za-z0-9]+)?)", raw_ver)
                if match:
                    cann_version = match.group(1)
            elif line.startswith("__NPU_SMI__="):
                npu_smi_available = line.split("=", 1)[1].strip() == "1"

        if cann_version == "unknown" and cann_home:
            ver_match = re.search(r"cann-([0-9]+\.[0-9]+(?:\.[0-9]+)?)", cann_home)
            if ver_match:
                cann_version = ver_match.group(1)

        chip_match = re.search(
            r"(?:Chip Name|NPU Name)\s*:\s*([A-Za-z0-9._-]+)",
            stdout,
            flags=re.IGNORECASE,
        )
        if chip_match:
            soc_name = chip_match.group(1)
        else:
            table_match = re.search(r"\b(910B\d(?:-\d)?|910A|310P\d?)\b", stdout)
            if table_match:
                soc_name = f"Ascend{table_match.group(1)}"
            elif npu_smi_available:
                soc_name = "Ascend-detected"

    spec = _match_soc_spec(soc_name)
    return {
        "cann_home": cann_home,
        "cann_version": cann_version,
        "soc_name": soc_name,
        "aiv_cores": spec["aiv_cores"],
        "ub_kb": spec["ub_kb"],
        "l2_mb": spec["l2_mb"],
        "hostname": hostname,
        "device_id": int(device_id),
        "mode": effective_mode,
        "npu_smi_available": npu_smi_available,
    }


def _parse_expiry_iso(raw_value: Any) -> str | None:
    if raw_value is None:
        return None
    if isinstance(raw_value, (int, float)) and raw_value > 0:
        return datetime.fromtimestamp(float(raw_value), tz=UTC).isoformat()
    if isinstance(raw_value, str):
        text = raw_value.strip()
        if not text:
            return None
        if text.isdigit():
            return datetime.fromtimestamp(float(text), tz=UTC).isoformat()
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt.astimezone(UTC).isoformat()
        except ValueError:
            return None
    return None


def _mask_user_id(raw_user_id: Any) -> str | None:
    if raw_user_id is None:
        return None
    text = str(raw_user_id).strip()
    if not text:
        return None
    if len(text) <= 4:
        return "****"
    return f"****{text[-4:]}"


def read_session_metadata(session_path: str | Path) -> dict[str, Any]:
    """Read ONLY non-secret session metadata (cookie_expires_at, masked user_id).

    SECURITY INVARIANT: Never extracts, logs, or returns cookie values or auth tokens.
    """
    path = Path(session_path).expanduser()
    if not path.is_file():
        return {
            "exists": False,
            "cookie_expires_at": None,
            "user_id_masked": None,
            "expired": None,
        }
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {
            "exists": True,
            "cookie_expires_at": None,
            "user_id_masked": None,
            "expired": None,
        }
    if not isinstance(raw, dict):
        return {
            "exists": True,
            "cookie_expires_at": None,
            "user_id_masked": None,
            "expired": None,
        }

    expires_iso = (
        _parse_expiry_iso(raw.get("cookie_expires_at"))
        or _parse_expiry_iso(raw.get("expires_at"))
        or _parse_expiry_iso(raw.get("expires"))
        or _parse_expiry_iso(raw.get("expiry"))
    )
    if expires_iso is None and isinstance(raw.get("cookies"), list):
        for item in raw["cookies"]:
            if isinstance(item, dict):
                candidate = _parse_expiry_iso(
                    item.get("expires")
                    or item.get("expires_at")
                    or item.get("expirationDate")
                )
                if candidate is not None:
                    expires_iso = candidate
                    break

    expired: bool | None = None
    if expires_iso is not None:
        try:
            exp_dt = datetime.fromisoformat(expires_iso.replace("Z", "+00:00"))
            expired = exp_dt <= datetime.now(tz=UTC)
        except ValueError:
            expired = None

    raw_uid = str(raw.get("user_id") or raw.get("uid") or "").strip()
    acct_fp = (
        hashlib.sha256(raw_uid.encode("utf-8")).hexdigest()[:16] if raw_uid else None
    )
    return {
        "exists": True,
        "cookie_expires_at": expires_iso,
        "user_id_masked": _mask_user_id(raw_uid),
        "account_fingerprint": acct_fp,
        "has_cookie": isinstance(raw.get("cookies"), list)
        and any(
            isinstance(c, dict) and c.get("name") and c.get("value")
            for c in raw["cookies"]
        ),
        "expired": expired,
    }


def _guard_submitter_account_isolation(
    state_dir: Path, *, kind: str, session_path: str | Path
) -> dict[str, Any]:
    """Refuse starting/running a submitter if the opposite kind (main vs probe) uses the same CANNJudge account."""
    meta = read_session_metadata(session_path)
    resolved_path = str(Path(session_path).expanduser().resolve())
    cur_fp = meta.get("account_fingerprint")
    other_kind = "main" if kind == "probe" else "probe"
    pids_dir = state_dir / "pids"
    if not pids_dir.is_dir():
        return meta

    for pf in pids_dir.glob("*.json"):  # includes custom labels and --role both
        try:
            rec = json.loads(pf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict):
            continue
        rec_pid = int(rec.get("pid") or 0)
        if rec_pid <= 0 or rec_pid == os.getpid() or not _pid_alive(rec_pid):
            continue
        rec_kind = str(rec.get("kind") or "")
        if not rec_kind:
            slug_s = str(rec.get("slug") or pf.stem)
            if slug_s.startswith("submitter-main-"):
                rec_kind = "main"
            elif slug_s.startswith("submitter-probe-"):
                rec_kind = "probe"
        if rec_kind != other_kind:
            continue
        other_session = rec.get("session_path")
        other_fp = rec.get("account_fingerprint")
        if not other_fp and other_session:
            other_fp = read_session_metadata(other_session).get("account_fingerprint")
        if not other_fp and not other_session:
            # Backward compatibility for pre-existing daemon pid files without session_path
            other_fp = read_session_metadata(
                Path.home() / ".cannjudge/session.json"
            ).get("account_fingerprint")
            other_session = str((Path.home() / ".cannjudge/session.json").resolve())
        same_fp = bool(cur_fp and other_fp and cur_fp == other_fp)
        same_file = bool(
            other_session
            and str(Path(other_session).expanduser().resolve()) == resolved_path
        )
        if same_fp or same_file:
            raise EdgeError(
                "SUBMITTER_ACCOUNT_CONFLICT",
                (
                    f"禁止启动 {kind} 提测端：检测到正在运行的 {other_kind} 提测端 (pid={rec_pid}) "
                    f"使用了相同的 CANNJudge 账号（{meta.get('user_id_masked') or resolved_path}）。"
                    "请为 probe 指定独立的探针号 --session 文件，避免污染主号榜单。"
                ),
            )
    return meta


def _sanitized_subproc_env() -> dict[str, str]:
    """Return subprocess environment stripped of Hub bearer tokens."""
    env = os.environ.copy()
    env.pop("APEX_HUB_TOKEN", None)
    env.pop("APEX_JUDGE_TOKEN", None)
    env.pop("APEX_EDGE_JUDGE_KIND", None)
    return env


def cleanup_edge_artifacts(job_id: str | None = None) -> None:
    """Remove temporary workspace artifacts under /tmp and /dev/shm."""
    exact_name = f"{EDGE_TMP_PREFIX}{job_id}" if job_id else None
    roots = [Path(tempfile.gettempdir()), Path("/tmp"), Path("/dev/shm")]
    seen: set[Path] = set()
    for root in roots:
        try:
            resolved = root.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_dir():
            continue
        seen.add(resolved)
        try:
            for entry in resolved.iterdir():
                if exact_name is not None:
                    if entry.name != exact_name:
                        continue
                else:
                    if not entry.name.startswith(
                        EDGE_TMP_PREFIX
                    ) or entry.name.endswith(".lock"):
                        continue
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    try:
                        entry.unlink(missing_ok=True)
                    except OSError:
                        pass
        except OSError:
            continue


def _dir_size_bytes(path: Path, *, max_entries: int = 2000) -> int:
    total = 0
    count = 0
    try:
        if path.is_symlink():
            return 0
        if path.is_file():
            return path.lstat().st_size
        for root, _dirs, files in os.walk(path):
            for fname in files:
                count += 1
                if count > max_entries:
                    return total
                try:
                    st = os.lstat(os.path.join(root, fname))
                    if not os.path.islink(os.path.join(root, fname)):
                        total += st.st_size
                except OSError:
                    continue
    except OSError:
        return total
    return total


def _latest_mtime(path: Path, *, max_entries: int = 500) -> float:
    latest = 0.0
    try:
        latest = path.lstat().st_mtime
        if not path.is_dir() or path.is_symlink():
            return latest
        count = 0
        for root, _dirs, files in os.walk(path):
            try:
                mt = os.lstat(root).st_mtime
                if mt > latest:
                    latest = mt
            except OSError:
                pass
            for fname in files:
                count += 1
                if count > max_entries:
                    return latest
                try:
                    mt = os.lstat(os.path.join(root, fname)).st_mtime
                    if mt > latest:
                        latest = mt
                except OSError:
                    continue
    except OSError:
        return latest
    return latest


def _parse_float_or_none(token: str) -> float | None:
    t = (token or "").strip().upper()
    if t in {"", "NA", "N/A", "-", "--"}:
        return None
    try:
        return float(t)
    except ValueError:
        return None


def _parse_npu_smi_health(text: str, device_id: int) -> dict[str, Any]:
    """Parse npu-smi info table into HBM/temp/power/AI Core/process metrics (910B/910A/310P)."""
    lines = text.splitlines()
    cards: list[dict[str, Any]] = []
    i = 0
    while i < len(lines):
        row1 = lines[i].strip()
        if row1.startswith("|") and row1.endswith("|") and i + 1 < len(lines):
            cols1 = [c.strip() for c in row1.strip("|").split("|")]
            row2 = lines[i + 1].strip()
            if len(cols1) >= 3 and row2.startswith("|") and row2.endswith("|"):
                m_head = re.match(r"^(\d+)\s+(.+)$", cols1[0])
                m_pt = re.match(
                    r"^([\d.]+|N/?A|--?)\s+([\d.]+|N/?A|--?)\b",
                    cols1[2],
                    re.IGNORECASE,
                )
                cols2 = [c.strip() for c in row2.strip("|").split("|")]
                if m_head and m_pt and len(cols2) >= 3 and re.match(r"^\d+$", cols2[0]):
                    m_core = re.match(
                        r"^([\d.]+|N/?A|--?)\s+(.*)$", cols2[2], re.IGNORECASE
                    )
                    pairs = re.findall(r"(\d+)\s*/\s*(\d+)", cols2[2])
                    if m_core and pairs:
                        # Prefer last non-zero pair (HBM-Usage on 910B; Memory-Usage on 310P/910A)
                        hbm_used, hbm_total = 0, 0
                        for u_s, t_s in pairs:
                            u_v, t_v = int(u_s), int(t_s)
                            if t_v > 0:
                                hbm_used, hbm_total = u_v, t_v
                        hbm_pct = (
                            round(hbm_used * 100.0 / hbm_total, 1)
                            if hbm_total > 0
                            else None
                        )
                        cards.append(
                            {
                                "npu_id": int(m_head.group(1)),
                                "chip_name": m_head.group(2).strip(),
                                "card_health": cols1[1].strip(),
                                "power_w": _parse_float_or_none(m_pt.group(1)),
                                "temp_c": _parse_float_or_none(m_pt.group(2)),
                                "aicore_pct": _parse_float_or_none(m_core.group(1)),
                                "hbm_used_mb": hbm_used,
                                "hbm_total_mb": hbm_total,
                                "hbm_pct": hbm_pct,
                            }
                        )
                        i += 2
                        continue
        i += 1

    chosen: dict[str, Any] = {}
    if cards:
        for c in cards:
            if c["npu_id"] == int(device_id):
                chosen = c
                break
        if not chosen:
            chosen = cards[0]

    proc_count = 0
    proc_names: list[str] = []
    in_proc_table = False
    target_npu_id = chosen.get("npu_id") if chosen else None
    for ln in lines:
        if "Process id" in ln and "Process memory" in ln:
            in_proc_table = True
            continue
        if in_proc_table:
            if "No running processes" in ln:
                continue
            m_proc = re.match(r"^\|\s*(\d+)\s+\d+\s*\|\s*\d+\s*\|\s*([^|]+?)\s*\|", ln)
            if m_proc:
                if target_npu_id is None or int(m_proc.group(1)) == int(target_npu_id):
                    proc_count += 1
                    pname = Path(m_proc.group(2).strip()).name[:32]
                    if pname and pname not in proc_names and len(proc_names) < 5:
                        proc_names.append(pname)
    if chosen:
        chosen["npu_procs"] = proc_count
        chosen["npu_proc_names"] = proc_names
    return chosen


_EXT_WORK_EXACT_BINS = frozenset(
    {
        "bisheng",
        "bisheng-tune",
        "ccec",
        "cc1plus",
        "clang",
        "clang++",
        "gcc",
        "g++",
        "cmake",
        "ninja",
        "make",
        "opgen",
        "atc",
        "msprof",
        "mssanitizer",
        "ascend-dbg",
        "cannsim",
        "pytest",
        "ctest",
        "vllm",
        "claude",
        "codex",
    }
)
_EXT_WORK_SCRIPT_TOKENS = (
    "build.sh",
    "run_vllm",
    "sample.py",
    "reference.py",
    "bench",
    "verify_",
    "probe_",
    "msprof",
    "pytest",
    "ctest",
    "vllm",
    "tikicpulib",
    "op_kernel",
    "cannjudge",
)
_EXT_WORK_IGNORE_TOKENS = (
    "apex_edge.py",
    "npu-smi",
    "/tunnel/",
    "known_hosts_tunnel",
)


def _match_external_work_label(argv: list[str]) -> str | None:
    """Return a short process label if argv looks like an active external build/test/compute task."""
    if not argv:
        return None
    joined_low = " ".join(argv).lower()
    if any(tok in joined_low for tok in _EXT_WORK_IGNORE_TOKENS):
        return None

    exe = Path(argv[0]).name.lower()
    if exe in _EXT_WORK_EXACT_BINS:
        return exe[:32]
    if exe.startswith(("bench_", "verify_", "probe_", "ctc_bench", "test_")):
        return exe[:32]

    if exe in {"python", "python3", "bash", "sh", "zsh"} or exe.startswith("python3."):
        for arg in argv[1:]:
            if not arg or arg.startswith("-"):
                continue
            low_arg = arg.lower()
            base = Path(arg).name.lower()
            if base in _EXT_WORK_EXACT_BINS or any(
                tok in low_arg for tok in _EXT_WORK_SCRIPT_TOKENS
            ):
                return (base or exe)[:32]
        return None
    return None


def _read_external_work_procs(
    *, proc_root: Path = Path("/proc"), exclude_root_pid: int | None = None
) -> dict[str, Any]:
    """Scan /proc for active non-edge build/bench/NPU work processes without spawning subprocesses."""
    if not proc_root.is_dir():
        return {"ext_procs": 0, "ext_proc_names": []}

    root_pid = os.getpid() if exclude_root_pid is None else int(exclude_root_pid)
    children_map: dict[int, list[int]] = {}
    live_pids: list[int] = []

    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return {"ext_procs": 0, "ext_proc_names": []}

    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            stat_txt = (entry / "stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rparen = stat_txt.rfind(")")
        if rparen == -1:
            continue
        tail = stat_txt[rparen + 2 :].split()
        if len(tail) < 2:
            continue
        state = tail[0]
        if state == "Z":
            continue
        try:
            ppid = int(tail[1])
        except ValueError:
            continue
        children_map.setdefault(ppid, []).append(pid)
        live_pids.append(pid)

    excluded: set[int] = set()
    if root_pid > 0:
        stack = [root_pid]
        while stack:
            cur = stack.pop()
            if cur in excluded:
                continue
            excluded.add(cur)
            stack.extend(children_map.get(cur, ()))

    count = 0
    names: list[str] = []
    for pid in live_pids:
        if pid in excluded or pid <= 1:
            continue
        try:
            raw = (proc_root / str(pid) / "cmdline").read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        argv = [p.decode("utf-8", errors="replace") for p in raw.split(b"\x00") if p]
        label = _match_external_work_label(argv)
        if label:
            count += 1
            if label not in names and len(names) < 5:
                names.append(label)

    return {"ext_procs": count, "ext_proc_names": names}


def _read_ram_health() -> dict[str, Any]:
    meminfo = Path("/proc/meminfo")
    if not meminfo.is_file():
        return {}
    vals: dict[str, int] = {}
    try:
        for line in meminfo.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0].endswith(":"):
                key = parts[0][:-1]
                if parts[1].isdigit():
                    vals[key] = int(parts[1])  # KiB
    except OSError:
        return {}
    total_kb = vals.get("MemTotal", 0)
    if total_kb <= 0:
        return {}
    avail_kb = vals.get("MemAvailable")
    if avail_kb is None:
        avail_kb = (
            vals.get("MemFree", 0) + vals.get("Buffers", 0) + vals.get("Cached", 0)
        )
    used_kb = max(0, total_kb - avail_kb)
    return {
        "ram_used_mb": round(used_kb / 1024.0, 1),
        "ram_total_mb": round(total_kb / 1024.0, 1),
        "ram_avail_mb": round(avail_kb / 1024.0, 1),
        "ram_pct": round(used_kb * 100.0 / total_kb, 1),
    }


def _read_disk_health() -> dict[str, Any]:
    candidates = ["/", tempfile.gettempdir()]
    if Path("/workspace").is_dir():
        candidates.append("/workspace")
    worst: dict[str, Any] = {}
    seen_dev: set[int] = set()
    for p in candidates:
        try:
            st = os.stat(p)
            if st.st_dev in seen_dev:
                continue
            seen_dev.add(st.st_dev)
            du = shutil.disk_usage(p)
            if du.total <= 0:
                continue
            pct = round(du.used * 100.0 / du.total, 1)
            item = {
                "disk_mount": p,
                "disk_used_gb": round(du.used / (1024**3), 1),
                "disk_total_gb": round(du.total / (1024**3), 1),
                "disk_avail_gb": round(du.free / (1024**3), 1),
                "disk_pct": pct,
            }
            if not worst or pct > worst["disk_pct"]:
                worst = item
        except OSError:
            continue
    return worst


def _active_locked_job_ids(state_dir: Path | None = None) -> set[str]:
    active: set[str] = set()
    lock_dirs = [Path(tempfile.gettempdir())]
    if state_dir is not None:
        lock_dirs.append(state_dir / "locks")
    for ldir in lock_dirs:
        if not ldir.is_dir():
            continue
        try:
            for lf in ldir.glob(f"{EDGE_TMP_PREFIX}lock_*.lock"):
                if lf.is_symlink() or not lf.is_file():
                    continue
                try:
                    raw = lf.read_text(encoding="utf-8", errors="replace").strip()
                    if ":" in raw:
                        pid_s, jid = raw.split(":", 1)
                        if pid_s.isdigit() and _pid_alive(int(pid_s)) and jid:
                            active.add(jid.strip())
                except OSError:
                    continue
        except OSError:
            continue
    return active


def _scan_garbage_paths(
    state_dir: Path | None = None, *, include_all_logs: bool = False
) -> list[Path]:
    targets: list[Path] = []
    roots = [Path(tempfile.gettempdir()), Path("/tmp"), Path("/dev/shm")]
    seen_roots: set[Path] = set()
    for root in roots:
        try:
            r = root.resolve()
        except OSError:
            continue
        if r in seen_roots or not r.is_dir():
            continue
        seen_roots.add(r)
        try:
            for entry in r.iterdir():
                if entry.is_symlink():
                    continue
                name = entry.name
                if name.endswith(".lock"):
                    continue
                if name.startswith(
                    (EDGE_TMP_PREFIX, "kernel_meta_temp_", "ascend_build_", "apex_tmp_")
                ):
                    targets.append(entry)
        except OSError:
            continue
    plog_dir = Path.home() / "ascend" / "log" / "debug" / "plog"
    if plog_dir.is_dir():
        try:
            for entry in plog_dir.iterdir():
                if (
                    not entry.is_symlink()
                    and entry.is_file()
                    and entry.suffix == ".log"
                ):
                    targets.append(entry)
        except OSError:
            pass
    if state_dir is not None:
        log_dir = state_dir / "logs"
        if log_dir.is_dir():
            try:
                for entry in log_dir.glob("*.log"):
                    if entry.is_symlink() or not entry.is_file():
                        continue
                    if include_all_logs or entry.lstat().st_size > 1 * 1024 * 1024:
                        targets.append(entry)
            except OSError:
                pass
    return targets


def _truncate_log_tail_streaming(entry: Path, keep_tail_bytes: int) -> int:
    """Truncate a large log file in place keeping its last `keep_tail_bytes` without OOM."""
    if entry.is_symlink():
        return 0
    fd = os.open(
        str(entry),
        os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
    )
    try:
        st = os.fstat(fd)
        if st.st_size <= keep_tail_bytes:
            return 0
        os.lseek(fd, -keep_tail_bytes, os.SEEK_END)
        tail = os.read(fd, keep_tail_bytes)
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, tail)
        return max(0, st.st_size - len(tail))
    finally:
        os.close(fd)


def collect_npu_health(
    device_id: int,
    mode: str,
    ssh_host: str | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Collect real-time NPU HBM, RAM, Disk, temperature, and leftover garbage metrics."""
    health: dict[str, Any] = {"sampled_at": datetime.now(UTC).isoformat()}
    try:
        if mode == "ssh" and ssh_host:
            smi_cmd = [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=5",
                ssh_host,
                "npu-smi info",
            ]
        else:
            smi_cmd = ["npu-smi", "info"]
        res = subprocess.run(
            smi_cmd, capture_output=True, text=True, timeout=6, check=False
        )
        if res.returncode == 0 and res.stdout:
            health.update(_parse_npu_smi_health(res.stdout, device_id))
    except (OSError, subprocess.SubprocessError):
        pass

    if mode != "ssh":
        health.update(_read_ram_health())
        health.update(_read_disk_health())
        health.update(_read_external_work_procs())
        garbage_paths = _scan_garbage_paths(state_dir, include_all_logs=False)
        garbage_bytes = sum(_dir_size_bytes(p) for p in garbage_paths[:200])
        health["garbage_mb"] = round(garbage_bytes / (1024 * 1024), 1)
        health["garbage_items"] = len(garbage_paths)
    return health


def sweep_node_garbage(
    *,
    aggressive: bool = False,
    state_dir: Path | None = None,
    min_age_sec: int = 1800,
) -> dict[str, Any]:
    """Safely purge stale temp build/eval artifacts and oversized edge/plog files."""
    now_ts = time.time()
    edge_ttl = 60 if aggressive else max(60, int(min_age_sec))
    shared_build_ttl = 600 if aggressive else max(600, int(min_age_sec))
    plog_ttl = 3600 if aggressive else 86400
    log_limit_bytes = (1 if aggressive else 5) * 1024 * 1024
    keep_tail_bytes = 128 * 1024
    active_jobs = _active_locked_job_ids(state_dir)

    reclaimed_bytes = 0
    removed_items = 0

    for entry in _scan_garbage_paths(state_dir, include_all_logs=True):
        if entry.is_symlink():
            continue
        try:
            st = entry.lstat()
        except OSError:
            continue
        # Oversized daemon log: stream-truncate in place keeping tail
        if state_dir is not None and entry.parent == (state_dir / "logs"):
            if st.st_size > log_limit_bytes:
                try:
                    freed = _truncate_log_tail_streaming(entry, keep_tail_bytes)
                    if freed > 0:
                        reclaimed_bytes += freed
                        removed_items += 1
                except OSError:
                    pass
            continue
        # Never delete active running job directories held by sibling workers
        if entry.name.startswith(EDGE_TMP_PREFIX):
            jid = entry.name[len(EDGE_TMP_PREFIX) :]
            if jid and jid in active_jobs:
                continue
        latest_mt = _latest_mtime(entry)
        age = max(0.0, now_ts - latest_mt)
        is_plog = "plog" in entry.parts
        is_shared_build = entry.name.startswith(("kernel_meta_temp_", "ascend_build_"))
        ttl = (
            plog_ttl if is_plog else (shared_build_ttl if is_shared_build else edge_ttl)
        )
        if age < ttl:
            continue
        sz = _dir_size_bytes(entry)
        try:
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
            reclaimed_bytes += sz
            removed_items += 1
        except OSError:
            continue

    return {
        "cleaned_at": datetime.now(UTC).isoformat(),
        "reclaimed_mb": round(reclaimed_bytes / (1024 * 1024), 1),
        "removed_items": removed_items,
        "aggressive": bool(aggressive),
    }


def _safe_extract_tar(archive_path: Path, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    with tarfile.open(archive_path, mode="r:*") as tf:
        for member in tf.getmembers():
            member_path = (dest_resolved / member.name).resolve()
            if not str(member_path).startswith(str(dest_resolved) + os.sep) and (
                member_path != dest_resolved
            ):
                raise EdgeError(
                    "UNSAFE_ARCHIVE",
                    f"Tar member escapes target directory: {member.name}",
                )
            if member.issym() or member.islnk():
                raise EdgeError(
                    "UNSAFE_ARCHIVE",
                    f"Symlink/hardlink not allowed in snapshot archive: {member.name}",
                )
        tf.extractall(dest_resolved)


def _is_tar_archive(archive_path: Path) -> bool:
    """Return True if archive_path has gzip magic (0x1f 0x8b) or is a valid tar archive."""
    try:
        with archive_path.open("rb") as fh:
            magic = fh.read(2)
        if magic == b"\x1f\x8b":
            return True
    except OSError:
        return False
    try:
        return tarfile.is_tarfile(archive_path)
    except OSError:
        return False


def _materialize_snapshot(
    archive_path: Path,
    dest_dir: Path,
    *,
    patch_filename: str = "candidate.patch",
) -> str:
    """Extract tar archives or save plain-text patch artifacts into dest_dir."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    if _is_tar_archive(archive_path):
        _safe_extract_tar(archive_path, dest_dir)
        return "tarball"
    shutil.copyfile(archive_path, dest_dir / patch_filename)
    return "patch"


def _locate_code_root(workdir: Path) -> Path:
    if (workdir / "build.sh").is_file() or (workdir / "op_kernel").is_dir():
        return workdir
    if (workdir / "code").is_dir():
        return workdir / "code"
    for child in sorted(workdir.iterdir()):
        if child.is_dir() and (
            (child / "build.sh").is_file() or (child / "op_kernel").is_dir()
        ):
            return child
    return workdir


def _run_guard_check(code_dir: Path) -> dict[str, Any]:
    has_kernel = (code_dir / "op_kernel").is_dir()
    has_host = (code_dir / "op_host").is_dir()
    source_files = [
        p
        for p in code_dir.rglob("*")
        if p.is_file()
        and p.suffix in {".h", ".hpp", ".c", ".cc", ".cpp", ".py", ".sh", ".patch"}
    ]
    passed = bool(source_files)
    return {
        "passed": passed,
        "has_op_kernel": has_kernel,
        "has_op_host": has_host,
        "source_file_count": len(source_files),
    }


def _run_cmd_with_capture(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float = 600.0,
) -> tuple[int, str, str, float]:
    started = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        elapsed_ms = (time.monotonic() - started) * 1000.0
        return proc.returncode, proc.stdout[-8192:], proc.stderr[-8192:], elapsed_ms
    except subprocess.TimeoutExpired:
        elapsed_ms = (time.monotonic() - started) * 1000.0
        return 124, "", f"Command timed out after {timeout}s", elapsed_ms
    except OSError as exc:
        elapsed_ms = (time.monotonic() - started) * 1000.0
        return 127, "", str(exc), elapsed_ms


def _parse_bench_output(text: str) -> dict[str, Any]:
    """Parse rmit_bench output supporting standard JSON last-line protocol and geomean_us=/geomean= (P2-2)."""
    parsed: dict[str, Any] = {
        "latency_us": None,
        "weighted_latency_us": None,
        "bucket_latencies": None,
        "large_shape_tbe_ratio": None,
        "profile_version": None,
    }
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    for line in reversed(lines[-5:]):
        if line.startswith("{") and line.endswith("}"):
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                for key in ("geomean_us", "median_us", "latency_us", "geomean"):
                    val = obj.get(key)
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        parsed["latency_us"] = _positive_latency(float(val))
                        if parsed["latency_us"] is not None:
                            break
                wval = obj.get("weighted_geomean_us", obj.get("weighted_latency_us"))
                if isinstance(wval, (int, float)) and not isinstance(wval, bool):
                    parsed["weighted_latency_us"] = _positive_latency(float(wval))
                bl = obj.get("bucket_latencies")
                if isinstance(bl, dict):
                    parsed["bucket_latencies"] = bl
                lr = obj.get("large_shape_tbe_ratio")
                if isinstance(lr, (int, float)) and not isinstance(lr, bool):
                    parsed["large_shape_tbe_ratio"] = float(lr)
                pv = obj.get("profile_version")
                if isinstance(pv, int) and not isinstance(pv, bool):
                    parsed["profile_version"] = pv
                if parsed["latency_us"] is not None:
                    return parsed
    parsed["latency_us"] = _positive_latency(_parse_latency_us(text))
    return parsed


def _parse_latency_us(text: str) -> float | None:
    patterns = [
        r"(?:weighted_geomean_us|geomean_us|median_us|latency_us)\s*=\s*([0-9]+(?:\.[0-9]+)?)",
        r"(?:geomean|median|avg|latency|time)\s*=\s*([0-9]+(?:\.[0-9]+)?)(?:\s*(?:us|µs))?\b",
        r"(?:geomean|median|avg|latency|time)[_\s:=]+([0-9]+(?:\.[0-9]+)?)\s*(?:us|µs)",
        r'"(?:weighted_geomean_us|geomean_us|median_us|latency_us|geomean)"\s*:\s*([0-9]+(?:\.[0-9]+)?)',
    ]
    for pat in patterns:
        match = re.search(pat, text, flags=re.IGNORECASE)
        if match:
            try:
                return float(match.group(1))
            except ValueError:
                pass
    return None


def _positive_latency(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        latency = float(value)
    except OverflowError:
        return None
    return latency if latency > 0 and math.isfinite(latency) else None


def _run_custom_eval_cmd(
    eval_cmd: str,
    *,
    job: dict[str, Any],
    workdir: Path,
    base_dir: Path | None,
    device_id: int,
    mode: str,
    ssh_host: str | None,
) -> dict[str, Any]:
    result_path = workdir / "apex_eval_result.json"
    env = _sanitized_subproc_env()
    env.update(
        {
            "APEX_JOB_ID": str(job.get("id") or job.get("job_id") or ""),
            "APEX_JOB_KIND": str(job.get("job_kind") or job.get("kind") or "eval"),
            "APEX_WORKDIR": str(workdir),
            "APEX_CODE_DIR": str(_locate_code_root(workdir)),
            "APEX_DEVICE_ID": str(device_id),
            "APEX_RESULT_PATH": str(result_path),
            "APEX_MODE": mode,
        }
    )
    if base_dir is not None:
        env["APEX_BASE_DIR"] = str(_locate_code_root(base_dir))
    if ssh_host:
        env["APEX_SSH_HOST"] = ssh_host

    rc, stdout, stderr, elapsed_ms = _run_cmd_with_capture(
        shlex.split(eval_cmd),
        cwd=workdir,
        env=env,
        timeout=float(job.get("timeout_sec") or 900.0),
    )
    if result_path.is_file():
        try:
            parsed = json.loads(result_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                parsed.setdefault("status", "passed" if rc == 0 else "failed")
                parsed.setdefault("duration_ms", round(elapsed_ms, 2))
                return parsed
        except (OSError, ValueError):
            pass
    if stdout.strip().startswith("{"):
        try:
            parsed = json.loads(stdout.strip())
            if isinstance(parsed, dict):
                parsed.setdefault("status", "passed" if rc == 0 else "failed")
                parsed.setdefault("duration_ms", round(elapsed_ms, 2))
                return parsed
        except ValueError:
            pass
    return {
        "status": "passed" if rc == 0 else "failed",
        "exit_code": rc,
        "duration_ms": round(elapsed_ms, 2),
        "stdout_tail": stdout[-2048:],
        "stderr_tail": stderr[-2048:],
    }


def _format_patch_output(tool: str, root: Path, out: str, err: str) -> str:
    """Combine stderr and stdout from patch/git apply so rejections are never dropped."""
    parts = [p.strip() for p in (err, out) if p and p.strip()]
    detail = " | ".join(parts)
    if len(detail) > 360:
        detail = detail[:360] + "..."
    return f"{tool}@{root.name}: {detail or 'no output'}"


_GIT_OCTAL_ESCAPE_RE = re.compile(r"\\([0-7]{3}|[abfnrtv\\\"])")
_GIT_SIMPLE_ESCAPES = {
    "a": b"\a",
    "b": b"\b",
    "f": b"\f",
    "n": b"\n",
    "r": b"\r",
    "t": b"\t",
    "v": b"\v",
    "\\": b"\\",
    '"': b'"',
}


def _unescape_git_c_path(quoted: str) -> str:
    """Decode git C-style quoted path (octal UTF-8 escapes) into a clean UTF-8 path."""
    raw = quoted.strip()
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        inner = raw[1:-1]
    else:
        return raw
    buf = bytearray()
    pos = 0
    for m in _GIT_OCTAL_ESCAPE_RE.finditer(inner):
        if m.start() > pos:
            buf.extend(inner[pos : m.start()].encode("utf-8"))
        tok = m.group(1)
        if tok in _GIT_SIMPLE_ESCAPES:
            buf.extend(_GIT_SIMPLE_ESCAPES[tok])
        else:
            buf.append(int(tok, 8))
        pos = m.end()
    if pos < len(inner):
        buf.extend(inner[pos:].encode("utf-8"))
    return buf.decode("utf-8", errors="replace")


def _validate_decoded_patch_path(path: str, *, allow_dev_null: bool = False) -> str:
    """Reject control characters, absolute paths, and '..' traversal segments in diff headers."""
    if allow_dev_null and path == "/dev/null":
        return path
    if any(ch in path for ch in ("\x00", "\r", "\n")):
        raise EdgeError(
            "INVALID_PATCH_PATH",
            f"Patch header contains forbidden control characters: {path!r}",
        )
    stripped = path
    if stripped.startswith(("a/", "b/")):
        stripped = stripped[2:]
    if stripped.startswith(("/", "\\")):
        raise EdgeError(
            "INVALID_PATCH_PATH",
            f"Patch header contains forbidden absolute path: {path!r}",
        )
    parts = stripped.replace("\\", "/").split("/")
    if any(p == ".." for p in parts):
        raise EdgeError(
            "INVALID_PATCH_PATH",
            f"Patch header contains forbidden path traversal: {path!r}",
        )
    return path


_HUNK_COUNT_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


def _normalize_unified_diff(ptext: str) -> str:
    """Normalize CRLF line endings, unquote git octal UTF-8 paths, and reject unsafe header paths."""
    normalized = ptext.replace("\r\n", "\n").replace("\r", "\n")
    out_lines: list[str] = []
    old_rem = 0
    new_rem = 0
    for line in normalized.split("\n"):
        if old_rem > 0 or new_rem > 0:
            if line.startswith("\\"):
                out_lines.append(line)
                continue
            prefix_ch = line[:1]
            if prefix_ch == " " or line == "":
                old_rem = max(0, old_rem - 1)
                new_rem = max(0, new_rem - 1)
                out_lines.append(line)
                continue
            if prefix_ch == "-":
                old_rem = max(0, old_rem - 1)
                out_lines.append(line)
                continue
            if prefix_ch == "+":
                new_rem = max(0, new_rem - 1)
                out_lines.append(line)
                continue
            # Unexpected non-hunk line ends the current hunk cleanly
            old_rem = 0
            new_rem = 0

        hunk_m = _HUNK_COUNT_RE.match(line)
        if hunk_m:
            old_rem = int(hunk_m.group(1)) if hunk_m.group(1) is not None else 1
            new_rem = int(hunk_m.group(2)) if hunk_m.group(2) is not None else 1
            out_lines.append(line)
            continue

        if line.startswith(("--- ", "+++ ")):
            prefix = line[:4]
            rest = line[4:]
            path_part, sep, suffix = rest.partition("\t")
            p_strip = path_part.strip()
            if len(p_strip) >= 2 and p_strip[0] == '"' and p_strip[-1] == '"':
                decoded = _validate_decoded_patch_path(
                    _unescape_git_c_path(p_strip), allow_dev_null=True
                )
                safe_path = (
                    f'"{decoded}"' if any(c.isspace() for c in decoded) else decoded
                )
                line = f"{prefix}{safe_path}{sep}{suffix}"
            elif p_strip:
                _validate_decoded_patch_path(p_strip, allow_dev_null=True)
        elif line.startswith("diff --git "):
            body = line[len("diff --git ") :]
            tokens = re.findall(r'"(?:\\.|[^"\\])*"|\S+', body)
            if len(tokens) == 2:
                decoded_pair = []
                for tok in tokens:
                    if tok.startswith('"') and tok.endswith('"'):
                        dec = _validate_decoded_patch_path(_unescape_git_c_path(tok))
                        decoded_pair.append(
                            f'"{dec}"' if any(c.isspace() for c in dec) else dec
                        )
                    else:
                        _validate_decoded_patch_path(tok)
                        decoded_pair.append(tok)
                line = f"diff --git {decoded_pair[0]} {decoded_pair[1]}"
        elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            kw, _, val = line.partition(" ")
            kw2, _, path_val = val.partition(" ")
            if path_val.startswith('"') and path_val.endswith('"'):
                dec = _validate_decoded_patch_path(_unescape_git_c_path(path_val))
                line = f"{kw} {kw2} {dec}"
            elif path_val.strip():
                _validate_decoded_patch_path(path_val.strip())
        out_lines.append(line)
    result = "\n".join(out_lines)
    if result and not result.endswith("\n"):
        result += "\n"
    return result


def _apply_patch_chain(
    target_dir: Path,
    patch_chain: list[str] | None,
    fallback_patch_file: Path | None = None,
) -> None:
    """Apply ordered unified diff patches onto an extracted baseline source directory."""
    patches = [p for p in (patch_chain or []) if isinstance(p, str) and p.strip()]
    if not patches and fallback_patch_file and fallback_patch_file.is_file():
        txt = fallback_patch_file.read_text(encoding="utf-8", errors="replace")
        if txt.strip():
            patches = [txt]
    if not patches:
        return

    code_root = _locate_code_root(target_dir)
    roots_to_try = [target_dir]
    if code_root != target_dir:
        roots_to_try.append(code_root)

    git_bin = shutil.which("git")
    patch_bin = shutil.which("patch")
    env = _sanitized_subproc_env()

    git_strategies: list[tuple[str, list[str]]] = [
        ("git-apply", ["-c", "core.quotepath=false", "apply", "--whitespace=nowarn"]),
        (
            "git-apply-recount",
            ["-c", "core.quotepath=false", "apply", "--whitespace=nowarn", "--recount"],
        ),
        (
            "git-apply-recount-ws",
            [
                "-c",
                "core.quotepath=false",
                "apply",
                "--whitespace=nowarn",
                "--recount",
                "--ignore-whitespace",
            ],
        ),
    ]
    patch_strategies: list[tuple[str, list[str]]] = [
        ("patch", ["-p1", "--batch", "--forward"]),
        (
            "patch-fuzz1",
            ["-p1", "--batch", "--forward", "--fuzz=1", "--ignore-whitespace"],
        ),
    ]

    for idx, raw_ptext in enumerate(patches, start=1):
        ptext = _normalize_unified_diff(raw_ptext)
        tmp_patch = target_dir / f".apex_apply_{idx}.patch"
        tmp_patch.write_text(ptext, encoding="utf-8")
        applied = False
        attempts: list[str] = []
        try:
            if not git_bin and not patch_bin:
                attempts.append("neither git nor patch binary found in PATH")
            for root in roots_to_try:
                if git_bin:
                    for label, args in git_strategies:
                        chk_rc, chk_out, chk_err, _ = _run_cmd_with_capture(
                            [git_bin, *args, "--check", str(tmp_patch)],
                            cwd=root,
                            env=env,
                            timeout=30.0,
                        )
                        if chk_rc != 0:
                            attempts.append(
                                _format_patch_output(label, root, chk_out, chk_err)
                            )
                            continue
                        rc, out, err, _ = _run_cmd_with_capture(
                            [git_bin, *args, str(tmp_patch)],
                            cwd=root,
                            env=env,
                            timeout=30.0,
                        )
                        if rc == 0:
                            applied = True
                            break
                        attempts.append(_format_patch_output(label, root, out, err))
                    if applied:
                        break
                if patch_bin:
                    for label, args in patch_strategies:
                        dry_rc, dry_out, dry_err, _ = _run_cmd_with_capture(
                            [patch_bin, "--dry-run", *args, "-i", str(tmp_patch)],
                            cwd=root,
                            env=env,
                            timeout=30.0,
                        )
                        if dry_rc != 0:
                            attempts.append(
                                _format_patch_output(label, root, dry_out, dry_err)
                            )
                            continue
                        rc, out, err, _ = _run_cmd_with_capture(
                            [patch_bin, *args, "-i", str(tmp_patch)],
                            cwd=root,
                            env=env,
                            timeout=30.0,
                        )
                        if rc == 0:
                            applied = True
                            break
                        attempts.append(_format_patch_output(label, root, out, err))
                    if applied:
                        break
        finally:
            tmp_patch.unlink(missing_ok=True)
        if not applied:
            detail = " ; ".join(attempts)[:800]
            raise EdgeError(
                "PATCH_APPLY_FAILED",
                f"Failed to apply unified diff #{idx}: {detail}",
            )


def _require_local_channel(kind: str | None) -> None:
    # Only the Edge operator can pin this process. Never trust a CLI kind or a
    # server reply alone, and never inherit this consent into a build command.
    if kind not in {"main", "probe"} or os.environ.get("APEX_EDGE_JUDGE_KIND") != kind:
        raise EdgeError(
            "EXTERNAL_GATE_DISABLED",
            "本机通道未启用或用途不符。请在提测进程环境中设置与 --kind 一致的 APEX_EDGE_JUDGE_KIND。",
        )


class _LocalProbeSession:
    """Keep the parent key on the exchange path. Never retry a dispatch or a send."""

    def __init__(self, client, session_path, label, fingerprint):
        self._issuer = EdgeHubClient(
            client.origin, client._token, timeout=client.timeout
        )
        self._session_path = session_path
        self._fingerprint = fingerprint
        self._label = label
        self._lock = threading.Lock()
        self._until = 0.0
        self._ticket = ""

    def bearer(self, path):
        _require_local_channel("probe")
        if not path.startswith("/api/v1/judge/"):
            raise EdgeError("PROBE_SESSION_SCOPE", "探针会话仅可用于 Judge 接口")
        receipt = path.endswith("/report")
        if not receipt:
            meta = read_session_metadata(self._session_path)
            if (
                meta.get("expired")
                or not meta.get("has_cookie")
                or meta.get("account_fingerprint") != self._fingerprint
            ):
                raise EdgeError(
                    "SUBMITTER_ACCOUNT_MISMATCH", "本机探针登录态已失效或账号发生变化"
                )
        with self._lock:
            now = time.monotonic()
            if self._ticket and now < self._until:
                return self._ticket
            result = self._issuer.request_json(
                "POST",
                "/api/v1/judge/probe-session",
                {
                    "kind": "probe",
                    "account_fingerprint": self._fingerprint,
                    "label": self._label,
                    "receipt_only": receipt,
                },
            )
            token = result.get("token")
            lifetime = result.get("expires_in")
            if (
                not isinstance(token, str)
                or not token.startswith("ajp_")
                or type(lifetime) is not int
                or not 0 < lifetime <= 600
                or result.get("receipt_only") is not receipt
            ):
                raise EdgeError("INVALID_PROBE_SESSION", "Hub 未签发有效的短期探针会话")
            if not receipt:
                self._ticket = _validate_token(token)
                self._until = now + max(0, lifetime - 30)
            return _validate_token(token)


_ENROLLMENT_HELP = {
    "CHANNEL_CLOSED": "空间的探针通道未开启，请核对 judge_channels.probe。",
    "PROBE_SESSION_DISABLED": "部署方尚未配置探针会话密钥 APEX_JUDGE_SESSION_KEY。",
    "PROBE_KEY_NOT_ENROLLED": "请部署方为已有 Apex Key 的 agent_id 配置 probe_enrollment，无需新建长期 Key。",
    "PROBE_GRANT_EXPIRED": "此 Key 的探针端授权已过期，请部署方复核。",
}


def _judge_identity(client, kind, session_path, *, label="", state_dir=None):
    _require_local_channel(kind)
    status = client.request_json("GET", "/api/v1/judge/channels")
    if (
        kind == "probe"
        and not status.get("binding")
        and getattr(client, "allow_probe_enrollment", False)
    ):
        state = status.get("probe_enrollment")
        if state in _ENROLLMENT_HELP:
            raise EdgeError(state, _ENROLLMENT_HELP[state], status_code=403)
        if (
            state == "READY"
            and status.get("probe") is True
            and client._local_probe is None
        ):
            meta = _guard_submitter_account_isolation(
                state_dir or Path(DEFAULT_STATE_DIR).expanduser(),
                kind=kind,
                session_path=session_path,
            )
            if (
                not meta.get("account_fingerprint")
                or not meta.get("has_cookie")
                or meta.get("expired")
            ):
                raise EdgeError(
                    "SUBMITTER_ACCOUNT_MISMATCH",
                    "请检查 --session 的探针账号 ID、Cookie 和有效期",
                )
            client._local_probe = _LocalProbeSession(
                client, session_path, label, meta["account_fingerprint"]
            )
            client._token = ""
            status = client.request_json("GET", "/api/v1/judge/channels")
    node = status.get("binding")
    if (
        status.get(kind) is not True
        or not isinstance(node, dict)
        or node.get("kind") != kind
        or not node.get("label")
        or (label and node["label"] != label)
    ):
        raise EdgeError(
            "EXTERNAL_GATE_DISABLED",
            "Hub 未授予此通道或标签。请核对服务版本、通道开关及该 Key 的探针授权或专用提测绑定。",
            status_code=403,
        )
    meta = _guard_submitter_account_isolation(
        state_dir or Path(DEFAULT_STATE_DIR).expanduser(),
        kind=kind,
        session_path=session_path,
    )
    if (
        not meta.get("account_fingerprint")
        or meta["account_fingerprint"] != node.get("account_fingerprint")
        or meta.get("expired")
    ):
        raise EdgeError(
            "SUBMITTER_ACCOUNT_MISMATCH",
            "Missing, expired or unbound local Judge session",
            status_code=403,
        )
    return node, meta


def _edge_token(args):
    dedicated = os.environ.get("APEX_JUDGE_TOKEN") if args.role == "submitter" else None
    return args.token or dedicated or os.environ.get("APEX_HUB_TOKEN", "")


def _prepare_submitter(args):
    kind = getattr(args, "kind", None)
    _require_local_channel(kind)
    token = _edge_token(args)
    if args.role == "both":
        dedicated = os.environ.get("APEX_JUDGE_TOKEN", "")
        if not dedicated or dedicated == token:
            raise EdgeError(
                "SEPARATE_JUDGE_TOKEN_REQUIRED",
                "--role both requires a dedicated APEX_JUDGE_TOKEN",
            )
        token = dedicated
    client = EdgeHubClient(
        args.hub_url or os.environ.get("APEX_HUB_URL", ""), token, timeout=args.timeout
    )
    client.allow_probe_enrollment = args.role == "submitter" and kind == "probe"
    node, meta = _judge_identity(
        client, kind, args.session, label=args.label, state_dir=_state_dir(args)
    )
    if (
        getattr(args, "check_enrollment", False)
        and not getattr(args, "submit_cmd", None)
        and not meta.get("has_cookie")
    ):
        raise EdgeError("SESSION_INVALID", "本机登录态缺少 Cookie，请重新登录后检查。")
    args.label = node["label"]
    return client


def _builtin_cannjudge_submit(
    *,
    code_dir: Path,
    session_path: Path,
    problem_id: str,
    timeout_sec: float = 900.0,
    kind: str | None = None,
    account_fingerprint: str | None = None,
    confirm=None,
    on_received=None,
) -> dict[str, Any]:
    """Built-in local CANNJudge submitter using stdlib urllib + local session.json (cookies stay local)."""
    _require_local_channel(kind)
    if not confirm or not account_fingerprint:
        raise EdgeError("EXTERNAL_GATE_DISABLED", "No active Judge dispatch")
    sess_file = session_path.expanduser()
    if not sess_file.is_file():
        raise EdgeError(
            "SESSION_FILE_MISSING",
            f"Local CANNJudge session file not found: {sess_file}",
        )
    sess_raw = json.loads(sess_file.read_text(encoding="utf-8"))
    user_id = str(sess_raw.get("user_id") or sess_raw.get("uid") or "").strip()
    if hashlib.sha256(user_id.encode("utf-8")).hexdigest()[:16] != account_fingerprint:
        raise EdgeError("SUBMITTER_ACCOUNT_MISMATCH", "Local Judge account changed")
    cookies = sess_raw.get("cookies") or []
    cookie_pairs = [
        f"{c['name']}={c['value']}"
        for c in cookies
        if isinstance(c, dict) and c.get("name") and c.get("value") is not None
    ]
    if not user_id or not cookie_pairs:
        raise EdgeError(
            "SESSION_INVALID",
            "Local CANNJudge session.json is missing user_id or cookies; please re-login locally",
        )
    cookie_header = "; ".join(cookie_pairs)
    opener = build_opener(_NoRedirect())

    def _cj_json(
        method: str, path: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        url = f"{CANNJUDGE_BASE_URL}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Cookie": cookie_header,
            "Accept": "application/json",
            "User-Agent": "ascend-apex-edge/2.5",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = Request(url, data=data, headers=headers, method=method)
        try:
            with opener.open(req, timeout=30.0) as resp:
                raw = resp.read(MAX_JSON_RESPONSE_BYTES)
                return json.loads(raw.decode("utf-8")) if raw else {}
        except HTTPError as exc:
            detail = exc.read(4096).decode("utf-8", errors="replace")[:300]
            raise EdgeError(
                "CANNJUDGE_HTTP_ERROR",
                f"CANNJudge {method} {path} HTTP {exc.code}: {detail}",
            ) from exc
        except (URLError, OSError, ValueError) as exc:
            raise EdgeError(
                "CANNJUDGE_NET_ERROR", f"CANNJudge request failed: {exc}"
            ) from exc

    pid = str(problem_id or "").strip()
    if pid and not re.fullmatch(r"[0-9a-fA-F]{24}", pid):
        mapped = CANNJUDGE_PROBLEM_OBJECT_IDS.get(pid)
        if mapped:
            pid = mapped
    if not pid:
        for cand_mf in (
            code_dir / ".cannjudge-project.json",
            code_dir / "code" / ".cannjudge-project.json",
        ):
            if cand_mf.is_file():
                try:
                    mf = json.loads(cand_mf.read_text(encoding="utf-8-sig"))
                    raw_pid = str(
                        mf.get("problem_object_id") or mf.get("problem_id") or ""
                    ).strip()
                    if raw_pid:
                        pid = CANNJUDGE_PROBLEM_OBJECT_IDS.get(raw_pid, raw_pid)
                        break
                except (OSError, ValueError):
                    pass
    if not pid:
        raise EdgeError(
            "PROBLEM_ID_MISSING", "Missing problem_id for CANNJudge submission"
        )

    tpl_resp = _cj_json(
        "GET",
        f"/api/problems/{quote(pid, safe='')}/template?userId={quote(user_id, safe='')}",
    )
    tpl_data = tpl_resp.get("data", tpl_resp) if isinstance(tpl_resp, dict) else {}
    items = tpl_data.get("files") if isinstance(tpl_data, dict) else None
    if not isinstance(items, list) or not items:
        raise EdgeError("TEMPLATE_EMPTY", "CANNJudge template returned no files")

    editable, paths = [], set()
    for item in items:
        rel = item.get("path") if isinstance(item, dict) else None
        if (
            not isinstance(rel, str)
            or not rel.strip()
            or re.search(r"[\\:\x00-\x1f]", rel)
            or any(p in {"", ".", ".."} for p in rel.split("/"))
            or rel.casefold() in paths
            or not isinstance(item.get("editable"), bool)
        ):
            raise EdgeError("INVALID_TEMPLATE", "Invalid or ambiguous template entry")
        paths.add(rel.casefold())
        if item["editable"]:
            editable.append(rel)
    if not editable:
        raise EdgeError("INVALID_TEMPLATE", "No editable template files")

    root = code_dir.resolve()
    for candidate in (
        root,
        root / "code",
        root / "project",
        root / "project" / "code",
        _locate_code_root(root),
    ):
        if not candidate.resolve().is_relative_to(root):
            raise EdgeError("INVALID_TEMPLATE", "Project path escapes the workspace")
        if candidate.is_dir() and all((candidate / p).is_file() for p in editable):
            break
    else:
        raise EdgeError("EDITABLE_FILES_MISSING", "Incomplete editable template files")

    files_payload = []
    for item in items:
        rel = item["path"]
        fp = (candidate / rel).resolve()
        if not fp.is_relative_to(candidate.resolve()):
            raise EdgeError("INVALID_TEMPLATE", "Template path escapes the project")
        if not item["editable"]:
            source = item.get("content")
            if (
                not isinstance(source, str)
                or not fp.is_file()
                or fp.read_bytes() != source.encode("utf-8")
            ):
                raise EdgeError(
                    "READONLY_TEMPLATE_MODIFIED",
                    "Read-only file missing or bytes differ",
                )
            continue
        content = fp.read_text(encoding="utf-8-sig")
        if not content.strip():
            raise EdgeError("EMPTY_EDITABLE_FILE", "Editable file is empty")
        files_payload.append({"path": rel, "content": content})

    confirm()
    sub_resp = _cj_json(
        "POST",
        "/api/submissions/submit",
        {"problemId": pid, "userId": user_id, "files": files_payload},
    )
    sub_id = str((sub_resp.get("data") or {}).get("submissionId") or "").strip()
    if not sub_id:
        raise EdgeError("SUBMIT_NO_ID", "CANNJudge did not return submissionId")

    if on_received:
        on_received(sub_id)
    deadline = time.monotonic() + max(60.0, float(timeout_sec))
    result_obj: dict[str, Any] = {}
    while True:
        result_obj = _cj_json("GET", f"/api/submissions/{quote(sub_id, safe='')}")
        st = str(result_obj.get("status") or "")
        if st in CANNJUDGE_TERMINAL_STATUSES:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"submission_id": sub_id, "status": "PENDING_RECONCILIATION"}
        time.sleep(min(4.0, remaining))

    vis_times: dict[str, float] = {}
    best_times: dict[str, float] = {}
    tcs = result_obj.get("result")
    if isinstance(tcs, list):
        for idx, tc in enumerate(tcs, start=1):
            if not isinstance(tc, dict):
                continue
            tv = tc.get("time")
            bv = tc.get("best_time")
            if isinstance(tv, (int, float)) and not isinstance(tv, bool):
                vis_times[f"case_{idx}"] = float(tv)
            if isinstance(bv, (int, float)) and not isinstance(bv, bool):
                best_times[f"case_{idx}"] = float(bv)

    raw_score = result_obj.get("score")
    score_val = (
        float(raw_score)
        if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool)
        else None
    )
    st_final = str(result_obj.get("status") or "Error")
    if score_val is None and st_final in {"Pass", "Accepted"}:
        # CANNJudge /api/submissions/{id} omits total score; fetch from /api/problems/{pid}/ranking
        for _attempt in range(3):
            found_score = None
            for page in range(1, 15):
                try:
                    rk = _cj_json(
                        "GET",
                        f"/api/problems/{quote(pid, safe='')}/ranking?page={page}&size=100",
                    )
                except EdgeError:
                    break
                rows = rk.get("rows") if isinstance(rk, dict) else None
                if not isinstance(rows, list) or not rows:
                    break
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    r_sub = str(
                        row.get("submission_id")
                        or (row.get("submission") or {}).get("_id")
                        or ""
                    )
                    if r_sub == sub_id:
                        rs = row.get("score")
                        if isinstance(rs, (int, float)) and not isinstance(rs, bool):
                            found_score = float(rs)
                            break
                if found_score is not None:
                    break
                try:
                    pages_total = int(rk.get("pages") or 1)
                except (TypeError, ValueError):
                    pages_total = 1
                if page >= pages_total:
                    break
            if found_score is not None:
                score_val = found_score
                break
            time.sleep(2.0)

    est_hid_val: float | None = None
    hv_val: float | None = None
    vis_score_val: float | None = None
    if vis_times and best_times:
        vis_ratios = [
            best_times[k] / vis_times[k]
            for k in vis_times
            if k in best_times and vis_times[k] > 0 and best_times[k] > 0
        ]
        if vis_ratios:
            vis_mean = sum(vis_ratios) / len(vis_ratios)
            vis_score_val = round(vis_mean * 100.0, 4)
            total_tc = int(result_obj.get("total_testcase_count") or 50)
            if score_val is not None and total_tc > len(vis_ratios):
                hid_tc = total_tc - len(vis_ratios)
                est_hid_val = round(
                    (score_val * total_tc - vis_score_val * len(vis_ratios)) / hid_tc, 4
                )
                hv_val = (
                    round(est_hid_val / vis_score_val, 4) if vis_score_val > 0 else None
                )

    return {
        "submission_id": sub_id,
        "status": st_final,
        "score": score_val,
        "vis_score": vis_score_val,
        "est_hid": est_hid_val,
        "hv": hv_val,
        "vis_times": vis_times or None,
        "best_times": best_times or None,
        "error": str(result_obj.get("msg") or "")[:500]
        if st_final not in {"Pass", "Accepted"}
        else "",
    }


def run_npu_pipeline(
    *,
    job: dict[str, Any],
    workdir: Path,
    device_id: int,
    env_info: dict[str, Any],
    eval_cmd: str | None = None,
    mode: str = "local",
    ssh_host: str | None = None,
    base_dir: Path | None = None,
    require_baseline: bool = True,
) -> dict[str, Any]:
    """Execute structured NPU evaluation: guard_check -> accuracy -> memcheck -> rmit_bench."""
    if eval_cmd:
        return _run_custom_eval_cmd(
            eval_cmd,
            job=job,
            workdir=workdir,
            base_dir=base_dir,
            device_id=device_id,
            mode=mode,
            ssh_host=ssh_host,
        )

    if mode == "ssh":
        return {
            "status": "failed",
            "failure_class": "infrastructure",
            "failed_stage": "config",
            "error": "SSH mode requires --eval-cmd (or run apex_edge.py directly on the NPU host)",
            "stages": {},
        }

    if not env_info.get("npu_smi_available"):
        return {
            "status": "skipped",
            "measurement_status": "skipped",
            "latency_us": None,
            "baseline_latency_us": None,
            "local_proxy": None,
            "reason": "no_local_npu",
        }

    code_dir = _locate_code_root(workdir)
    stages: dict[str, Any] = {}
    guard = _run_guard_check(code_dir)
    stages["guard_check"] = guard
    if not guard["passed"]:
        return {
            "status": "failed",
            "failed_stage": "guard_check",
            "stages": stages,
        }

    run_env = _sanitized_subproc_env()
    run_env["DEVICE_ID"] = str(device_id)
    cann_home = str(env_info.get("cann_home") or "")
    set_env = Path(cann_home) / "set_env.sh" if cann_home else None
    prefix_shell = (
        f"source {shlex.quote(str(set_env))} && "
        if set_env and set_env.is_file()
        else ""
    )

    # Stage 2: accuracy
    if (code_dir / "build.sh").is_file():
        rc, out, err, dur = _run_cmd_with_capture(
            [
                "bash",
                "-lc",
                f"{prefix_shell}DEVICE_ID={int(device_id)} bash build.sh -j4 -e",
            ],
            cwd=code_dir,
            env=run_env,
            timeout=600.0,
        )
        stages["accuracy"] = {
            "passed": rc == 0,
            "exit_code": rc,
            "duration_ms": round(dur, 2),
            "stderr_tail": err[-1024:],
        }
        if rc != 0:
            return {"status": "failed", "failed_stage": "accuracy", "stages": stages}
    else:
        stages["accuracy"] = {
            "passed": False,
            "reason": "missing_build_sh_in_snapshot",
        }
        return {"status": "failed", "failed_stage": "accuracy", "stages": stages}

    # Stage 3: mssanitizer -t memcheck
    mssanitizer = shutil.which("mssanitizer")
    if mssanitizer:
        rc, _out, err, dur = _run_cmd_with_capture(
            [
                "bash",
                "-lc",
                f"{prefix_shell}{shlex.quote(mssanitizer)} -t memcheck -- bash build.sh -j4 -e",
            ],
            cwd=code_dir,
            env=run_env,
            timeout=600.0,
        )
        stages["memcheck"] = {
            "passed": rc == 0,
            "exit_code": rc,
            "duration_ms": round(dur, 2),
            "stderr_tail": err[-1024:],
        }
        if rc != 0:
            return {"status": "failed", "failed_stage": "memcheck", "stages": stages}
    else:
        return {
            "status": "failed",
            "failure_class": "infrastructure",
            "failed_stage": "dependency_missing",
            "error": "mssanitizer_unavailable",
            "stages": stages,
        }

    # Stage 4: rmit_bench (P0-1: same-card ABBA anti-thermal-drift when base_dir has bench harness)
    payload = job.get("payload") or job.get("payload_json") or {}
    if not isinstance(payload, dict):
        payload = {}
    job_metrics = job.get("metrics") if isinstance(job.get("metrics"), dict) else {}
    bench_profile = (
        job.get("bench_profile") if isinstance(job.get("bench_profile"), dict) else {}
    )
    bucket_weights = (
        bench_profile.get("bucket_weights")
        if isinstance(bench_profile.get("bucket_weights"), dict)
        else None
    )
    if bucket_weights:
        run_env["APEX_BUCKET_WEIGHTS_JSON"] = json.dumps(bucket_weights)

    bench_script = None
    for candidate in ("rmit_bench.sh", "bench.sh", "scripts/rmit_bench.py"):
        if (code_dir / candidate).is_file():
            bench_script = code_dir / candidate
            break

    base_code = _locate_code_root(base_dir) if base_dir is not None else None
    base_bench = None
    if base_code is not None:
        for candidate in ("rmit_bench.sh", "bench.sh", "scripts/rmit_bench.py"):
            if (base_code / candidate).is_file():
                base_bench = base_code / candidate
                break

    raw_baseline = (
        job.get("baseline_latency_us")
        if job.get("baseline_latency_us") is not None
        else (
            job_metrics.get("baseline_latency_us")
            if job_metrics.get("baseline_latency_us") is not None
            else (
                payload.get("baseline_latency_us")
                if payload.get("baseline_latency_us") is not None
                else bench_profile.get("baseline_latency_us")
            )
        )
    )
    baseline_latency_us = _positive_latency(raw_baseline) if require_baseline else None
    latency_us: float | None = None
    weighted_proxy: float | None = None
    bucket_deltas: dict[str, Any] | None = None
    large_shape_tbe_ratio: float | None = None
    profile_version: int | None = (
        int(bench_profile["profile_version"])
        if isinstance(bench_profile.get("profile_version"), int)
        else None
    )
    measurement_protocol = "single"
    abba_samples: dict[str, list[float]] | None = None

    def _run_bench_once(
        script_path: Path, cwd_path: Path
    ) -> tuple[int, dict[str, Any], str, float]:
        runner = "python3" if script_path.suffix == ".py" else "bash"
        rc_b, out_b, err_b, dur_b = _run_cmd_with_capture(
            [
                "bash",
                "-lc",
                f"{prefix_shell}DEVICE_ID={int(device_id)} {runner} {shlex.quote(str(script_path))}",
            ],
            cwd=cwd_path,
            env=run_env,
            timeout=600.0,
        )
        return rc_b, _parse_bench_output(out_b), err_b, dur_b

    if bench_script is not None:
        use_abba = bool(
            require_baseline
            and baseline_latency_us is None
            and base_bench is not None
            and base_code is not None
        )
        if use_abba and base_bench is not None and base_code is not None:
            # base(warmup) -> base_1 -> cand_1 -> cand_2 -> base_2
            measurement_protocol = "ABBA"
            _w_rc, _w_parsed, _w_err, _w_dur = _run_bench_once(base_bench, base_code)
            b1_rc, b1_parsed, b1_err, b1_dur = _run_bench_once(base_bench, base_code)
            c1_rc, c1_parsed, c1_err, c1_dur = _run_bench_once(bench_script, code_dir)
            c2_rc, c2_parsed, c2_err, c2_dur = _run_bench_once(bench_script, code_dir)
            b2_rc, b2_parsed, b2_err, b2_dur = _run_bench_once(base_bench, base_code)
            total_dur = b1_dur + c1_dur + c2_dur + b2_dur
            any_failed_rc = next(
                (rc_x for rc_x in (c1_rc, c2_rc, b1_rc, b2_rc) if rc_x != 0), 0
            )
            if any_failed_rc != 0:
                stages["rmit_bench"] = {
                    "passed": False,
                    "exit_code": any_failed_rc,
                    "duration_ms": round(total_dur, 2),
                    "latency_us": None,
                    "baseline_latency_us": None,
                    "protocol": "ABBA",
                    "stderr_tail": (c1_err or c2_err or b1_err or b2_err)[-1024:],
                }
                return {
                    "status": "failed",
                    "failed_stage": "rmit_bench",
                    "stages": stages,
                }
            b_vals = [
                v
                for v in (b1_parsed["latency_us"], b2_parsed["latency_us"])
                if v is not None
            ]
            c_vals = [
                v
                for v in (c1_parsed["latency_us"], c2_parsed["latency_us"])
                if v is not None
            ]
            if len(b_vals) == 2:
                baseline_latency_us = round(math.sqrt(b_vals[0] * b_vals[1]), 4)
            if len(c_vals) == 2:
                latency_us = round(math.sqrt(c_vals[0] * c_vals[1]), 4)
            abba_samples = {"base": b_vals, "cand": c_vals}
            large_shape_tbe_ratio = c2_parsed.get(
                "large_shape_tbe_ratio"
            ) or c1_parsed.get("large_shape_tbe_ratio")
            profile_version = profile_version or c1_parsed.get("profile_version")
            bw_base = [
                v
                for v in (
                    b1_parsed["weighted_latency_us"],
                    b2_parsed["weighted_latency_us"],
                )
                if v is not None
            ]
            bw_cand = [
                v
                for v in (
                    c1_parsed["weighted_latency_us"],
                    c2_parsed["weighted_latency_us"],
                )
                if v is not None
            ]
            if len(bw_base) == 2 and len(bw_cand) == 2:
                w_base = math.sqrt(bw_base[0] * bw_base[1])
                w_cand = math.sqrt(bw_cand[0] * bw_cand[1])
                if w_cand > 0 and math.isfinite(w_base / w_cand):
                    weighted_proxy = round(w_base / w_cand, 4)
            b1_bl = b1_parsed.get("bucket_latencies")
            b2_bl = b2_parsed.get("bucket_latencies")
            c1_bl = c1_parsed.get("bucket_latencies")
            c2_bl = c2_parsed.get("bucket_latencies")
            if isinstance(b1_bl, dict) and isinstance(c1_bl, dict):
                bucket_deltas = {}
                weighted_log_sum = 0.0
                weight_total = 0.0
                for bkey, bval1 in b1_bl.items():
                    bp1 = _positive_latency(bval1)
                    bp2 = (
                        _positive_latency(b2_bl.get(bkey))
                        if isinstance(b2_bl, dict)
                        else None
                    )
                    cp1 = _positive_latency(c1_bl.get(bkey))
                    cp2 = (
                        _positive_latency(c2_bl.get(bkey))
                        if isinstance(c2_bl, dict)
                        else None
                    )
                    bp = (
                        math.sqrt(bp1 * bp2)
                        if (bp1 is not None and bp2 is not None)
                        else bp1
                    )
                    cp = (
                        math.sqrt(cp1 * cp2)
                        if (cp1 is not None and cp2 is not None)
                        else cp1
                    )
                    if bp is not None and cp is not None:
                        reg_pct = round(((cp - bp) / bp) * 100.0, 2)
                        w = (
                            float(bucket_weights.get(bkey, 0.0))
                            if isinstance(bucket_weights, dict)
                            and isinstance(bucket_weights.get(bkey), (int, float))
                            and not isinstance(bucket_weights.get(bkey), bool)
                            and float(bucket_weights.get(bkey)) > 0.0
                            else 0.0
                        )
                        bucket_deltas[bkey] = {
                            "base_us": round(bp, 4),
                            "cand_us": round(cp, 4),
                            "regression_pct": reg_pct,
                            "weight": w,
                        }
                        if w > 0.0:
                            weighted_log_sum += w * (math.log(bp) - math.log(cp))
                            weight_total += w
                if weighted_proxy is None and weight_total > 0.0:
                    w_sp = math.exp(weighted_log_sum / weight_total)
                    if math.isfinite(w_sp) and w_sp > 0.0:
                        weighted_proxy = round(w_sp, 4)
            stages["rmit_bench"] = {
                "passed": True,
                "exit_code": 0,
                "duration_ms": round(total_dur, 2),
                "latency_us": latency_us,
                "baseline_latency_us": baseline_latency_us,
                "protocol": "ABBA",
                "stderr_tail": (c1_err or c2_err or b1_err or b2_err)[-1024:],
            }
        else:
            rc, parsed_b, err, dur = _run_bench_once(bench_script, code_dir)
            latency_us = parsed_b["latency_us"]
            large_shape_tbe_ratio = parsed_b.get("large_shape_tbe_ratio")
            profile_version = profile_version or parsed_b.get("profile_version")
            stages["rmit_bench"] = {
                "passed": rc == 0,
                "exit_code": rc,
                "duration_ms": round(dur, 2),
                "latency_us": latency_us,
                "stderr_tail": err[-1024:],
            }
            if rc != 0:
                return {
                    "status": "failed",
                    "failed_stage": "rmit_bench",
                    "stages": stages,
                }
    else:
        stages["rmit_bench"] = {
            "skipped": True,
            "reason": "bench_harness_unavailable",
            "latency_us": None,
        }

    if latency_us is None or (require_baseline and baseline_latency_us is None):
        measurement_status = "skipped" if bench_script is None else "inconclusive"
        return {
            "status": measurement_status,
            "measurement_status": measurement_status,
            "latency_us": latency_us,
            "baseline_latency_us": baseline_latency_us,
            "local_proxy": None,
            "stages": stages,
            "reason": "no_executable_npu_measurement",
            "soc_name": env_info.get("soc_name"),
            "cann_version": env_info.get("cann_version"),
        }

    local_proxy = None
    if baseline_latency_us is not None:
        speedup = baseline_latency_us / latency_us
        if math.isfinite(speedup):
            local_proxy = round(speedup, 4)

    return {
        "status": "passed",
        "measurement_status": "measured",
        "measurement_protocol": measurement_protocol,
        "baseline_latency_us": baseline_latency_us,
        "latency_us": latency_us,
        "local_proxy": local_proxy,
        **({"weighted_proxy": weighted_proxy} if weighted_proxy is not None else {}),
        **({"bucket_deltas": bucket_deltas} if bucket_deltas is not None else {}),
        **(
            {"large_shape_tbe_ratio": large_shape_tbe_ratio}
            if large_shape_tbe_ratio is not None
            else {}
        ),
        **({"profile_version": profile_version} if profile_version is not None else {}),
        **({"abba_samples": abba_samples} if abba_samples is not None else {}),
        "stages": stages,
        "soc_name": env_info.get("soc_name"),
        "cann_version": env_info.get("cann_version"),
    }


def run_ab_verify(
    *,
    job: dict[str, Any],
    cand_dir: Path,
    base_dir: Path,
    device_id: int,
    env_info: dict[str, Any],
    eval_cmd: str | None = None,
    mode: str = "local",
    ssh_host: str | None = None,
) -> dict[str, Any]:
    """Compare paired measurements from both snapshots on one device."""
    payload = job.get("payload") or job.get("payload_json") or {}
    if not isinstance(payload, dict):
        payload = {}

    rounds = max(1, min(int(payload.get("rounds") or job.get("rounds") or 3), 10))
    result: dict[str, Any] = {"kind": "ab_verify", "rounds": rounds}
    base_times: list[float] = []
    cand_times: list[float] = []
    if eval_cmd:
        result.update(
            _run_custom_eval_cmd(
                eval_cmd,
                job=job,
                workdir=cand_dir,
                base_dir=base_dir,
                device_id=device_id,
                mode=mode,
                ssh_host=ssh_host,
            )
        )
        if str(result.get("status") or "").strip().lower() != "passed":
            return {**result, "winner_rule_id": None}
        stages = result.get("stages")
        skipped = isinstance(stages, dict) and any(
            isinstance(stage, dict) and stage.get("skipped")
            for stage in stages.values()
        )
        a_times = result.get("a_times_us")
        b_times = result.get("b_times_us")
        if (
            str(result.get("measurement_status") or "").strip().lower() == "measured"
            and not skipped
            and isinstance(a_times, list)
            and isinstance(b_times, list)
            and len(a_times) == len(b_times)
        ):
            for a_time, b_time in zip(a_times, b_times):
                base_time, cand_time = (
                    _positive_latency(a_time),
                    _positive_latency(b_time),
                )
                if base_time is None or cand_time is None:
                    break
                base_times.append(base_time)
                cand_times.append(cand_time)
            if len(base_times) != len(a_times):
                base_times.clear()
                cand_times.clear()
    else:
        for _ in range(rounds):
            paired_times = []
            for side, workdir in (("baseline", base_dir), ("candidate", cand_dir)):
                report = run_npu_pipeline(
                    job=job,
                    workdir=workdir,
                    device_id=device_id,
                    env_info=env_info,
                    mode=mode,
                    ssh_host=ssh_host,
                    require_baseline=False,
                )
                if report.get("status") == "failed":
                    return {
                        **result,
                        "status": "failed",
                        "failed_stage": f"ab_{side}",
                        "failure_class": "infrastructure",
                        f"{side}_result": report,
                        "winner_rule_id": None,
                    }
                stage_metrics = report.get("stages")
                skipped = isinstance(stage_metrics, dict) and any(
                    isinstance(stage, dict) and stage.get("skipped")
                    for stage in stage_metrics.values()
                )
                latency = _positive_latency(report.get("latency_us"))
                if (
                    report.get("status") == "passed"
                    and report.get("measurement_status") == "measured"
                    and not skipped
                    and latency is not None
                ):
                    paired_times.append(latency)
            if len(paired_times) == 2:
                base_times.append(paired_times[0])
                cand_times.append(paired_times[1])

    result.update(
        {
            "rounds": rounds,
            "a_times_us": base_times,
            "b_times_us": cand_times,
            "speedup_geomean": None,
            "ab_passed": None,
            "winner_rule_id": None,
        }
    )
    if len(base_times) >= rounds:
        mean_log_ratio = math.fsum(
            math.log(a_time) - math.log(b_time)
            for a_time, b_time in zip(base_times, cand_times)
        ) / len(base_times)
        try:
            speedup = _positive_latency(math.exp(mean_log_ratio))
        except OverflowError:
            speedup = None
        if speedup is not None:
            speedup = round(speedup, 4)
            ab_passed = speedup >= 1.0
            return {
                **result,
                "status": "passed",
                "measurement_status": "measured",
                "speedup_geomean": speedup,
                "ab_passed": ab_passed,
                "winner_rule_id": payload.get(
                    "candidate_rule_id" if ab_passed else "incumbent_rule_id"
                ),
            }
    return {
        **result,
        "status": "inconclusive",
        "measurement_status": "inconclusive",
        "reason": "missing_valid_paired_measurements",
    }


def _card_lock_path(
    env_info: dict[str, Any],
    device_id: int,
    ssh_host: str | None,
    state_dir: Path | None = None,
) -> Path:
    host_raw = str(ssh_host or env_info.get("hostname") or "local").strip().lower()
    host_slug = re.sub(r"[^a-z0-9._-]+", "_", host_raw)[:48] or "local"
    lock_dir = (state_dir or Path(DEFAULT_STATE_DIR).expanduser()) / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(lock_dir, 0o700)
    except OSError:
        pass
    return lock_dir / f"{EDGE_TMP_PREFIX}lock_{host_slug}_dev{int(device_id)}.lock"


class _HeartbeatKeepalive:
    """Background heartbeat thread preventing Hub 90s offline reap during long NPU/Judge jobs."""

    def __init__(self, send_fn: Any, interval_s: float = 20.0) -> None:
        self._send_fn = send_fn
        self._interval = max(10.0, float(interval_s))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> _HeartbeatKeepalive:
        def _loop() -> None:
            while not self._stop.wait(self._interval):
                try:
                    self._send_fn()
                except Exception as exc:
                    print(
                        f"[warn] keepalive heartbeat failed: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )

        self._thread = threading.Thread(target=_loop, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)


def _execute_npu_job(
    client: EdgeHubClient,
    job: dict[str, Any],
    *,
    device_id: int,
    env_info: dict[str, Any],
    eval_cmd: str | None,
    mode: str,
    ssh_host: str | None,
    state_dir: Path | None = None,
    keepalive_fn: Any = None,
    node_id: str | None = None,
) -> None:
    job_id = str(job.get("id") or job.get("job_id") or "")
    if not job_id:
        return
    kind = str(job.get("job_kind") or job.get("kind") or "eval")
    payload = job.get("payload") or job.get("payload_json") or {}
    if not isinstance(payload, dict):
        payload = {}
    work_root: Path | None = None
    lock_fd: int | None = None
    try:
        try:
            import fcntl

            lock_path = _card_lock_path(
                env_info, device_id, ssh_host, state_dir=state_dir
            )
            lock_fd = os.open(
                str(lock_path),
                os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except ImportError:
            lock_fd = None
        except BlockingIOError as lock_exc:
            if lock_fd is not None:
                try:
                    os.close(lock_fd)
                except OSError:
                    pass
                lock_fd = None
            raise EdgeError(
                "CARD_BUSY_LOCAL_LOCK",
                f"Device {device_id} is already exclusively locked by another local apex-edge process",
            ) from lock_exc
        work_root = Path(tempfile.mkdtemp(prefix=EDGE_TMP_PREFIX))
        if lock_fd is not None:
            os.lseek(lock_fd, 0, os.SEEK_SET)
            os.ftruncate(lock_fd, 0)
            workspace_id = work_root.name[len(EDGE_TMP_PREFIX) :]
            os.write(lock_fd, f"{os.getpid()}:{workspace_id}\n".encode("utf-8"))
        cand_dir = work_root / "candidate"
        base_dir = work_root / "baseline"
        cand_dir.mkdir(parents=True, exist_ok=True)
        base_id = job.get("base_snapshot_id") or payload.get("base_snapshot_id")
        base_url = (
            job.get("base_snapshot_url")
            or payload.get("base_snapshot_url")
            or (f"/api/v1/platform/snapshots/{base_id}/download" if base_id else None)
        )
        base_sha256 = job.get("base_snapshot_sha256") or payload.get(
            "base_snapshot_sha256"
        )
        base_archive = work_root / "baseline.artifact"
        base_downloaded = False

        snapshot_id = job.get("snapshot_id") or payload.get("snapshot_id")
        snap_url = (
            job.get("download_path")
            or job.get("snapshot_url")
            or payload.get("download_path")
            or payload.get("snapshot_url")
            or (
                f"/api/v1/platform/snapshots/{snapshot_id}/download"
                if snapshot_id
                else None
            )
        )
        candidate_ready = False
        if snap_url and (kind != "ab_verify" or base_url):
            archive = work_root / "candidate.artifact"
            client.download_file(
                str(snap_url),
                archive,
                expected_sha256=job.get("snapshot_sha256")
                or payload.get("snapshot_sha256"),
            )
            if _is_tar_archive(archive):
                _safe_extract_tar(archive, cand_dir)
                candidate_ready = True
            else:
                if base_url:
                    client.download_file(
                        str(base_url),
                        base_archive,
                        expected_sha256=base_sha256,
                    )
                    base_downloaded = True
                    _materialize_snapshot(
                        base_archive, cand_dir, patch_filename="baseline.patch"
                    )
                shutil.copyfile(archive, cand_dir / "candidate.patch")
                raw_chain = job.get("patch_chain") or payload.get("patch_chain")
                patch_chain = list(raw_chain) if isinstance(raw_chain, list) else None
                if base_downloaded and _is_tar_archive(base_archive):
                    _apply_patch_chain(
                        cand_dir,
                        patch_chain,
                        fallback_patch_file=cand_dir / "candidate.patch",
                    )
                    candidate_ready = True

        if candidate_ready and base_url:
            base_dir.mkdir(parents=True, exist_ok=True)
            if not base_downloaded:
                client.download_file(
                    str(base_url), base_archive, expected_sha256=base_sha256
                )
        baseline_ready = base_archive.is_file() and _is_tar_archive(base_archive)
        if baseline_ready:
            base_dir.mkdir(parents=True, exist_ok=True)
            _safe_extract_tar(base_archive, base_dir)

        if kind == "ab_verify":
            if candidate_ready and baseline_ready:
                raw_report = run_ab_verify(
                    job=job,
                    cand_dir=cand_dir,
                    base_dir=base_dir,
                    device_id=device_id,
                    env_info=env_info,
                    eval_cmd=eval_cmd,
                    mode=mode,
                    ssh_host=ssh_host,
                )
            else:
                raw_report = {
                    "status": "inconclusive",
                    "measurement_status": "inconclusive",
                    "winner_rule_id": None,
                    "reason": "missing_executable_ab_snapshots",
                }
        else:
            raw_report = run_npu_pipeline(
                job=job,
                workdir=cand_dir,
                device_id=device_id,
                env_info=env_info,
                eval_cmd=eval_cmd,
                mode=mode,
                ssh_host=ssh_host,
                base_dir=base_dir if baseline_ready else None,
            )
        raw_status = str(raw_report.get("status") or "failed").strip().lower()
        norm_status = raw_status if raw_status in {"passed", "canceled"} else "failed"
        stages = raw_report.get("stages")
        if not isinstance(stages, dict):
            stages = {}
        metrics = {
            **{
                k: v
                for k, v in raw_report.items()
                if k not in {"status", "step", "log_excerpt"}
            },
            "measurement_status": str(raw_report.get("measurement_status") or "")
            .strip()
            .lower(),
        }
        for metric_name, stage_name in (
            ("guard_passed", "guard_check"),
            ("accuracy_passed", "accuracy"),
            ("sanitizer_passed", "memcheck"),
        ):
            stage = stages.get(stage_name)
            if isinstance(stage, dict):
                if stage.get("skipped"):
                    metrics.pop(metric_name, None)
                elif isinstance(stage.get("passed"), bool):
                    metrics[metric_name] = stage["passed"]
        if not metrics["measurement_status"]:
            if raw_status == "passed" and kind != "ab_verify":
                metrics["measurement_status"] = "measured"
            else:
                metrics["measurement_status"] = "unknown"
        if any(
            isinstance(stage, dict) and stage.get("skipped")
            for stage in stages.values()
        ):
            metrics["measurement_status"] = "skipped"
        if raw_status in {"skipped", "inconclusive"}:
            metrics["measurement_status"] = raw_status
            metrics["error"] = str(
                raw_report.get("reason") or raw_report.get("error") or ""
            )[:500]
        if kind == "ab_verify" and (
            raw_status != "passed" or metrics["measurement_status"] != "measured"
        ):
            metrics["winner_rule_id"] = None
        report = {
            "status": norm_status,
            "step": str(
                raw_report.get("failed_stage")
                or (
                    "measurement_skipped"
                    if raw_status == "skipped"
                    else "measurement_inconclusive"
                    if raw_status == "inconclusive"
                    else "done"
                )
            ),
            "log_excerpt": str(raw_report.get("error") or "")[:19000],
            "metrics": metrics,
        }
    except Exception as exc:
        report = {
            "status": "failed",
            "step": "edge_exception",
            "log_excerpt": str(exc)[:19000],
            "metrics": {"error": str(exc), "failure_class": "infrastructure"},
        }
    finally:
        if work_root is not None:
            shutil.rmtree(work_root, ignore_errors=True)
        if lock_fd is not None:
            try:
                import fcntl

                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                os.close(lock_fd)
            except Exception:
                pass

    reporting_node = job.get("node_id") or node_id
    attempt_id = job.get("attempt_id") or job.get("dispatch_token")
    if reporting_node:
        report["node_id"] = str(reporting_node)
    if attempt_id:
        report["attempt_id"] = str(attempt_id)
    if job.get("dispatch_attempt") is not None:
        report["dispatch_attempt"] = int(job["dispatch_attempt"])

    try:
        client.request_json("POST", f"/api/v1/compute/jobs/{job_id}/report", report)
    except EdgeError as exc:
        if exc.status_code == 404:
            print(
                f"[warn] job {job_id} report returned 404 (likely released/cancelled); ignoring",
                file=sys.stderr,
                flush=True,
            )
            return
        raise


def _execute_judge_job(
    client: EdgeHubClient,
    job: dict[str, Any],
    *,
    kind: str,
    session_path: Path,
    submit_cmd: str | None,
    state_dir: Path | None = None,
) -> None:
    _require_local_channel(kind)
    submission_record_id = str(
        job.get("submission_row_id")
        or job.get("id")
        or job.get("submission_record_id")
        or ""
    )
    if not submission_record_id:
        return
    action = str(job.get("action") or kind)
    if str(UUID(submission_record_id)) != submission_record_id:
        raise EdgeError("INVALID_DISPATCH", "Invalid submission id")
    work_root = Path(
        tempfile.mkdtemp(prefix=f"{EDGE_TMP_PREFIX}judge_{submission_record_id}_")
    )
    received_id = ""
    try:
        if kind == "probe":
            if (
                job.get("snapshot_track") != "probe_shell"
                or job.get("probe_gate_verified") is not True
            ):
                raise EdgeError(
                    "EDGE_PROBE_ISOLATION_REJECTED",
                    "Missing snapshot_track='probe_shell' or probe_gate_verified=true from Hub",
                )
        if job.get("target_kind") != kind or job.get("action") not in (
            {"probe"} if kind == "probe" else {"promote_main", "rollback_main"}
        ):
            raise EdgeError(
                "SUBMITTER_KIND_MISMATCH", "Judge action or destination mismatch"
            )
        node, _ = _judge_identity(client, kind, session_path, state_dir=state_dir)
        route = f"/api/v1/judge/submissions/{submission_record_id}"
        for prefix, path_key in (("", "download_path"), ("base_", "base_snapshot_url")):
            ident = job.get(prefix + "snapshot_id")
            if prefix and not ident and not job.get(path_key):
                continue
            if (
                not ident
                or str(UUID(ident)) != ident
                or job.get(path_key) != f"{route}/material/{ident}"
                or not re.fullmatch(
                    "[a-f0-9]{64}", job.get(prefix + "snapshot_sha256") or ""
                )
            ):
                raise EdgeError(
                    "INVALID_DISPATCH", "Missing or mismatched Judge artifact"
                )

        def confirm():
            current, _ = _judge_identity(
                client, kind, session_path, state_dir=state_dir
            )
            if current != node:
                raise EdgeError("SUBMITTER_ACCOUNT_MISMATCH", "Judge binding changed")
            res = client.request_json("POST", f"{route}/confirm", {})
            if (
                res.get("confirmed") is not True
                or res.get("kind") != kind
                or res.get("submission_row_id") != submission_record_id
            ):
                raise EdgeError("EXTERNAL_GATE_DISABLED", "Dispatch not confirmed")

        code_dir = work_root / "code"
        code_dir.mkdir(parents=True, exist_ok=True)
        archive = work_root / "submission.artifact"
        client.download_file(
            job["download_path"], archive, expected_sha256=job["snapshot_sha256"]
        )
        if _is_tar_archive(archive):
            _safe_extract_tar(archive, code_dir)
        else:
            chain = job.get("patch_chain")
            if (
                not job.get("base_snapshot_url")
                or not isinstance(chain, list)
                or not chain
                or not all(isinstance(p, str) and p.strip() for p in chain)
                or chain[-1].encode("utf-8") != archive.read_bytes()
            ):
                raise EdgeError(
                    "INVALID_DISPATCH", "Missing or inconsistent Judge patch lineage"
                )
            base_archive = work_root / "baseline.artifact"
            client.download_file(
                job["base_snapshot_url"],
                base_archive,
                expected_sha256=job["base_snapshot_sha256"],
            )
            _safe_extract_tar(base_archive, code_dir)
            _apply_patch_chain(code_dir, chain, fallback_patch_file=archive)

        if kind == "probe":
            marker_root = code_dir / ".probe-shell-only"
            has_marker = marker_root.is_file() and not marker_root.is_symlink()
            if not has_marker:
                children = [
                    p for p in code_dir.iterdir() if p.is_dir() and not p.is_symlink()
                ]
                if len(children) == 1:
                    marker_child = children[0] / ".probe-shell-only"
                    if marker_child.is_file() and not marker_child.is_symlink():
                        has_marker = True
            if not has_marker:
                raise EdgeError(
                    "EDGE_PROBE_ISOLATION_REJECTED",
                    "Unpacked probe project is missing required .probe-shell-only marker file",
                )

        def remember_receipt(sub_id):
            nonlocal received_id
            received_id = sub_id
            # Preserve the external id before a long poll or an interrupted process.
            client.request_json(
                "POST",
                f"{route}/report",
                {
                    "submission_id": sub_id,
                    "status": "PENDING_RECONCILIATION",
                },
            )

        if not submit_cmd:
            parsed = _builtin_cannjudge_submit(
                code_dir=code_dir,
                kind=kind,
                account_fingerprint=node["account_fingerprint"],
                confirm=confirm,
                on_received=remember_receipt,
                session_path=session_path,
                problem_id=str(
                    job.get("problem_object_id") or job.get("problem_id") or ""
                ),
                timeout_sec=float(job.get("timeout_sec") or 900.0),
            )
            rc = 0 if not parsed.get("error") else 1
        else:
            env = _sanitized_subproc_env()
            env.update(
                {
                    "APEX_SUBMISSION_RECORD_ID": submission_record_id,
                    "APEX_RUN_ID": str(job.get("run_id") or ""),
                    "APEX_ACTION": action,
                    "APEX_SUBMIT_KIND": kind,
                    "APEX_WORKDIR": str(code_dir),
                    "APEX_SESSION_PATH": str(session_path.expanduser()),
                    "APEX_NOTE": str(job.get("note") or ""),
                }
            )
            confirm()
            rc, stdout, _stderr, _dur = _run_cmd_with_capture(
                shlex.split(submit_cmd),
                cwd=work_root,
                env=env,
                timeout=float(job.get("timeout_sec") or 600.0),
            )
            parsed = {}
            if stdout.strip():
                last_line = stdout.strip().splitlines()[-1]
                try:
                    candidate = json.loads(stdout.strip())
                    if isinstance(candidate, dict):
                        parsed = candidate
                except ValueError:
                    try:
                        candidate = json.loads(last_line)
                        if isinstance(candidate, dict):
                            parsed = candidate
                    except ValueError:
                        pass

        received_id = str(parsed.get("submission_id") or "").strip()
        verdict = str(parsed.get("status") or "").strip()
        if not received_id:
            verdict = "SUBMIT_ERROR"
        elif not verdict:
            verdict = "PENDING_RECONCILIATION"

        session_meta = read_session_metadata(session_path)
        # Never reflect arbitrary executor output, server error bodies or source to Hub.
        err_msg = "" if rc == 0 else f"SUBMIT_EXECUTOR_ERROR rc={rc}"
        report = {
            "submission_id": received_id,
            "status": verdict,
            "score": parsed.get("score"),
            "vis_times": parsed.get("vis_times"),
            "best_times": parsed.get("best_times"),
            "est_hid": parsed.get("est_hid"),
            "hv": parsed.get("hv"),
            "vis_score": parsed.get("vis_score"),
            "daily_used": parsed.get("daily_used"),
            "cookie_expires_at": session_meta.get("cookie_expires_at"),
            "error_message": err_msg,
        }
    except Exception as exc:
        session_meta = read_session_metadata(session_path)
        report = {
            "submission_id": received_id,
            "status": "PENDING_RECONCILIATION" if received_id else "SUBMIT_ERROR",
            "score": None,
            "vis_times": None,
            "best_times": None,
            "est_hid": None,
            "hv": None,
            "daily_used": None,
            "cookie_expires_at": session_meta.get("cookie_expires_at"),
            "error_message": (
                str(exc)
                if isinstance(exc, EdgeError)
                and exc.code == "EDGE_PROBE_ISOLATION_REJECTED"
                else exc.code
                if isinstance(exc, EdgeError)
                else "SUBMIT_EXECUTOR_ERROR"
            ),
        }
    finally:
        shutil.rmtree(work_root, ignore_errors=True)

    client.request_json(
        "POST",
        f"/api/v1/judge/submissions/{submission_record_id}/report",
        report,
    )


def _state_dir(args: argparse.Namespace) -> Path:
    raw = (
        getattr(args, "state_dir", "")
        or os.environ.get("APEX_EDGE_HOME", "")
        or DEFAULT_STATE_DIR
    )
    return Path(raw).expanduser()


def _worker_slug(args: argparse.Namespace) -> str:
    role = getattr(args, "role", "edge")
    if role == "submitter":
        default_name = (
            f"submitter-{getattr(args, 'kind', 'probe')}-{socket.gethostname()}"
        )
    elif role == "skill-sync":
        default_name = f"skill-sync-{socket.gethostname()}"
    elif role == "coder":
        default_name = f"coder-{socket.gethostname()}"
    else:
        default_name = (
            f"{role}-{socket.gethostname()}-dev{getattr(args, 'device_id', 0)}"
        )
    raw = getattr(args, "name", "") or getattr(args, "label", "") or default_name
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", str(raw).strip()).strip("-")[:64]
    return slug or "apex-edge"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _pid_is_apex_edge(pid: int) -> bool:
    """Verify PID actually belongs to an apex_edge.py process before signaling (guards PID reuse)."""
    if not _pid_alive(pid):
        return False
    proc_cmd = Path(f"/proc/{pid}/cmdline")
    if proc_cmd.is_file():
        try:
            raw = proc_cmd.read_bytes().decode("utf-8", errors="replace")
            return "apex_edge" in raw
        except OSError:
            return False
    try:
        res = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        return res.returncode == 0 and "apex_edge" in (res.stdout or "")
    except (OSError, subprocess.SubprocessError):
        return False


def _stop_pid(pid: int, timeout_s: float = 3.0) -> bool:
    if not _pid_alive(pid):
        return True
    if not _pid_is_apex_edge(pid):
        return True
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return not _pid_alive(pid)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.1)
    if _pid_is_apex_edge(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    return not _pid_alive(pid)


def _spawn_daemon(args: argparse.Namespace) -> int:
    if args.role in {"submitter", "both"}:
        _prepare_submitter(args)
    # Validate hub_url and token BEFORE touching any running old daemon
    hub_url = args.hub_url or os.environ.get("APEX_HUB_URL", "")
    tok = _edge_token(args)
    normalize_origin(hub_url)
    _validate_token(tok)

    base_dir = _state_dir(args)
    pid_dir = base_dir / "pids"
    log_dir = base_dir / "logs"
    pid_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)

    slug = _worker_slug(args)
    pid_file = pid_dir / f"{slug}.json"
    log_file = log_dir / f"{slug}.log"

    if pid_file.exists():
        try:
            old_meta = json.loads(pid_file.read_text(encoding="utf-8"))
            old_pid = int(old_meta.get("pid") or 0)
            if old_pid and _pid_is_apex_edge(old_pid):
                _stop_pid(old_pid, timeout_s=3.0)
        except Exception:
            pass

    child_cmd: list[str] = [
        sys.executable,
        os.path.abspath(__file__),
        "run",
        "--_daemon-child",
        "--role",
        str(args.role),
        "--hub-url",
        str(hub_url),
        "--timeout",
        str(args.timeout),
        "--poll-interval",
        str(args.poll_interval),
        "--mode",
        str(args.mode),
        "--device-id",
        str(args.device_id),
        "--visibility",
        str(args.visibility),
        "--kind",
        str(args.kind),
        "--session",
        str(args.session),
        "--state-dir",
        str(base_dir),
    ]
    if args.name:
        child_cmd.extend(["--name", str(args.name)])
    if args.ssh_host:
        child_cmd.extend(["--ssh-host", str(args.ssh_host)])
    if args.eval_cmd:
        child_cmd.extend(["--eval-cmd", str(args.eval_cmd)])
    if args.label:
        child_cmd.extend(["--label", str(args.label)])
    if args.submit_cmd:
        child_cmd.extend(["--submit-cmd", str(args.submit_cmd)])
    if getattr(args, "no_auto_skill_sync", False):
        child_cmd.append("--no-auto-skill-sync")
    if getattr(args, "skill_dir", None) and args.skill_dir != DEFAULT_CONTEST_KIT_DIR:
        child_cmd.extend(["--skill-dir", str(args.skill_dir)])
    if (
        getattr(args, "skill_sync_interval", None)
        and float(args.skill_sync_interval) != DEFAULT_SKILL_SYNC_INTERVAL_SEC
    ):
        child_cmd.extend(["--skill-sync-interval", str(args.skill_sync_interval)])
    if args.once:
        child_cmd.append("--once")

    if args.role in {"submitter", "both"}:
        _guard_submitter_account_isolation(
            base_dir, kind=str(args.kind), session_path=args.session
        )

    child_env = os.environ.copy()
    # The child has no --token argument. Keep the parent's verified selection.
    if args.role != "both":
        child_env.pop("APEX_JUDGE_TOKEN", None)
    if tok:
        child_env["APEX_HUB_TOKEN"] = tok

    with open(log_file, "a", encoding="utf-8") as log_fh:
        log_fh.write(
            f"\n=== apex-edge daemon start ({datetime.now(UTC).isoformat()}) slug={slug} ===\n"
        )
        log_fh.flush()
        proc = subprocess.Popen(
            child_cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
            env=child_env,
        )

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc is not None:
            if rc == 0 and args.once:
                print(
                    json.dumps(
                        {
                            "event": "daemon_once_completed",
                            "slug": slug,
                            "log_path": str(log_file),
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
                return 0
            tail = ""
            try:
                tail = "\n".join(
                    log_file.read_text(encoding="utf-8", errors="replace").splitlines()[
                        -15:
                    ]
                )
            except Exception:
                pass
            raise EdgeError(
                "DAEMON_EXITED",
                f"Background worker exited immediately (code={rc}). Log ({log_file}):\n{tail}",
            )
        time.sleep(0.15)

    sub_meta = (
        read_session_metadata(args.session)
        if args.role in {"submitter", "both"}
        else {}
    )
    meta = {
        "slug": slug,
        "pid": proc.pid,
        "role": args.role,
        "kind": args.kind if args.role in {"submitter", "both"} else None,
        "name": args.name or args.label or slug,
        "device_id": args.device_id,
        "hub_url": hub_url,
        "log_path": str(log_file),
        "session_path": str(Path(args.session).expanduser().resolve())
        if args.role in {"submitter", "both"}
        else None,
        "account_fingerprint": sub_meta.get("account_fingerprint"),
        "user_id_masked": sub_meta.get("user_id_masked"),
        "started_at": datetime.now(UTC).isoformat(),
    }
    pid_file.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        json.dumps({"event": "daemon_started", **meta}, ensure_ascii=False), flush=True
    )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    pid_dir = _state_dir(args) / "pids"
    items: list[dict[str, Any]] = []
    if pid_dir.exists():
        for pf in sorted(pid_dir.glob("*.json")):
            try:
                meta = json.loads(pf.read_text(encoding="utf-8"))
            except Exception:
                continue
            pid = int(meta.get("pid") or 0)
            alive = _pid_alive(pid)
            items.append({**meta, "running": alive})
    if not items:
        print("当前没有后台运行的 apex-edge 节点。")
        return 0
    for it in items:
        state_txt = "运行中" if it["running"] else "已停止"
        print(
            f"[{state_txt}] {it.get('slug')}  pid={it.get('pid')}  role={it.get('role')}  "
            f"dev={it.get('device_id')}  log={it.get('log_path')}"
        )
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    pid_dir = _state_dir(args) / "pids"
    target = (getattr(args, "target", "") or "all").strip()
    if not pid_dir.exists():
        print("没有运行中的后台节点。")
        return 0
    stopped = 0
    for pf in sorted(pid_dir.glob("*.json")):
        try:
            meta = json.loads(pf.read_text(encoding="utf-8"))
        except Exception:
            continue
        slug = str(meta.get("slug") or pf.stem)
        if (
            target not in {"", "all"}
            and slug != target
            and str(meta.get("name") or "") != target
        ):
            continue
        pid = int(meta.get("pid") or 0)
        if pid and _pid_alive(pid):
            _stop_pid(pid)
            print(f"已停止 {slug} (pid={pid})")
            stopped += 1
        try:
            pf.unlink(missing_ok=True)
        except OSError:
            pass
    if stopped == 0:
        print(f"未找到运行中的目标节点：{target}")
    return 0


def cmd_logs(args: argparse.Namespace) -> int:
    log_dir = _state_dir(args) / "logs"
    target = (getattr(args, "target", "") or "").strip()
    lines = max(1, int(getattr(args, "lines", 40) or 40))
    if not log_dir.exists():
        print("暂无日志。")
        return 0
    files = sorted(log_dir.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    if target:
        files = [p for p in files if p.stem == target]
    if not files:
        print(f"未找到日志文件：{target or '(全部)'}")
        return 0
    chosen = files[0]
    content = chosen.read_text(encoding="utf-8", errors="replace").splitlines()
    print(f"=== {chosen} (last {min(lines, len(content))} lines) ===")
    for ln in content[-lines:]:
        print(ln)
    return 0


def run_edge_loop(args: argparse.Namespace) -> int:
    if getattr(args, "check_enrollment", False):
        if args.role != "submitter" or args.daemon or args.once:
            raise EdgeError(
                "INVALID_CHECK_MODE",
                "--check-enrollment 仅用于前台 submitter，不能与 --daemon 或 --once 混用",
            )
        client = _prepare_submitter(args)
        print(
            json.dumps(
                {
                    "event": "judge_enrollment_ready",
                    "kind": args.kind,
                    "label": args.label,
                    "mode": "short_lived" if client._local_probe else "dedicated",
                }
            )
        )
        return 0
    if getattr(args, "daemon", False) and not getattr(args, "daemon_child", False):
        return _spawn_daemon(args)
    judge_client = (
        _prepare_submitter(args) if args.role in {"submitter", "both"} else None
    )

    hub_url = args.hub_url or os.environ.get("APEX_HUB_URL", "")
    token = _edge_token(args)
    client = EdgeHubClient(hub_url, token, timeout=args.timeout)
    # Strip Hub bearer token from process environment so candidate build/bench subprocesses never inherit it
    os.environ.pop("APEX_HUB_TOKEN", None)
    os.environ.pop("APEX_JUDGE_TOKEN", None)

    if args.role == "coder":
        agent_cmd = getattr(args, "agent_cmd", None) or ""
        if not agent_cmd.strip():
            raise EdgeError("MISSING_AGENT_CMD", "--role coder requires --agent-cmd")
        from clients.apex_coder_worker import run_coder_loop

        run_coder_loop(
            client,
            agent_cmd,
            op_slug=getattr(args, "op_slug", None),
            agent_id=_worker_slug(args),
            max_rounds=1 if args.once else int(getattr(args, "max_rounds", 0) or 0),
            idle_sleep=max(1.0, float(getattr(args, "poll_interval", 15.0) or 15.0)),
        )
        return 0

    want_npu = args.role in {"npu", "both"}
    want_submitter = args.role in {"submitter", "both"}
    probe_adapters_path = getattr(args, "probe_adapters", None) or ""
    want_probe = args.role == "probe" or bool(str(probe_adapters_path).strip())
    probe_adapters: dict[tuple[str, str], list[str] | dict] = {}
    if want_probe:
        if not str(probe_adapters_path).strip():
            raise EdgeError(
                "MISSING_PROBE_ADAPTERS",
                "--role probe requires --probe-adapters <adapters.json>",
            )
        from clients.apex_probe_runner import read_adapters as _read_probe_adapters

        probe_adapters = _read_probe_adapters(
            Path(str(probe_adapters_path)).expanduser().resolve()
        )
    want_skill_sync = (
        args.role != "submitter" and not getattr(args, "no_auto_skill_sync", False)
    ) or (args.role == "skill-sync")
    skill_dir = (
        Path(
            getattr(args, "skill_dir", DEFAULT_CONTEST_KIT_DIR)
            or DEFAULT_CONTEST_KIT_DIR
        )
        .expanduser()
        .resolve()
    )
    skill_sync_interval = max(
        30.0,
        float(
            getattr(args, "skill_sync_interval", DEFAULT_SKILL_SYNC_INTERVAL_SEC)
            or DEFAULT_SKILL_SYNC_INTERVAL_SEC
        ),
    )

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)
    if getattr(args, "daemon_child", False) and hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)

    node_id: str | None = None
    env_info: dict[str, Any] = {}
    node_name = ""
    state_dir_path = _state_dir(args)
    last_cleanup_info: dict[str, Any] | None = None

    def _refresh_health() -> dict[str, Any]:
        health = collect_npu_health(
            args.device_id,
            str(env_info.get("mode") or args.mode),
            args.ssh_host,
            state_dir=state_dir_path,
        )
        env_info["health"] = health
        if last_cleanup_info is not None:
            env_info["last_cleanup"] = last_cleanup_info
        return health

    def _register_npu() -> str:
        nonlocal env_info, node_name
        env_info = probe_npu_env(args.mode, args.device_id, args.ssh_host)
        if args.ssh_host:
            env_info["ssh_host"] = args.ssh_host
        _refresh_health()
        node_name = args.name or f"{env_info['hostname']}-dev{env_info['device_id']}"
        reg_payload = {
            "name": node_name,
            "mode": str(env_info.get("mode") or args.mode),
            "device_id": int(env_info.get("device_id", args.device_id)),
            "soc_info": env_info,
            "visibility": args.visibility,
        }
        reg_resp = client.request_json(
            "POST", "/api/v1/compute/nodes/register", reg_payload
        )
        nid = str(reg_resp.get("node_id") or reg_resp.get("id") or "")
        if not nid:
            raise EdgeError("REGISTER_FAILED", "Hub did not return node_id")
        print(
            json.dumps(
                {
                    "event": "npu_registered",
                    "node_id": nid,
                    "name": node_name,
                    **env_info,
                }
            ),
            flush=True,
        )
        return nid

    submitter_id: str | None = None
    session_path = Path(args.session).expanduser()

    def _register_submitter() -> str:
        _, meta = _judge_identity(
            judge_client,
            args.kind,
            session_path,
            label=args.label,
            state_dir=state_dir_path,
        )
        label = args.label
        sub_reg_payload = {
            "kind": args.kind,
            "label": label,
            "cookie_expires_at": meta.get("cookie_expires_at"),
            "daily_used": 0,
            "daily_limit": 50,
        }
        sub_resp = judge_client.request_json(
            "POST", "/api/v1/judge/submitters/register", sub_reg_payload
        )
        sid = str(sub_resp.get("submitter_id") or sub_resp.get("id") or "")
        if not sid:
            raise EdgeError("REGISTER_FAILED", "Hub did not return submitter_id")
        print(
            json.dumps(
                {
                    "event": "submitter_registered",
                    "submitter_id": sid,
                    "kind": args.kind,
                    "label": label,
                    "cookie_expires_at": meta.get("cookie_expires_at"),
                }
            ),
            flush=True,
        )
        return sid

    def _register_with_retry(fn, role_label: str) -> str:
        backoff = 2.0
        while not _STOP_REQUESTED:
            try:
                return fn()
            except EdgeError as exc:
                if exc.status_code in {401, 403} or args.once:
                    raise
                print(
                    f"[warn] {role_label} register failed ({exc}); retrying in {backoff:.0f}s",
                    file=sys.stderr,
                    flush=True,
                )
                time.sleep(backoff)
                backoff = min(backoff * 2.0, 15.0)
        raise EdgeError("STOPPED", "Interrupted before registration completed")

    if want_npu:
        node_id = _register_with_retry(_register_npu, "npu")
    if want_submitter:
        submitter_id = _register_with_retry(_register_submitter, "submitter")

    last_npu_heartbeat = 0.0
    last_submitter_heartbeat = 0.0
    last_auto_gc = 0.0
    last_skill_sync = 0.0
    heartbeat_interval = max(10.0, float(args.poll_interval) * 3.0)

    def _run_skill_auto_sync(startup: bool = False) -> None:
        nonlocal last_skill_sync
        try:
            res = ensure_contest_kit_synced(client, skill_dir, force=False)
            last_skill_sync = time.monotonic()
            status = res.get("status")
            if startup or status in {"installed", "updated"}:
                print(
                    json.dumps({"event": "contest_kit_auto_synced", **res}),
                    flush=True,
                )
        except Exception as exc:
            last_skill_sync = time.monotonic()
            print(
                f"[warn] contest-kit auto-sync skipped: {exc}",
                file=sys.stderr,
                flush=True,
            )

    if want_skill_sync:
        _run_skill_auto_sync(startup=True)

    while not _STOP_REQUESTED:
        now = time.monotonic()
        did_work = False

        if want_skill_sync and (now - last_skill_sync >= skill_sync_interval):
            _run_skill_auto_sync(startup=False)

        if want_npu:
            if not node_id:
                try:
                    node_id = _register_npu()
                    last_npu_heartbeat = now
                except EdgeError as exc:
                    if exc.status_code in {401, 403}:
                        raise
                    print(
                        f"[warn] npu re-register failed: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )
            if node_id and now - last_npu_heartbeat >= heartbeat_interval:
                try:
                    health = _refresh_health()
                    disk_pct = float(health.get("disk_pct") or 0.0)
                    gc_due = (now - last_auto_gc >= 600.0) or (
                        disk_pct >= 85.0 and now - last_auto_gc >= 120.0
                    )
                    if gc_due and str(env_info.get("mode") or args.mode) != "ssh":
                        last_cleanup_info = sweep_node_garbage(
                            aggressive=(disk_pct >= 85.0),
                            state_dir=state_dir_path,
                        )
                        last_auto_gc = now
                        _refresh_health()
                    hb_resp = client.request_json(
                        "POST",
                        f"/api/v1/compute/nodes/{node_id}/heartbeat",
                        {"soc_info": env_info},
                    )
                    last_npu_heartbeat = now
                    if (
                        hb_resp.get("cleanup_requested")
                        and str(env_info.get("mode") or args.mode) != "ssh"
                    ):
                        last_cleanup_info = sweep_node_garbage(
                            aggressive=True,
                            state_dir=state_dir_path,
                        )
                        last_auto_gc = now
                        _refresh_health()
                        client.request_json(
                            "POST",
                            f"/api/v1/compute/nodes/{node_id}/heartbeat",
                            {"soc_info": env_info},
                        )
                        print(
                            json.dumps(
                                {"event": "garbage_cleaned", **last_cleanup_info}
                            ),
                            flush=True,
                        )
                except EdgeError as exc:
                    if exc.status_code in {401, 403}:
                        raise
                    if exc.status_code == 404:
                        print(
                            "[warn] npu node disappeared on hub (404), will re-register",
                            file=sys.stderr,
                            flush=True,
                        )
                        node_id = None
                    else:
                        print(
                            f"[warn] heartbeat failed: {exc}",
                            file=sys.stderr,
                            flush=True,
                        )

            if node_id:
                try:
                    poll_resp = client.request_json(
                        "POST",
                        f"/api/v1/compute/nodes/{node_id}/poll-job",
                        {},
                    )
                    job = (
                        poll_resp.get("job")
                        if isinstance(poll_resp.get("job"), dict)
                        else (
                            poll_resp
                            if poll_resp.get("id") or poll_resp.get("job_id")
                            else None
                        )
                    )
                    if job:
                        did_work = True
                        cur_nid = node_id

                        def _npu_keepalive() -> None:
                            _refresh_health()
                            client.request_json(
                                "POST",
                                f"/api/v1/compute/nodes/{cur_nid}/heartbeat",
                                {"soc_info": env_info},
                            )

                        with _HeartbeatKeepalive(_npu_keepalive, interval_s=20.0):
                            _execute_npu_job(
                                client,
                                job,
                                device_id=args.device_id,
                                env_info=env_info,
                                eval_cmd=args.eval_cmd,
                                mode=str(env_info.get("mode") or args.mode),
                                ssh_host=args.ssh_host,
                                state_dir=state_dir_path,
                                node_id=cur_nid,
                            )
                        last_npu_heartbeat = time.monotonic()
                except EdgeError as exc:
                    if exc.status_code in {401, 403}:
                        raise
                    if exc.status_code == 404:
                        print(
                            "[warn] npu poll returned 404, will re-register",
                            file=sys.stderr,
                            flush=True,
                        )
                        node_id = None
                    else:
                        print(
                            f"[warn] npu poll failed: {exc}",
                            file=sys.stderr,
                            flush=True,
                        )

        if want_probe and probe_adapters:
            try:
                from clients.apex_probe_runner import run_one as _run_one_probe

                probe_timeout = max(
                    10.0,
                    min(float(getattr(args, "probe_timeout", 600.0) or 600.0), 1200.0),
                )
                if _run_one_probe(client, probe_adapters, timeout=probe_timeout):
                    did_work = True
            except EdgeError as exc:
                if exc.status_code in {401, 403}:
                    raise
                print(
                    f"[warn] probe runner cycle failed: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
            except (KeyError, TypeError, ValueError, OSError) as exc:
                print(
                    f"[warn] probe runner payload/adapter error: {exc}",
                    file=sys.stderr,
                    flush=True,
                )

        if want_submitter:
            if not submitter_id:
                try:
                    submitter_id = _register_submitter()
                    last_submitter_heartbeat = now
                except EdgeError as exc:
                    if exc.status_code in {401, 403}:
                        raise
                    print(
                        f"[warn] submitter re-register failed: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )
            if submitter_id and now - last_submitter_heartbeat >= heartbeat_interval:
                try:
                    meta = read_session_metadata(session_path)
                    judge_client.request_json(
                        "POST",
                        f"/api/v1/judge/submitters/{submitter_id}/heartbeat",
                        {"cookie_expires_at": meta.get("cookie_expires_at")},
                    )
                    last_submitter_heartbeat = now
                except EdgeError as exc:
                    if exc.status_code in {401, 403}:
                        raise
                    if exc.status_code == 404:
                        print(
                            "[warn] submitter disappeared on hub (404), will re-register",
                            file=sys.stderr,
                            flush=True,
                        )
                        submitter_id = None
                    else:
                        print(
                            f"[warn] submitter heartbeat failed: {exc}",
                            file=sys.stderr,
                            flush=True,
                        )

            if submitter_id:
                try:
                    _judge_identity(
                        judge_client,
                        args.kind,
                        session_path,
                        label=args.label,
                        state_dir=state_dir_path,
                    )
                    poll_resp = judge_client.request_json(
                        "POST",
                        f"/api/v1/judge/submitters/{submitter_id}/poll",
                        {"protocol": "judge-v1"},
                        timeout=max(args.timeout, 35.0),
                    )
                    job = (
                        poll_resp.get("job")
                        if isinstance(poll_resp.get("job"), dict)
                        else (
                            poll_resp
                            if poll_resp.get("submission_row_id")
                            or poll_resp.get("id")
                            or poll_resp.get("submission_record_id")
                            else None
                        )
                    )
                    if job:
                        did_work = True
                        cur_sid = submitter_id

                        def _sub_keepalive() -> None:
                            meta = read_session_metadata(session_path)
                            judge_client.request_json(
                                "POST",
                                f"/api/v1/judge/submitters/{cur_sid}/heartbeat",
                                {"cookie_expires_at": meta.get("cookie_expires_at")},
                            )

                        with _HeartbeatKeepalive(_sub_keepalive, interval_s=20.0):
                            _execute_judge_job(
                                judge_client,
                                job,
                                state_dir=state_dir_path,
                                kind=args.kind,
                                session_path=session_path,
                                submit_cmd=args.submit_cmd,
                            )
                        last_submitter_heartbeat = time.monotonic()
                except EdgeError as exc:
                    if exc.status_code in {401, 403}:
                        raise
                    if exc.status_code == 404:
                        print(
                            "[warn] submitter poll returned 404, will re-register",
                            file=sys.stderr,
                            flush=True,
                        )
                        submitter_id = None
                    else:
                        print(
                            f"[warn] submitter poll failed: {exc}",
                            file=sys.stderr,
                            flush=True,
                        )

        if args.once:
            break
        if not did_work and not _STOP_REQUESTED:
            time.sleep(max(0.2, float(args.poll_interval)))

    if getattr(args, "daemon_child", False):
        try:
            pid_file = state_dir_path / "pids" / f"{_worker_slug(args)}.json"
            pid_file.unlink(missing_ok=True)
        except OSError:
            pass
    return 0


def verify_ed25519_signature(
    content_bytes: bytes,
    signature_b64: str,
    pubkey_b64: str,
) -> None:
    """Verify detached Ed25519 signature using optional `cryptography` package."""
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError as exc:
        raise EdgeError(
            "CRYPTOGRAPHY_REQUIRED",
            "Install `cryptography` to verify Ed25519 signatures in sync-skill",
        ) from exc

    try:
        sig_bytes = base64.b64decode(signature_b64.strip(), validate=True)
        pub_bytes = base64.b64decode(pubkey_b64.strip(), validate=True)
    except Exception as exc:
        raise EdgeError(
            "INVALID_BASE64", f"Malformed signature or pubkey base64: {exc}"
        ) from exc

    try:
        if len(pub_bytes) == 32:
            pubkey = Ed25519PublicKey.from_public_bytes(pub_bytes)
        else:
            loaded = serialization.load_der_public_key(pub_bytes)
            if not isinstance(loaded, Ed25519PublicKey):
                raise EdgeError("INVALID_PUBKEY", "Public key is not Ed25519")
            pubkey = loaded
    except EdgeError:
        raise
    except Exception as exc:
        raise EdgeError(
            "INVALID_PUBKEY", f"Unable to load Ed25519 public key: {exc}"
        ) from exc

    try:
        pubkey.verify(sig_bytes, content_bytes)
    except InvalidSignature as exc:
        raise EdgeError(
            "SIGNATURE_INVALID", "Ed25519 signature verification failed"
        ) from exc


def _compute_dir_content_sha256(
    target_dir: Path, *, portable_order: bool = False
) -> tuple[str, list[str]]:
    """Compute deterministic content SHA256 matching skill_engine.compute_contest_kit_content_sha256."""
    if not target_dir.is_dir():
        return ("", [])
    root_resolved = target_dir.resolve()
    rels: list[str] = []
    for p in sorted(target_dir.rglob("*")):
        if p.is_symlink() or not p.is_file():
            continue
        try:
            resolved = p.resolve()
            if (
                not str(resolved).startswith(str(root_resolved) + os.sep)
                and resolved != root_resolved
            ):
                continue
            rel = p.relative_to(target_dir)
        except (OSError, ValueError):
            continue
        if any(part.startswith(".") or part == "__pycache__" for part in rel.parts):
            continue
        if p.suffix.lower() in {".pyc", ".pyo"}:
            continue
        rels.append(rel.as_posix())
    if not rels:
        return ("", [])
    if portable_order:
        rels.sort()  # Windows Path order is case-insensitive. Probe manifests sort POSIX strings.
    hasher = hashlib.sha256()
    for rel in rels:
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update((target_dir / rel).read_bytes())
        hasher.update(b"\x00")
    return (hasher.hexdigest(), rels)


def _read_skill_meta(target_dir: Path) -> dict[str, Any]:
    meta_path = target_dir / SKILL_META_FILENAME
    if not meta_path.is_file():
        return {}
    try:
        parsed = json.loads(meta_path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _write_skill_meta(target_dir: Path, payload: dict[str, Any]) -> None:
    meta_path = target_dir / SKILL_META_FILENAME
    tmp_path = target_dir / f"{SKILL_META_FILENAME}.tmp.{os.getpid()}"
    tmp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp_path, meta_path)


def ensure_contest_kit_synced(
    client: EdgeHubClient,
    target_dir: Path,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Auto-install contest-kit if missing; auto-update in place if Hub version/hash changed; skip if current."""
    target_dir = target_dir.expanduser().resolve()
    skill_md = target_dir / "SKILL.md"
    already_installed = skill_md.is_file() and not skill_md.is_symlink()
    prev_meta = _read_skill_meta(target_dir) if already_installed else {}
    prev_version = str(prev_meta.get("version") or "")
    prev_files = [
        str(f) for f in (prev_meta.get("files") or []) if isinstance(f, str) and f
    ]

    manifest: dict[str, Any] = {}
    try:
        manifest = client.request_json("GET", "/api/v1/skills/contest-kit/manifest")
    except EdgeError as exc:
        if exc.status_code != 404:
            raise
        manifest = {}

    remote_version = str(manifest.get("version") or "")
    remote_sha256 = str(manifest.get("sha256") or "").strip().lower()
    remote_zip_sha256 = str(manifest.get("zip_sha256") or "").strip().lower()

    if already_installed and not force and remote_sha256:
        local_sha256, local_files = _compute_dir_content_sha256(target_dir)
        if local_sha256 == remote_sha256:
            if (
                prev_meta.get("sha256") != remote_sha256
                or prev_meta.get("version") != remote_version
            ):
                _write_skill_meta(
                    target_dir,
                    {
                        "name": str(manifest.get("name") or "ascendc-op-contest-kit"),
                        "version": remote_version,
                        "sha256": remote_sha256,
                        "zip_sha256": remote_zip_sha256,
                        "files": local_files,
                        "synced_at": datetime.now(UTC).isoformat(),
                    },
                )
            return {
                "status": "up_to_date",
                "bundle": "contest-kit",
                "target": str(target_dir),
                "version": remote_version or prev_version or "unknown",
                "sha256": local_sha256,
                "file_count": len(local_files),
                "downloaded": False,
            }

    raw, headers = client.request_bytes(
        "GET",
        "/api/v1/skills/contest-kit.zip",
        accept="application/zip",
    )
    headers_lower = {k.lower(): v for k, v in headers.items()}
    version = headers_lower.get("x-skill-version") or remote_version or "unknown"
    actual_zip_sha256 = hashlib.sha256(raw).hexdigest()
    expected_zip_sha256 = (
        (headers_lower.get("x-skill-zip-sha256") or remote_zip_sha256 or "")
        .strip()
        .lower()
    )
    if expected_zip_sha256 and actual_zip_sha256 != expected_zip_sha256:
        raise EdgeError(
            "ZIP_SHA256_MISMATCH",
            "Downloaded contest-kit.zip SHA256 does not match manifest",
        )

    target_dir.mkdir(parents=True, exist_ok=True)
    extracted: list[str] = []
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            # Reject symlinks inside ZIP (Unix mode 0o120000)
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise EdgeError(
                    "UNSAFE_ZIP_SYMLINK", f"Refusing symlink in ZIP: {info.filename}"
                )
            parts = Path(info.filename).parts
            if not parts or parts[0].startswith("/") or ".." in parts:
                raise EdgeError(
                    "UNSAFE_ZIP_PATH", f"Unsafe path in ZIP: {info.filename}"
                )
            rel_parts = parts[1:] if parts[0] == "ascendc-op-contest-kit" else parts
            if not rel_parts or any(p.startswith(".") for p in rel_parts):
                continue
            dest = (target_dir / Path(*rel_parts)).resolve()
            if (
                not str(dest).startswith(str(target_dir) + os.sep)
                and dest != target_dir
            ):
                raise EdgeError(
                    "UNSAFE_ZIP_ESCAPE", f"Path escapes target: {info.filename}"
                )
            dest.parent.mkdir(parents=True, exist_ok=True)
            data = zf.read(info)
            tmp_dest = dest.parent / f".{dest.name}.tmp.{os.getpid()}"
            tmp_dest.write_bytes(data)
            if rel_parts[0] == "scripts" and dest.suffix in {".py", ".sh"}:
                os.chmod(tmp_dest, 0o755)
            os.replace(tmp_dest, dest)
            extracted.append("/".join(rel_parts))

    # Remove previously Hub-managed files that were removed in the newer release
    extracted_set = set(extracted)
    removed: list[str] = []
    for old_rel in prev_files:
        if old_rel in extracted_set:
            continue
        old_path = (target_dir / old_rel).resolve()
        if str(old_path).startswith(str(target_dir) + os.sep) and old_path.is_file():
            try:
                old_path.unlink()
                removed.append(old_rel)
            except OSError:
                pass

    actual_content_sha256, _ = _compute_dir_content_sha256(target_dir)
    _write_skill_meta(
        target_dir,
        {
            "name": str(manifest.get("name") or "ascendc-op-contest-kit"),
            "version": version,
            "sha256": actual_content_sha256,
            "zip_sha256": actual_zip_sha256,
            "files": sorted(extracted),
            "synced_at": datetime.now(UTC).isoformat(),
        },
    )
    return {
        "status": "installed" if not already_installed else "updated",
        "bundle": "contest-kit",
        "target": str(target_dir),
        "version": version,
        **(
            {"previous_version": prev_version}
            if prev_version and already_installed
            else {}
        ),
        "file_count": len(extracted),
        **({"removed_files": removed} if removed else {}),
        "sha256": actual_content_sha256,
        "zip_sha256": actual_zip_sha256,
        "downloaded": True,
    }


def _probe_manifest(client: EdgeHubClient, pubkey_b64: str) -> dict[str, Any]:
    manifest = client.request_json("GET", "/api/v1/skills/probe/manifest")
    if not isinstance(manifest, dict):
        raise EdgeError("INVALID_PROBE_MANIFEST", "Expected a probe manifest")
    if pubkey_b64:
        signed = {
            k: v
            for k, v in manifest.items()
            if k not in ("signature_ed25519", "key_id")
        }
        sig = manifest.get("signature_ed25519")
        if not isinstance(sig, str) or not sig:
            raise EdgeError("SIGNATURE_MISSING", "Missing probe manifest signature")
        verify_ed25519_signature(
            json.dumps(signed, sort_keys=True, separators=(",", ":")).encode(),
            sig,
            pubkey_b64,
        )
    files = manifest.get("file_sha256")
    if (
        manifest.get("name") != PROBE_NAME
        or not isinstance(files, dict)
        or not re.fullmatch(r"\d+\.\d+\.\d+", str(manifest.get("version", "")))
        or "SKILL.md" not in files
        or len(files) > 256
        or sorted(files) != manifest.get("files")
        or len(files) != manifest.get("file_count")
        or not all(
            isinstance(h, str) and re.fullmatch("[a-f0-9]{64}", h)
            for h in [
                *files.values(),
                manifest.get("sha256"),
                manifest.get("zip_sha256"),
            ]
        )
    ):
        raise EdgeError("INVALID_PROBE_MANIFEST", "Invalid probe package metadata")
    if (
        manifest.get("min_protocol") != 1
        or not re.fullmatch(
            r"[0-9]{1,3}\.[0-9]{1,3}", str(manifest.get("min_python", ""))
        )
        or tuple(map(int, str(manifest["min_python"]).split(".")))
        > sys.version_info[:2]
        or manifest.get("required_capabilities") != ["probe-bundle-v1"]
        or manifest.get("handoff_protocol") != "1"
    ):
        raise EdgeError(
            "UNSUPPORTED_PROBE_PROTOCOL",
            "Upgrade Edge before installing this probe package",
        )
    if len({rel.lower() for rel in files}) != len(files):
        raise EdgeError("UNSAFE_ZIP_PATH", "Duplicate probe file")
    for rel in files:
        if not all(
            re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", part)
            and not part.endswith(".")
            and not re.fullmatch(
                r"(?i:con|prn|aux|nul|com[1-9]|lpt[1-9])", part.split(".")[0]
            )
            for part in rel.split("/")
        ):
            raise EdgeError("UNSAFE_ZIP_PATH", "Invalid probe file path")
    return manifest


def _stage_probe(raw: bytes, manifest: dict[str, Any], stage: Path) -> None:
    if hashlib.sha256(raw).hexdigest() != manifest["zip_sha256"]:
        raise EdgeError(
            "ZIP_SHA256_MISMATCH", "Probe ZIP does not match the requested release"
        )
    files = manifest["file_sha256"]
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        members = zf.infolist()
        if (
            sorted(m.filename for m in members)
            != [f"{PROBE_NAME}/{rel}" for rel in sorted(files)]
            or sum(m.file_size for m in members) > 16 * 1024 * 1024
        ):
            raise EdgeError("INVALID_PROBE_ARCHIVE", "Unexpected entries or size")
        for member in members:
            if ((member.external_attr >> 16) & 0o170000) not in (0, 0o100000):
                raise EdgeError("UNSAFE_ZIP_PATH", "Expected regular files")
            rel = member.filename.split("/", 1)[1]
            data = zf.read(member)
            if hashlib.sha256(data).hexdigest() != files[rel]:
                raise EdgeError("FILE_SHA256_MISMATCH", "Invalid probe file digest")
            dest = stage / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
    if _compute_dir_content_sha256(stage, portable_order=True)[0] != manifest["sha256"]:
        raise EdgeError("CONTENT_SHA256_MISMATCH", "Invalid probe content digest")
    _write_skill_meta(stage, dict(manifest, synced_at=datetime.now(UTC).isoformat()))


def _probe_install_state(target: Path) -> dict[str, Any]:
    if target.is_symlink() or (target.exists() and not target.is_dir()):
        raise EdgeError("INVALID_SKILL_TARGET", "Use a dedicated probe directory")
    if not target.is_dir() or not any(target.iterdir()):
        return {}
    meta = _read_skill_meta(target)
    digest, files = _compute_dir_content_sha256(target, portable_order=True)
    if (
        meta.get("name") != PROBE_NAME
        or meta.get("sha256") != digest
        or meta.get("files") != sorted(files)
        or any(
            p.is_symlink()
            or (
                p.is_file()
                and p.relative_to(target).as_posix()
                not in {*files, SKILL_META_FILENAME}
                and not (
                    "__pycache__" in p.relative_to(target).parts
                    and p.suffix in {".pyc", ".pyo"}
                )
            )
            for p in target.rglob("*")
        )
    ):
        raise EdgeError(
            "UNMANAGED_SKILL_TARGET",
            "Local changes detected. Use a separate target",
        )
    return meta


def ensure_probe_synced(
    client: EdgeHubClient,
    target_dir: Path,
    *,
    pubkey_b64: str = "",
    force: bool = False,
) -> dict[str, Any]:
    """Prepare a full sibling tree before replacing a managed installation."""
    manifest = _probe_manifest(client, pubkey_b64)
    target = target_dir.expanduser().absolute()
    meta = _probe_install_state(target)
    installed = bool(meta)
    result = dict(
        bundle="probe",
        target=str(target),
        version=manifest["version"],
        sha256=manifest["sha256"],
        file_count=manifest["file_count"],
        signature_verified=bool(pubkey_b64),
    )
    if installed:
        if (
            not force
            and meta["sha256"] == manifest["sha256"]
            and meta.get("file_sha256") == manifest["file_sha256"]
            and meta.get("version") == manifest["version"]
        ):
            return dict(result, status="up_to_date", downloaded=False)
    raw, _ = client.request_bytes(
        "GET", "/api/v1/skills/probe.zip", accept="application/zip"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".probe-stage-", dir=target.parent) as tmp:
        stage = Path(tmp) / "new"
        stage.mkdir()
        try:
            _stage_probe(raw, manifest, stage)
        except zipfile.BadZipFile as exc:
            raise EdgeError("INVALID_PROBE_ARCHIVE", "Invalid probe ZIP") from exc
        # Keep the prior installation outside the cleanup tree until the switch succeeds.
        backup = Path(tmp + ".previous")
        if target.exists():
            os.replace(target, backup)
        try:
            # A concurrent edit or sync during the download must survive.
            previous = _probe_install_state(backup) if backup.exists() else {}
            if previous != meta:
                raise EdgeError(
                    "SKILL_CHANGED", "Probe installation changed during sync"
                )
            os.replace(stage, target)
        except BaseException:
            if backup.exists() and not target.exists():
                os.replace(backup, target)
            raise
        if backup.exists():
            os.replace(backup, Path(tmp) / "old")
    return dict(result, status="updated" if installed else "installed", downloaded=True)


def sync_skill(args: argparse.Namespace) -> int:
    """Fetch the selected skill bundle."""
    hub_url = args.hub_url or os.environ.get("APEX_HUB_URL", "")
    token = args.token or os.environ.get("APEX_HUB_TOKEN", "")
    pubkey_b64 = args.pubkey_b64 or os.environ.get("APEX_SKILL_PUBKEY_B64") or ""
    bundle = str(getattr(args, "bundle", "core") or "core").strip().lower()

    client = EdgeHubClient(hub_url, token, timeout=args.timeout)
    if bundle == "probe":
        result = ensure_probe_synced(
            client,
            Path(
                DEFAULT_PROBE_DIR
                if args.target == DEFAULT_SKILL_TARGET
                else args.target
            ),
            pubkey_b64=pubkey_b64,
            force=not bool(getattr(args, "if_needed", False)),
        )
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return 0
    if bundle == "contest-kit":
        target_dir = (
            Path(
                args.target
                if args.target != DEFAULT_SKILL_TARGET
                else DEFAULT_CONTEST_KIT_DIR
            )
            .expanduser()
            .resolve()
        )
        result = ensure_contest_kit_synced(
            client,
            target_dir,
            force=not bool(getattr(args, "if_needed", False)),
        )
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return 0

    raw, headers = client.request_bytes(
        "GET",
        "/api/v1/skills/core.md",
        accept="application/json, text/markdown, text/plain",
    )

    content_bytes: bytes
    headers_lower = {k.lower(): v for k, v in headers.items()}
    version: str = headers_lower.get("x-skill-version", "unknown")
    signature_b64: str = (
        headers_lower.get("x-skill-signature")
        or headers_lower.get("x-skill-signature-ed25519")
        or ""
    )

    content_type = headers_lower.get("content-type", "").lower()
    if "application/json" in content_type or raw.lstrip().startswith(b"{"):
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict) or not isinstance(parsed.get("content"), str):
            raise EdgeError(
                "INVALID_SKILL_PAYLOAD", "Expected JSON with string `content`"
            )
        content_bytes = parsed["content"].encode("utf-8")
        version = str(parsed.get("version") or version)
        signature_b64 = str(
            parsed.get("signature_ed25519") or parsed.get("signature") or signature_b64
        )
    else:
        content_bytes = raw

    if pubkey_b64:
        if not signature_b64:
            raise EdgeError(
                "SIGNATURE_MISSING",
                "Public key configured but Hub response did not include signature_ed25519",
            )
        verify_ed25519_signature(content_bytes, signature_b64, pubkey_b64)

    target = Path(args.target).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(target.parent),
            prefix=f".{target.name}.tmp.",
            delete=False,
        ) as tmp_fh:
            tmp_fh.write(content_bytes)
            tmp_fh.flush()
            os.fsync(tmp_fh.fileno())
            tmp_path = Path(tmp_fh.name)
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise

    print(
        json.dumps(
            {
                "status": "synced",
                "target": str(target),
                "version": version,
                "verified": bool(pubkey_b64),
                "sha256": hashlib.sha256(content_bytes).hexdigest(),
            }
        ),
        flush=True,
    )
    return 0


def report_local(args: argparse.Namespace) -> int:
    """Manual fallback: post a local structured judge result JSON to Hub."""
    hub_url = args.hub_url or os.environ.get("APEX_HUB_URL", "")
    token = args.token or os.environ.get("APEX_HUB_TOKEN", "")
    run_id = str(UUID(args.run_id))

    result_path = Path(args.result_json).expanduser()
    raw = json.loads(result_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise EdgeError(
            "INVALID_RESULT_JSON", "Result JSON file must contain a JSON object"
        )

    payload = _strip_secret_fields(dict(raw))
    if (
        payload.get("kind", args.kind) != args.kind
        or payload.get("run_id", run_id) != run_id
        or (args.kind == "main" and not payload.get("submission_row_id"))
    ):
        raise EdgeError(
            "LOCAL_PURPOSE_MISMATCH", "Require original dispatch and matching purpose"
        )
    payload["run_id"] = run_id
    payload["kind"] = args.kind

    client = EdgeHubClient(hub_url, token, timeout=args.timeout)
    resp = client.request_json("POST", "/api/v1/judge/report-local", payload)
    print(
        json.dumps({"status": "reported", "run_id": run_id, "response": resp}),
        flush=True,
    )
    return 0


def _summarize_direct_logs(log_dir: Path, prefix: str) -> dict[str, Any]:
    """Parse local SSH benchmark/accuracy logs (e.g. tmp_opt11b_*.log) into a compact Hub probe payload."""
    pattern = f"{prefix}*.log" if prefix else "*.log"
    files = sorted(log_dir.glob(pattern))
    suite_stats: list[str] = []
    cases_total = 0
    nan_total = 0
    median_us_all: list[float] = []
    for f in files[:20]:
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        c_cnt = 0
        c_nan = 0
        for ln in text.splitlines():
            if ln.startswith("RESULT "):
                c_cnt += 1
                m_nan = re.search(r"\bnan=(\d+)", ln)
                m_anan = re.search(r"\balphanan=(\d+)", ln)
                m_dev = re.search(r"\bdev_us=([\d.]+)", ln)
                if m_nan and int(m_nan.group(1)) > 0:
                    c_nan += int(m_nan.group(1))
                if m_anan and int(m_anan.group(1)) > 0:
                    c_nan += int(m_anan.group(1))
                if m_dev:
                    try:
                        median_us_all.append(float(m_dev.group(1)))
                    except ValueError:
                        pass
        if c_cnt > 0:
            cases_total += c_cnt
            nan_total += c_nan
            label = f.stem
            if prefix and label.startswith(prefix):
                label = label[len(prefix) :].lstrip("_-") or f.stem
            suite_stats.append(
                f"{label}:{c_cnt}例" + (f"(nan={c_nan})" if c_nan else "(0nan)")
            )

    return {
        "files_scanned": len(files),
        "cases_total": cases_total,
        "nan_total": nan_total,
        "suites": suite_stats,
        "dev_us_samples": len(median_us_all),
        "dev_us_median": (
            round(sorted(median_us_all)[len(median_us_all) // 2], 3)
            if median_us_all
            else None
        ),
    }


def report_direct(args: argparse.Namespace) -> int:
    """Fallback reporter for direct SSH runs (no Hub run_id required): posts summary to /api/v1/probes/complete."""
    hub_url = args.hub_url or os.environ.get("APEX_HUB_URL", "")
    token = args.token or os.environ.get("APEX_HUB_TOKEN", "")
    op_slug = str(args.op_slug).strip()
    target_sig = str(args.signature).strip()

    raw_metrics: dict[str, Any] = {}
    conclusion = str(args.conclusion or "").strip()
    status = str(args.status or "completed").strip()
    if args.log_dir:
        log_dir = Path(args.log_dir).expanduser()
        if not log_dir.is_dir():
            raise EdgeError("LOG_DIR_MISSING", f"Log dir not found: {log_dir}")
        parsed = _summarize_direct_logs(log_dir, str(args.prefix or "").strip())
        raw_metrics.update(parsed)
        if parsed["nan_total"] > 0 and args.status == "auto":
            status = "failed"
        elif args.status == "auto":
            status = "completed"
        if not conclusion:
            suites_txt = (
                "、".join(parsed["suites"][:8])
                or f"扫描 {parsed['files_scanned']} 个日志"
            )
            med_txt = (
                f"，dev_us 中位 {parsed['dev_us_median']} µs"
                if parsed.get("dev_us_median") is not None
                else ""
            )
            conclusion = (
                f"直跑自动回传 {target_sig}：共 {parsed['cases_total']} 例，nan={parsed['nan_total']}"
                f"{med_txt}（{suites_txt}）"
            )
    elif status == "auto":
        status = "completed"

    if not conclusion:
        conclusion = f"直跑自动回传 {op_slug} · {target_sig}（{status}）"

    payload: dict[str, Any] = {
        "op_slug": op_slug,
        "probe_kind": args.probe_kind,
        "target_signature": target_sig,
        "hypothesis": (args.hypothesis or f"SSH 直跑自动上报：{target_sig}")[:360],
        "status": status,
        "score": args.score,
        "conclusion": conclusion[:580],
        "raw_metrics": raw_metrics,
    }
    client = EdgeHubClient(hub_url, token, timeout=args.timeout)
    if getattr(args, "probe_id", None):
        payload["probe_id"] = args.probe_id
    resp = client.request_json("POST", "/api/v1/probes/complete", payload)
    print(
        json.dumps(
            {
                "status": "direct_reported",
                "op_slug": op_slug,
                "target_signature": target_sig,
                "probe_id": (resp.get("probe") or {}).get("id"),
                "conclusion": conclusion[:200],
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="apex-edge",
        description="Ascend Apex universal edge client (NPU runner, judge submitter, skill sync).",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # run
    p_run = subparsers.add_parser(
        "run", help="Run NPU compute worker and/or CANNJudge submitter."
    )
    p_run.add_argument(
        "--role",
        choices=["npu", "submitter", "both", "skill-sync", "coder", "probe"],
        required=True,
        help="Worker role to execute ('skill-sync' syncs contest-kit; 'coder' runs L3 autonomous loop; 'probe' executes Command Center probe-work).",
    )
    p_run.add_argument(
        "--probe-adapters",
        default=None,
        help="JSON adapter config path for --role probe (or piggybacked onto npu/submitter/both).",
    )
    p_run.add_argument(
        "--probe-timeout",
        type=int,
        default=600,
        help="Per-probe adapter timeout in seconds (10-1200, default 600).",
    )
    p_run.add_argument(
        "--agent-cmd",
        default=None,
        help="Absolute path executable command for --role coder (JSON stdin/stdout adapter).",
    )
    p_run.add_argument(
        "--op-slug",
        default=None,
        help="Optional operator lock for --role coder (STRICT_OP).",
    )
    p_run.add_argument(
        "--max-rounds",
        type=int,
        default=0,
        help="Optional max autonomous rounds for --role coder (0 = continuous).",
    )
    p_run.add_argument(
        "--hub-url",
        "--hub",
        dest="hub_url",
        default="",
        help="Hub base URL (env: APEX_HUB_URL).",
    )
    p_run.add_argument(
        "--token", default="", help="Bearer API token (env: APEX_HUB_TOKEN)."
    )
    p_run.add_argument(
        "--timeout", type=float, default=30.0, help="HTTP timeout in seconds."
    )
    p_run.add_argument(
        "--once", action="store_true", help="Execute a single poll iteration."
    )
    p_run.add_argument(
        "--poll-interval",
        type=float,
        default=3.0,
        help="Idle sleep seconds between polls.",
    )
    p_run.add_argument(
        "--daemon",
        "-d",
        action="store_true",
        help="Run detached in background (survives terminal close / SSH disconnect).",
    )
    p_run.add_argument(
        "--state-dir",
        default=DEFAULT_STATE_DIR,
        help="Directory for daemon PID and log files (default: ~/.apex-edge).",
    )
    p_run.add_argument(
        "--_daemon-child",
        dest="daemon_child",
        action="store_true",
        help=argparse.SUPPRESS,
    )

    # NPU flags
    p_run.add_argument("--name", default="", help="NPU node display name.")
    p_run.add_argument(
        "--mode",
        choices=["local", "ssh", "auto"],
        default="auto",
        help="Ascend probe/execution mode.",
    )
    p_run.add_argument("--ssh-host", default=None, help="SSH host alias or user@host.")
    p_run.add_argument("--device-id", type=int, default=0, help="Ascend NPU device ID.")
    p_run.add_argument(
        "--visibility",
        choices=["team_shared", "personal_only"],
        default="team_shared",
        help="Compute node scheduling visibility.",
    )
    p_run.add_argument(
        "--eval-cmd",
        default=None,
        help="Optional custom evaluator command (overrides default 4-stage pipeline).",
    )

    # Submitter flags
    p_run.add_argument(
        "--check-enrollment",
        action="store_true",
        help="Verify local Judge access only. Do not register, poll or submit.",
    )
    p_run.add_argument(
        "--kind",
        choices=["probe", "main"],
        default="probe",
        help="Judge submitter channel kind.",
    )
    p_run.add_argument("--label", default="", help="Submitter display label.")
    p_run.add_argument(
        "--session",
        "--session-file",
        dest="session",
        default=DEFAULT_SESSION_PATH,
        help="Local CANNJudge session JSON path (never uploaded to Hub).",
    )
    p_run.add_argument(
        "--submit-cmd",
        default=None,
        help="Local command to execute CANNJudge submission (e.g. submit_cannjudge.py wrapper).",
    )

    # Auto skill-sync flags (enabled by default for all run roles)
    p_run.add_argument(
        "--no-auto-skill-sync",
        action="store_true",
        help="Disable automatic contest-kit first-install and periodic update check.",
    )
    p_run.add_argument(
        "--skill-dir",
        default=DEFAULT_CONTEST_KIT_DIR,
        help="Local directory for auto-installed/updated contest-kit skill.",
    )
    p_run.add_argument(
        "--skill-sync-interval",
        type=float,
        default=DEFAULT_SKILL_SYNC_INTERVAL_SEC,
        help="Seconds between lightweight Hub skill manifest update checks (default: 300).",
    )

    # sync-skill
    p_sync = subparsers.add_parser(
        "sync-skill",
        help="Install core, contest kit or probe evidence guide.",
    )
    p_sync.add_argument(
        "--bundle",
        choices=["core", "contest-kit", "probe"],
        default="core",
        help="Sync 'probe' or 'contest-kit' (ZIP), or 'core' (thin SKILL.md).",
    )
    p_sync.add_argument(
        "--if-needed",
        action="store_true",
        help="Auto-install if missing, auto-update only when Hub version/sha256 changed, skip if up-to-date.",
    )
    p_sync.add_argument(
        "--hub-url",
        "--hub",
        dest="hub_url",
        default="",
        help="Hub base URL (env: APEX_HUB_URL).",
    )
    p_sync.add_argument(
        "--token", default="", help="Bearer API token (env: APEX_HUB_TOKEN)."
    )
    p_sync.add_argument(
        "--target",
        default=DEFAULT_SKILL_TARGET,
        help="Target file for core, dedicated directory for ZIP bundles.",
    )
    p_sync.add_argument(
        "--pubkey-b64",
        default="",
        help="Base64 Ed25519 public key for signature verification (env: APEX_SKILL_PUBKEY_B64).",
    )
    p_sync.add_argument(
        "--timeout", type=float, default=30.0, help="HTTP timeout in seconds."
    )

    # report-local
    p_rep = subparsers.add_parser(
        "report-local", help="Manually report a local judge result JSON to Hub."
    )
    p_rep.add_argument(
        "--hub-url",
        "--hub",
        dest="hub_url",
        default="",
        help="Hub base URL (env: APEX_HUB_URL).",
    )
    p_rep.add_argument(
        "--token", default="", help="Bearer API token (env: APEX_HUB_TOKEN)."
    )
    p_rep.add_argument("--run-id", required=True, help="Target optimization run UUID.")
    p_rep.add_argument(
        "--result-json", required=True, help="Path to local result JSON file."
    )
    p_rep.add_argument(
        "--kind",
        choices=["probe", "main"],
        required=True,
        help="Original Judge submission kind.",
    )
    p_rep.add_argument(
        "--timeout", type=float, default=30.0, help="HTTP timeout in seconds."
    )

    # report-direct (fallback for direct SSH runs without Hub run_id)
    p_dir = subparsers.add_parser(
        "report-direct",
        help="Report direct SSH test/log results to Hub probe ledger without a run_id.",
    )
    p_dir.add_argument(
        "--probe-id",
        help="Existing Hub reservation. Unbound imports require maintainer review.",
    )
    p_dir.add_argument("--hub-url", "--hub", dest="hub_url", default="")
    p_dir.add_argument("--token", default="")
    p_dir.add_argument("--op", "--op-slug", dest="op_slug", required=True)
    p_dir.add_argument(
        "--signature", required=True, help="Short unique tag, e.g. ssh:ctc_opt11b."
    )
    p_dir.add_argument(
        "--probe-kind",
        choices=[
            "shape_bisect",
            "cold_scalar",
            "hidden_score",
            "node_noise",
            "ab_verify",
            "custom",
        ],
        default="ab_verify",
    )
    p_dir.add_argument(
        "--log-dir", default="", help="Directory containing *.log RESULT lines."
    )
    p_dir.add_argument(
        "--prefix", default="", help="Optional log filename prefix filter."
    )
    p_dir.add_argument("--hypothesis", default="")
    p_dir.add_argument("--conclusion", default="")
    p_dir.add_argument("--score", type=float, default=None)
    p_dir.add_argument(
        "--status", choices=["auto", "completed", "failed"], default="auto"
    )
    p_dir.add_argument("--timeout", type=float, default=30.0)

    # status / stop / logs
    p_status = subparsers.add_parser(
        "status", help="List background apex-edge workers."
    )
    p_status.add_argument("--state-dir", default=DEFAULT_STATE_DIR)

    p_stop = subparsers.add_parser(
        "stop", help="Stop one or all background apex-edge workers."
    )
    p_stop.add_argument(
        "target", nargs="?", default="all", help="Worker name or 'all'."
    )
    p_stop.add_argument("--state-dir", default=DEFAULT_STATE_DIR)

    p_logs = subparsers.add_parser(
        "logs", help="Show recent logs for a background apex-edge worker."
    )
    p_logs.add_argument("target", nargs="?", default="", help="Worker name (optional).")
    p_logs.add_argument("-n", "--lines", type=int, default=40)
    p_logs.add_argument("--state-dir", default=DEFAULT_STATE_DIR)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            return run_edge_loop(args)
        if args.command == "status":
            return cmd_status(args)
        if args.command == "stop":
            return cmd_stop(args)
        if args.command == "logs":
            return cmd_logs(args)
        if args.command == "sync-skill":
            return sync_skill(args)
        if args.command == "report-local":
            return report_local(args)
        if args.command == "report-direct":
            return report_direct(args)
        parser.error(f"Unknown command: {args.command}")
        return 2
    except (EdgeError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
