#!/usr/bin/env python3
"""Report a single local 910B card's availability. No task polling or remote commands."""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class StatusError(Exception):
    """Messages must be safe to print without including hardware or credential data."""


def occupancy(output, device_id):
    """Only interpret the requested physical card in the npu-smi info table."""
    healthy = active = process_table = False
    target = False
    for line in output.splitlines():
        if not line.lstrip().startswith("|"):
            continue
        fields = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(fields) < 2:
            continue
        if "process id" in fields[1].lower():
            process_table = True
            continue
        if process_table:
            # Only the card number and presence of a numeric PID affect this bit.
            process = re.fullmatch(r"(\d+)\s+\d+", fields[0])
            if process and int(process[1]) == device_id and fields[1].isdigit():
                active = True
        elif card := re.fullmatch(r"(\d+)\s+(?:Ascend\s*)?910B[\d-]*", fields[0], re.I):
            target = int(card[1]) == device_id
            if target:
                healthy = fields[1].upper() == "OK"
        elif target:
            if len(fields) >= 3 and fields[0].isdigit():
                usage = re.match(r"(\d+(?:\.\d+)?)(?:\s|$)", fields[2])
                active |= bool(usage and float(usage[1]) > 0)
            target = False
    if not healthy:
        raise StatusError("指定 910B 不可用，本次不发送心跳")
    if active:
        return "占用中（未标注）"
    return "" if process_table else "占用未知"


def inspect_device(device_id):
    env = {
        k: os.environ[k]
        for k in ("PATH", "LD_LIBRARY_PATH", "ASCEND_DRIVER_HOME")
        if k in os.environ
    }
    try:
        result = subprocess.run(
            ["npu-smi", "info"],
            env=env,
            capture_output=True,
            text=True,
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=8,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        raise StatusError("无法读取本机 npu-smi info，本次不发送心跳") from None
    return occupancy(result.stdout, device_id)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise StatusError("Hub 地址发生重定向，已停止本次上报")


def endpoint(url):
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError:
        raise StatusError("Hub 地址格式无效") from None
    local = parts.hostname in ("localhost", "127.0.0.1", "::1")
    if (
        not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or not (parts.scheme == "https" or local and parts.scheme == "http")
    ):
        raise StatusError("APEX_HUB_URL 应为 Hub 的 HTTPS 源地址，本机可用 HTTP")
    return url.rstrip("/") + "/api/v1/dashboard/device"


def report(url, token, name, occupant):
    data = json.dumps({"name": name, "occupant": occupant}, ensure_ascii=False).encode()
    req = Request(
        url,
        method="PUT",
        data=data,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
    )
    try:
        with build_opener(NoRedirect()).open(req, timeout=8) as response:
            reply = json.loads(response.read(2048))
        if not isinstance(reply, dict) or reply.get("online") is not True:
            raise StatusError("Hub 未确认心跳")
    except HTTPError as error:
        raise StatusError(f"Hub 拒绝心跳，HTTP {error.code}") from None
    except (OSError, ValueError):
        raise StatusError("Hub 网络或响应异常，心跳未确认") from None


def main(argv=None):
    parser = argparse.ArgumentParser(description="只读上报本机单张 910B 在线与占用状态")
    parser.add_argument("--name", required=True, help="战队内唯一的卡片别名")
    parser.add_argument(
        "--device-id", type=int, required=True, help="npu-smi 的物理 NPU 编号"
    )
    parser.add_argument(
        "--occupant", default="", help="独占期间手动指定昵称，省略则仅探测是否占用"
    )
    parser.add_argument(
        "--once", action="store_true", help="只采样并上报一次，默认每 30 秒一次"
    )
    args = parser.parse_args(argv)
    name, occupant = args.name.strip(), args.occupant.strip()
    if (
        not name
        or not name.isprintable()
        or not occupant.isprintable()
        or max(len(name), len(occupant)) > 80
        or args.device_id < 0
    ):
        parser.error("请提供有效的 NPU 编号、卡片别名与占用人昵称（最多 80 字）")
    token = os.getenv("APEX_HUB_TOKEN", "").strip()
    if not re.fullmatch(r"apx_[a-zA-Z0-9_-]{36,124}", token):
        parser.error("请通过 APEX_HUB_TOKEN 提供有效的上报凭证")
    try:
        url = endpoint(os.getenv("APEX_HUB_URL", "").strip())
    except StatusError as error:
        parser.error(str(error))
    while True:
        try:
            detected = inspect_device(args.device_id)
            report(url, token, name, occupant or detected)
            if args.once:
                return 0
        except StatusError as error:
            print(error, file=sys.stderr)
            if args.once:
                return 1
        time.sleep(30)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        pass
