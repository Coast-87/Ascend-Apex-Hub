#!/usr/bin/env python3
"""Register the Chrome/Edge Native Messaging host for CANNJudge Cookie extension.

Usage (macOS / Linux):
  python3 tools/cannjudge-cookie-ext/install_native_host.py \
    --extension-id <32-char-extension-id> \
    --main-path ~/.cannjudge/session.json \
    --probe-path ~/.cannjudge/probe_session.json
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import sys
from pathlib import Path

HOST_NAME = "com.ascend_apex.cannjudge_receiver"
HERE = Path(__file__).resolve().parent
NATIVE_HOST_PY = HERE / "native_host.py"
CONFIG_FILE = Path.home() / ".cannjudge" / ".ext-native-config.json"
DEFAULT_PORT = 18765
DEFAULT_MAIN_PATH = Path.home() / ".cannjudge" / "session.json"
DEFAULT_PROBE_PATH = Path.home() / ".cannjudge" / "probe_session.json"
DEFAULT_TOKEN_FILE = Path.home() / ".cannjudge" / ".ext-receiver.token"
EXT_ID_RE = re.compile(r"^[a-p]{32}$")


def browser_host_dirs() -> list[Path]:
    home = Path.home()
    system = platform.system()
    if system == "Darwin":
        base = home / "Library" / "Application Support"
        return [
            base / "Google" / "Chrome" / "NativeMessagingHosts",
            base / "Chromium" / "NativeMessagingHosts",
            base / "Microsoft Edge" / "NativeMessagingHosts",
        ]
    if system == "Linux":
        base = home / ".config"
        return [
            base / "google-chrome" / "NativeMessagingHosts",
            base / "chromium" / "NativeMessagingHosts",
            base / "microsoft-edge" / "NativeMessagingHosts",
        ]
    raise SystemExit(f"暂未内置 {system} 的自动注册路径，请参考 README.md 手动配置。")


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Install Chrome/Edge Native Messaging host for auto-starting receiver.py."
    )
    ap.add_argument(
        "--extension-id",
        required=True,
        help="32-char Chrome/Edge extension ID shown on chrome://extensions or in the popup.",
    )
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--main-path", type=Path, default=DEFAULT_MAIN_PATH)
    ap.add_argument("--probe-path", type=Path, default=DEFAULT_PROBE_PATH)
    ap.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE)
    args = ap.parse_args()

    ext_id = args.extension_id.strip().lower()
    if not EXT_ID_RE.match(ext_id):
        raise SystemExit(
            f"扩展 ID 格式无效：{args.extension_id}（应为 32 位 a-p 小写字母）"
        )
    if not (1 <= args.port <= 65535):
        raise SystemExit("端口必须在 1..65535 之间")

    NATIVE_HOST_PY.chmod(0o755)
    # Create a tiny wrapper so Chrome always invokes the exact Python interpreter.
    wrapper_path = Path.home() / ".cannjudge" / "native-host-wrapper.sh"
    wrapper_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        wrapper_path.parent.chmod(0o700)
    except OSError:
        pass
    wrapper_path.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{NATIVE_HOST_PY}"\n',
        encoding="utf-8",
    )
    wrapper_path.chmod(0o755)

    config = {
        "port": args.port,
        "main_path": str(args.main_path.expanduser().resolve()),
        "probe_path": str(args.probe_path.expanduser().resolve()),
        "token_file": str(args.token_file.expanduser().resolve()),
        "python": sys.executable,
    }
    CONFIG_FILE.write_text(
        json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    CONFIG_FILE.chmod(0o600)

    manifest = {
        "name": HOST_NAME,
        "description": "Auto-start local CANNJudge Cookie receiver on 127.0.0.1",
        "path": str(wrapper_path),
        "type": "stdio",
        "allowed_origins": [f"chrome-extension://{ext_id}/"],
    }

    written: list[Path] = []
    for host_dir in browser_host_dirs():
        if not host_dir.parent.exists():
            continue
        host_dir.mkdir(parents=True, exist_ok=True)
        out = host_dir / f"{HOST_NAME}.json"
        out.write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.chmod(out, 0o644)
        written.append(out)

    if not written:
        target = browser_host_dirs()[0]
        target.mkdir(parents=True, exist_ok=True)
        out = target / f"{HOST_NAME}.json"
        out.write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        written.append(out)

    print("[OK] 已注册 Native Messaging Host：")
    for p in written:
        print(f"  - {p}")
    print(f"[OK] 配置已写入：{CONFIG_FILE} (port={args.port})")
    print(f"  main  -> {config['main_path']}")
    print(f"  probe -> {config['probe_path']}")
    print("请在 chrome://extensions 重新加载扩展，之后点弹窗里的「启动接收器」即可。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
