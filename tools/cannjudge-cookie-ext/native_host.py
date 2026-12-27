#!/usr/bin/env python3
"""Chrome/Edge Native Messaging host to launch receiver.py on demand.

Reads length-prefixed JSON messages from stdin and responds on stdout:
- {"action": "status"}: reports receiver reachability and returns local Bearer token.
- {"action": "start"}: starts receiver.py detached if not already listening on 127.0.0.1,
  waits briefly for /health, and returns {"ok": true, "port": ..., "token": ...}.

SECURITY INVARIANTS:
- Only spawned by Chrome/Edge for an explicitly allowed extension ID.
- Binds receiver strictly to 127.0.0.1.
- Never prints cookies or session values.
"""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
CONFIG_FILE = Path.home() / ".cannjudge" / ".ext-native-config.json"
DEFAULT_PORT = 18765
DEFAULT_MAIN_PATH = Path.home() / ".cannjudge" / "session.json"
DEFAULT_PROBE_PATH = Path.home() / ".cannjudge" / "probe_session.json"
DEFAULT_TOKEN_FILE = Path.home() / ".cannjudge" / ".ext-receiver.token"
DEFAULT_LOG_FILE = Path.home() / ".cannjudge" / ".ext-receiver.log"


def read_message() -> dict[str, Any] | None:
    raw_len = sys.stdin.buffer.read(4)
    if len(raw_len) < 4:
        return None
    msg_len = struct.unpack("<I", raw_len)[0]
    if msg_len == 0 or msg_len > 1024 * 1024:
        return None
    raw = sys.stdin.buffer.read(msg_len)
    if len(raw) < msg_len:
        return None
    obj = json.loads(raw.decode("utf-8"))
    return obj if isinstance(obj, dict) else {}


def send_message(payload: dict[str, Any]) -> None:
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    sys.stdout.buffer.write(struct.pack("<I", len(encoded)))
    sys.stdout.buffer.write(encoded)
    sys.stdout.buffer.flush()


def load_config() -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "port": DEFAULT_PORT,
        "main_path": str(DEFAULT_MAIN_PATH),
        "probe_path": str(DEFAULT_PROBE_PATH),
        "token_file": str(DEFAULT_TOKEN_FILE),
        "python": sys.executable,
    }
    if CONFIG_FILE.is_file():
        try:
            raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg.update({k: v for k, v in raw.items() if v})
        except (OSError, ValueError):
            pass
    return cfg


def read_token(token_file: Path) -> str:
    if token_file.is_file():
        try:
            return token_file.read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    return ""


def health_ok(port: int) -> bool:
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/health", timeout=1.0
        ) as resp:
            return resp.status == 200
    except (urllib.error.URLError, OSError):
        return False


def start_receiver(cfg: dict[str, Any]) -> tuple[bool, str]:
    port = int(cfg["port"])
    if health_ok(port):
        return True, "already_running"

    receiver_py = HERE / "receiver.py"
    if not receiver_py.is_file():
        return False, f"找不到 receiver.py：{receiver_py}"

    DEFAULT_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(cfg["python"]),
        "-B",
        str(receiver_py),
        "--port",
        str(port),
        "--main-path",
        str(cfg["main_path"]),
        "--probe-path",
        str(cfg["probe_path"]),
        "--token-file",
        str(cfg["token_file"]),
    ]
    env = os.environ.copy()
    env.setdefault("PYTHONUNBUFFERED", "1")
    with DEFAULT_LOG_FILE.open("ab") as log_fh:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=log_fh,
            start_new_session=True,
            close_fds=True,
            env=env,
        )

    deadline = time.time() + 5.0
    while time.time() < deadline:
        if health_ok(port):
            return True, "started"
        time.sleep(0.15)
    return False, f"接收器启动超时，请查看日志：{DEFAULT_LOG_FILE}"


def main() -> int:
    msg = read_message()
    if msg is None:
        return 0
    action = str(msg.get("action") or "start")
    cfg = load_config()
    port = int(msg.get("port") or cfg["port"])
    if not (1 <= port <= 65535):
        send_message({"ok": False, "error": "端口必须在 1..65535 之间"})
        return 0
    cfg["port"] = port
    token_file = Path(cfg["token_file"]).expanduser()

    if action == "status":
        running = health_ok(port)
        token = read_token(token_file) if running else ""
        send_message({"ok": True, "running": running, "port": port, "token": token})
        return 0

    if action == "start":
        ok, detail = start_receiver(cfg)
        if not ok:
            send_message({"ok": False, "error": detail, "port": port})
            return 0
        token = read_token(token_file)
        send_message(
            {
                "ok": True,
                "running": True,
                "state": detail,
                "port": port,
                "token": token,
            }
        )
        return 0

    send_message({"ok": False, "error": f"不支持的动作：{action}"})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
