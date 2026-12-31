import argparse
import json
import os
import random
import re
import sqlite3
import sys
from pathlib import Path
from uuid import UUID
from zipfile import BadZipFile

from .baseline import BASELINE_SHA256, inspect_baseline
from .hub import HubClient, HubError, normalize_origin, profile_identity
from .outbox import Outbox
from .protocol import MAX_BATCH_BYTES
from .settlement import RoundResult, recover_round, settle_round
from .snapshot import DEFAULT_BATCH, SnapshotCache, TrustKey

PROFILE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Ascend Apex Skill 知识传输客户端")
    parser.add_argument(
        "--home", type=Path, default=os.getenv("APEX_HOME", "~/.ascend-apex")
    )
    parser.add_argument("--profile", default=os.getenv("APEX_HUB_PROFILE", "default"))
    parser.add_argument("--url", default=os.getenv("APEX_HUB_URL"))
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("hub-status", help="查看本地队列与 Hub 状态")
    distill = subcommands.add_parser("distill", help="将四问批次持久化到本地队列")
    distill.add_argument("batch", help="JSON 文件路径，或 - 表示标准输入")
    flush = subcommands.add_parser("flush-outbox", help="发送待处理的四问批次")
    flush.add_argument("--limit", type=int, default=100)
    proposal_status = subcommands.add_parser(
        "proposal-status", help="查询服务端候选状态"
    )
    proposal_status.add_argument("proposal_id", type=UUID)
    receipt = subcommands.add_parser(
        "outbox-receipt", help="读取批次的本地状态与收件回执"
    )
    receipt.add_argument("idempotency_key")
    baseline = subcommands.add_parser("legacy-preview", help="只读检查 Skill 基线 ZIP")
    baseline.add_argument("archive", type=Path)
    baseline.add_argument("--expected-sha256", default=BASELINE_SHA256)
    baseline.add_argument("--include-file-hashes", action="store_true")
    subcommands.add_parser("sync", help="下载并验证当前发布快照")
    pin = subcommands.add_parser(
        "pin-round", help="按工作区和轮次固定已验证快照或原始基座"
    )
    pin.add_argument("workspace_id", type=UUID)
    pin.add_argument("round_id")
    pin.add_argument("--offline", action="store_true")
    pin.add_argument(
        "--batch", default=DEFAULT_BATCH, help="赛题批次，默认 %(default)s"
    )
    pin.add_argument("--problem-version", type=int, default=1, help="题目版本，默认 1")
    settlement = subcommands.add_parser(
        "settle-round", help="本地幂等结算已有最终提测结果"
    )
    settlement.add_argument("workspace", type=Path)
    settlement.add_argument("archive", type=Path)
    settlement.add_argument("result", help="本地最终结果 JSON 文件，或 - 表示标准输入")
    recover = subcommands.add_parser(
        "recover-round", help="恢复上次结算的两份工作区文件"
    )
    recover.add_argument("workspace", type=Path)
    return parser


def _client(origin: str | None) -> HubClient:
    if origin is None:
        raise ValueError("Set APEX_HUB_URL or pass --url before requesting the Hub")
    return HubClient(origin, os.getenv("APEX_HUB_TOKEN", ""))


def _bound_status(outbox: Outbox, client: HubClient) -> dict:
    status = client.status()
    space_id, team_id = profile_identity(status)
    outbox.bind(destination=client.origin, space_id=space_id, team_id=team_id)
    return status


def _trust_key(*, required: bool = False) -> TrustKey | None:
    public_key = os.getenv("APEX_RELEASE_PUBLIC_KEY")
    key_id = os.getenv("APEX_RELEASE_KEY_ID")
    if public_key and key_id:
        return TrustKey(Path(public_key).expanduser(), key_id)
    if public_key or key_id or required:
        raise ValueError("Set APEX_RELEASE_PUBLIC_KEY and APEX_RELEASE_KEY_ID together")
    return None


def flush_outbox(outbox: Outbox, client: HubClient, *, limit: int) -> dict:
    if not 1 <= limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    outbox.bind(destination=client.origin)
    _bound_status(outbox, client)
    outcomes = dict.fromkeys(("server_received", "deferred", "dead", "lease_lost"), 0)
    for _ in range(limit):
        batch = outbox.claim()
        if batch is None:
            break
        try:
            receipt = client.submit_distillation(batch.payload)
        except HubError as error:
            if error.retryable:
                backoff = 2 ** min(batch.attempts, 10)
                delay = max(error.retry_after, backoff + random.uniform(0, backoff / 4))
                finished = outbox.requeue(batch, error.code, delay)
                outcomes["deferred" if finished else "lease_lost"] += 1
                break
            finished = outbox.reject(batch, error.code)
            outcomes["dead" if finished else "lease_lost"] += 1
        else:
            finished = outbox.acknowledge(batch, receipt)
            outcomes["server_received" if finished else "lease_lost"] += 1
    return {**outcomes, "outbox": outbox.counts()}


