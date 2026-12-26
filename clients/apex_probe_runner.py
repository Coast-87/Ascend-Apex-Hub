"""Execute Command Center probe jobs using trusted, operator-specific local adapters."""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import subprocess
import time
from datetime import datetime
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


def read_adapters(path: Path) -> dict[tuple[str, str], list[str] | dict]:
    config = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(config, dict) or not config:
        raise ValueError("适配器配置必须是包含题目和探针类型的对象")
    adapters = {}
    for op, kinds in config.items():
        if not op or not isinstance(kinds, dict) or not kinds:
            raise ValueError("每道题须明确配置探针类型")
        for kind, config in kinds.items():
            argv = config
            if isinstance(config, dict):
                keys = {
                    "protocol_version",
                    "evidence_version",
                    "argv",
                    "capabilities",
                    "problem_types",
                    "materials",
                    "routes",
                    "environments",
                }
                if (
                    config.keys() != keys
                    or config["protocol_version"] != "2"
                    or config["evidence_version"] != "1"
                    or any(
                        not isinstance(config[k], list)
                        or not config[k]
                        or not all(isinstance(x, str) and x.strip() for x in config[k])
                        for k in keys - {"protocol_version", "evidence_version", "argv"}
                    )
                ):
                    raise ValueError("invalid explicit adapter capabilities")
                argv = config["argv"]
            if (
                not kind
                or not isinstance(argv, list)
                or not argv
                or any(not isinstance(arg, str) for arg in argv)
                or not Path(argv[0]).is_absolute()
            ):
                raise ValueError("探针适配器须配置完整 argv，首项为可执行文件绝对路径")
            adapters[op, kind] = config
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
        json.dumps(result, allow_nan=False)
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


PROTOCOL = "/api/v1/command-center/probe-protocol"


def _valid_key(value):
    return (
        isinstance(value, str)
        and 1 <= len(value.strip()) <= 200
        and all(ord(c) >= 32 for c in value.strip())
    )


def _validate_observation(obs, questions):
    # The standalone Edge client uses the standard library only. Keep the
    # adapter fields aligned with wire.Observation; the runner supplies identity.
    keys = {"observation_id", "unit", "window", "version"}
    allowed = keys | {"measured_at", "question_ids", "value", "hit", "missing_reason"}
    if (
        not isinstance(obs, dict)
        or set(obs) - allowed
        or any(not _valid_key(obs.get(k)) for k in keys)
        or obs.get("hit") not in ("yes", "no", "unknown")
    ):
        raise ValueError("invalid observation")
    refs = obs.get("question_ids")
    if (
        not isinstance(refs, list)
        or not 1 <= len(refs) <= 64
        or not all(_valid_key(k) and k in questions for k in refs)
        or len(set(refs)) != len(refs)
    ):
        raise ValueError("invalid question references")
    at = obs.get("measured_at")
    if not isinstance(at, str) or datetime.fromisoformat(at).tzinfo is None:
        raise ValueError("expected a timestamp with time zone")
    value, missing = obs.get("value"), obs.get("missing_reason")
    if value is None:
        if not _valid_key(missing):
            raise ValueError("expected missing_reason")
    elif missing is not None or (
        type(value) not in (int, float) and not _valid_key(value)
    ):
        raise ValueError("invalid observation value")


def _send_report(client, payload):
    for retry in range(3):
        try:
            client.request_json("POST", PROTOCOL + "/report", payload)
            return
        except EdgeError as error:
            if not error.retryable or retry == 2:
                raise
            time.sleep(1 + retry)


def _run_v2(client, op, kind, config, timeout):
    # Standalone and embedded Edge share the exact same negotiation path.
    adapter = {k: v for k, v in config.items() if k != "argv"}
    adapter.update(op_slug=op, probe_kind=kind)
    response = client.request_json("POST", PROTOCOL + "/offers", adapter)
    if response.get("protocol_version") != "2":
        raise ValueError("V2 adapter requires V2 server")
    for offer in response["items"]:
        identity = {k: offer[k] for k in ("task_id", "attempt_id", "revision")}
        try:
            work = client.request_json(
                "POST",
                PROTOCOL + "/pickup",
                {**adapter, **identity, "offer": offer["offer"]},
            )
        except EdgeError as error:
            if error.status_code == 409:
                continue
            raise
        receipt = "local-" + identity["attempt_id"]
        result = {
            **identity,
            "protocol_version": "2",
            "evidence_version": "1",
            "receipt": receipt,
        }
        try:
            plan = work["plan"]
            if (
                work != offer
                or work["protocol_version"] != "2"
                or work["evidence_version"] != "1"
                or work["scope"]["op_slug"] != op
                or work["probe_kind"] != kind
                or plan["execution_mode"] != "device_measurement"
                or plan["environment"] not in adapter["environments"]
                or plan["route_ref"] not in adapter["routes"]
                or plan["material_ref"] not in adapter["materials"]
                or not set(plan["required_capabilities"])
                <= set(adapter["capabilities"])
                or not all(
                    q["problem_type"] in adapter["problem_types"]
                    for q in work["questions"]
                )
            ):
                raise ValueError("unapproved work")
            output = subprocess.run(
                config["argv"],
                input=json.dumps(work),
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                check=True,
                env=_sanitized_subproc_env(),
            )
            if len(output.stdout) > 100_000:
                raise ValueError("oversized result")
            raw = json.loads(output.stdout)
            json.dumps(raw, allow_nan=False)
            if (
                not isinstance(raw, dict)
                or set(raw) != {"evidence_version", "observations"}
                or raw["evidence_version"] != "1"
                or not isinstance(raw["observations"], list)
                or not 1 <= len(raw["observations"]) <= 64
            ):
                raise ValueError("invalid evidence")
            observations = []
            questions = {q["question_id"] for q in work["questions"]}
            seen = set()
            for obs in raw["observations"]:
                _validate_observation(obs, questions)
                key = obs["observation_id"].strip()
                if key in seen:
                    raise ValueError("duplicate observation")
                seen.add(key)
                observations.append(
                    {
                        **obs,
                        **identity,
                        "protocol_version": "2",
                        "action": "observation",
                        "request_id": work["request_id"],
                        "source": receipt,
                    }
                )
            result.update(execution="success", observations=observations)
        except (
            OSError,
            subprocess.SubprocessError,
            ValueError,
            TypeError,
            KeyError,
            RecursionError,
            OverflowError,
        ) as exc:
            result.update(
                execution="failed", failure=type(exc).__name__, observations=[]
            )
        try:
            _send_report(client, result)
        except EdgeError as error:
            # A definitive rejection did not commit the successful report.
            # Never change the receipt on a timeout or ambiguous response.
            rejected = error.status_code == 422 or (
                error.status_code == 409
                and error.code
                in {
                    "FUTURE_OBSERVATION",
                    "IMMUTABLE_RECORD",
                    "UNKNOWN_QUESTION",
                    "OUTSIDE_REQUEST",
                }
            )
            if result["execution"] != "success" or error.retryable or not rejected:
                raise
            _send_report(
                client,
                dict(
                    result,
                    execution="failed",
                    failure="INVALID_REPORT",
                    observations=[],
                ),
            )
        return True
    return False


def run_one(
    client: EdgeHubClient,
    adapters: dict[tuple[str, str], list[str] | dict],
    *,
    timeout: float,
) -> bool:
    for (op, kind), argv in adapters.items():
        if isinstance(argv, dict):
            if _run_v2(client, op, kind, argv, timeout):
                return True
            continue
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
