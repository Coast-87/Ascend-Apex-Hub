"""Execute Command Center probe jobs using trusted, operator-specific local adapters."""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import subprocess
import time
from pathlib import Path
from urllib.parse import quote

from clients.apex_edge import EdgeError, EdgeHubClient, _sanitized_subproc_env

logger = logging.getLogger(__name__)
RESULT_KEYS = {
    "score",
    "vis_times",
    "est_hid",
    "node_noise_tag",
    "raw_metrics",
    "conclusion",
    "facts",
}


def read_adapters(path: Path) -> dict[tuple[str, str], list[str]]:
    config = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(config, dict) or not config:
        raise ValueError("适配器配置必须是包含题目和探针类型的对象")
    adapters = {}
    for op, kinds in config.items():
        if not op or not isinstance(kinds, dict) or not kinds:
            raise ValueError("每道题须明确配置探针类型")
        for kind, argv in kinds.items():
            if (
                not kind
                or not isinstance(argv, list)
                or not argv
                or any(not isinstance(arg, str) for arg in argv)
                or not Path(argv[0]).is_absolute()
            ):
                raise ValueError("探针适配器须配置完整 argv，首项为可执行文件绝对路径")
            adapters[op, kind] = argv
    return adapters


def measure(argv: list[str], task: dict, *, timeout: float) -> dict:
    probe = task["result"]["probe"]
    payload = {
        "task_id": task["id"],
        "probe_id": task["result"]["probe_id"],
        "op_slug": task["op_slug"],
        "probe_kind": probe["probe_kind"],
        "target_signature": probe["target_signature"],
        "goal": task["goal"],
        "hypothesis": task["hypothesis"],
        "abort_rule": task["abort_rule"],
    }
    try:
        output = subprocess.run(
            argv,
            input=json.dumps(payload),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=True,
            env=_sanitized_subproc_env(),
        )
        if len(output.stdout) > 100_000:
            raise ValueError("measurement result too large")
        result = json.loads(output.stdout)
        if not isinstance(result, dict) or set(result) - RESULT_KEYS:
            raise ValueError("invalid measurement result")
        for key in ("score", "est_hid"):
            if result.get(key) is not None and (
                type(result[key]) not in {float, int} or not math.isfinite(result[key])
            ):
                raise ValueError("measurement must be finite")
        if not any(
            result.get(key) is not None for key in ("score", "est_hid")
        ) and not (result.get("vis_times") or result.get("facts")):
            raise ValueError("measurement contains no evidence")
        return {"status": "completed", **result}
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        return {
            "status": "failed",
            "conclusion": f"探针适配器执行失败（{type(error).__name__}）",
        }


def run_one(
    client: EdgeHubClient, adapters: dict[tuple[str, str], list[str]], *, timeout: float
) -> bool:
    for (op, kind), argv in adapters.items():
        path = f"/api/v1/command-center/probe-work/{quote(op, safe='')}?kind={quote(kind, safe='')}"
        for task in client.request_json("GET", path).get("items", []):
            url = f"/api/v1/command-center/tasks/{task['id']}"
            try:
                claimed = client.request_json("POST", f"{url}/claim-probe")
            except EdgeError as error:
                if error.code == "PROBE_NOT_CLAIMABLE" or error.status_code == 409:
                    continue
                raise
            result = measure(argv, claimed, timeout=timeout)
            for attempt in range(3):
                try:
                    client.request_json("POST", f"{url}/report-probe", result)
                    break
                except EdgeError as error:
                    if error.code == "PROBE_ALREADY_FINALIZED":
                        break  # A previous request may have committed before disconnect.
                    if not error.retryable or attempt == 2:
                        raise
                    time.sleep(1 + attempt)
            return True
    return False


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--timeout", default=600, type=int)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.timeout <= 1200:
        parser.error("--timeout must be between 1 and 1200 seconds")
    logging.basicConfig(level=logging.INFO)
    adapters = read_adapters(args.config)
    client = EdgeHubClient(
        os.getenv("APEX_HUB_URL", ""), os.getenv("APEX_HUB_TOKEN", "")
    )
    while True:
        try:
            worked = run_one(client, adapters, timeout=args.timeout)
        except EdgeError as error:
            if args.once or error.status_code in {401, 403}:
                raise
            logger.warning("探针执行周期失败（%s）", error.code)
            worked = False
        if args.once:
            return
        if not worked:
            time.sleep(3)


if __name__ == "__main__":
    main()