def _read_input(path: str) -> bytes:
    if path == "-":
        return sys.stdin.buffer.read(MAX_BATCH_BYTES + 1)
    with Path(path).open("rb") as source:
        return source.read(MAX_BATCH_BYTES + 1)


def _print(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def _run(arguments: argparse.Namespace) -> int:
    if arguments.command == "legacy-preview":
        _print(
            inspect_baseline(
                arguments.archive,
                expected_sha256=arguments.expected_sha256,
                include_file_hashes=arguments.include_file_hashes,
            )
        )
        return 0
    if arguments.command == "settle-round":
        raw = _read_input(arguments.result)
        if len(raw) > MAX_BATCH_BYTES:
            raise ValueError("Round result JSON exceeds the local size limit")
        result = RoundResult.parse(json.loads(raw))
        settlement = settle_round(arguments.workspace, arguments.archive, result)
        _print(settlement)
        return settlement["exit_code"]
    if arguments.command == "recover-round":
        _print({"recovered_submission_id": recover_round(arguments.workspace)})
        return 0

    if not PROFILE_NAME.fullmatch(arguments.profile):
        raise ValueError(
            "Use 1–63 lowercase letters, digits, underscores or hyphens in a profile name"
        )
    profile_dir = arguments.home.expanduser() / "profiles" / arguments.profile
    outbox = Outbox(profile_dir / "outbox.sqlite3")
    origin = normalize_origin(arguments.url) if arguments.url else None
    if origin is not None:
        outbox.bind(destination=origin)

    match arguments.command:
        case "distill":
            _print(outbox.enqueue(_read_input(arguments.batch)))
        case "outbox-receipt":
            receipt = outbox.receipt(arguments.idempotency_key)
            if receipt is None:
                _print({"status": "unknown_key"})
                return 1
            _print(receipt)
        case "hub-status":
            if origin is None:
                _print({"sync_state": "offline", "outbox": outbox.counts()})
                return 0
            status = _bound_status(outbox, _client(origin))
            SnapshotCache(profile_dir / "cache").observe(status)
            _print(
                {"sync_state": "connected", "hub": status, "outbox": outbox.counts()}
            )
        case "flush-outbox":
            result = flush_outbox(outbox, _client(origin), limit=arguments.limit)
            _print(result)
            return int(
                any(result[state] for state in ("deferred", "dead", "lease_lost"))
            )
        case "proposal-status":
            client = _client(origin)
            _bound_status(outbox, client)
            _print(client.proposal_status(arguments.proposal_id))
        case "sync":
            trust = _trust_key(required=True)
            client = _client(origin)
            status = _bound_status(outbox, client)
            snapshot = SnapshotCache(profile_dir / "cache").sync(client, status, trust)
            _print(
                {
                    "release_seq": snapshot.release_seq,
                    "manifest_hash": snapshot.manifest_hash,
                    "sync_state": "verified",
                }
            )
        case "pin-round":
            if not 1 <= len(arguments.round_id.strip()) <= 96:
                raise ValueError("round_id must contain 1–96 characters")
            cache = SnapshotCache(profile_dir / "cache")
            online = False
            if origin is not None and not arguments.offline:
                try:
                    status = _bound_status(outbox, _client(origin))
                    cache.observe(status)
                    online = True
                except HubError as error:
                    if not error.retryable:
                        raise
            state = cache.pin(
                arguments.workspace_id,
                arguments.round_id.strip(),
                _trust_key(),
                online=online,
                batch_id=arguments.batch,
                problem_version_id=arguments.problem_version,
            )
            _print(state)
            return int(state["source"] == "needs_review")
    return 0


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        return _run(arguments)
    except HubError as error:
        _print({"code": error.code, "retryable": error.retryable})
    except (
        ValueError,
        KeyError,
        TypeError,
        OSError,
        sqlite3.Error,
        BadZipFile,
    ) as error:
        message = str(error)
        if arguments.command in {"settle-round", "recover-round"} and isinstance(
            error, OSError
        ):
            message = "Could not read or write a settlement file in the selected workspace or archive"
        _print({"code": "CLIENT_ERROR", "message": message})
    return 1
