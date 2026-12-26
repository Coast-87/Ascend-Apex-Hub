"""L3 Autonomous single-variable Coder Worker reusing the exact Hub workflow contract.

Runs as a pluggable headless CLI orchestrator (e.g. Claude Code / Codex / Gemini CLI)
strictly bound by Hub leases, CAS base_rev, single-variable diffs, NPU 4-stage gates,
and FORCE_HANDOFF context resets. Never touches CANNJudge cookies or main judge directly.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any

from clients.apex_edge import EdgeError, EdgeHubClient, _sanitized_subproc_env

logger = logging.getLogger(__name__)

TERMINAL_DECISIONS = frozenset(
    {
        "promoted",
        "promoted_main",
        "probe_rejected",
        "gate_failed",
        "no_gain",
        "main_no_gain",
        "rolled_back",
        "needs_rebase",
        "calibrate_bench",
        "canceled",
        "parse_error",
        "infra_error",
        "inconclusive",
    }
)
_FORBIDDEN_DIFF_SUBSTRINGS = (
    "session.json",
    "cookie",
    ".env",
    "rmit_bench",
    "hard_ban",
)


def select_next_work_item(claim_payload: dict[str, Any]) -> dict[str, Any]:
    """Select the single highest-priority work item: active_orders[0] > kb_audit[0] > pmu."""
    cmd_block = (
        claim_payload.get("commander_block")
        if isinstance(claim_payload.get("commander_block"), dict)
        else {}
    )
    active_orders = [
        o
        for o in (cmd_block.get("active_orders") or [])
        if isinstance(o, dict)
        and o.get("order_id")
        and o.get("status") in {"queued", "acknowledged", "running"}
        and o.get("execution_mode", "implementation") == "implementation"
        and str(o.get("task_kind") or "").strip().lower().replace("-", "_")
        in {
            "redirect",
            "run_experiment",
            "experiment",
            "candidate",
            "submit_candidate",
            "implementation",
        }
    ]
    if active_orders:
        order = active_orders[0]
        return {
            "source": "active_order",
            "order_id": str(order["order_id"]),
            "title": str(order.get("title") or ""),
            "target_path": str(order.get("target_path") or ""),
            "mechanism_tags": list(order.get("mechanism_tags") or []),
            "abort_rule": str(order.get("abort_rule") or ""),
            "hint": str(order.get("title") or ""),
        }
    kb_audit = (
        claim_payload.get("kb_audit")
        if isinstance(claim_payload.get("kb_audit"), dict)
        else {}
    )
    queue = [q for q in (kb_audit.get("queue") or []) if isinstance(q, dict)]
    if queue:
        top = queue[0]
        return {
            "source": "kb_audit",
            "order_id": None,
            "rule_id": str(top.get("rule_id") or ""),
            "title": str(top.get("title") or ""),
            "match_locations": list(top.get("match_locations") or []),
            "mechanism_tags": [str(top.get("rule_id") or "").lower()]
            if top.get("rule_id")
            else [],
            "hint": str(top.get("single_var_hint") or top.get("reason") or ""),
        }
    return {
        "source": "pmu_explore",
        "order_id": None,
        "title": f"优化 {claim_payload.get('op_slug') or ''} / {claim_payload.get('bucket_key') or ''}",
        "mechanism_tags": [],
        "hint": "基于 pmu_summary 与 probe_facts 提出 1 个正交单变量改动",
    }


def validate_candidate_diff(diff_patch: str) -> tuple[bool, str]:
    """Validate candidate patch before submitting (non-empty unified diff, no forbidden targets)."""
    if not isinstance(diff_patch, str) or not diff_patch.strip():
        return False, "diff_patch is empty"
    if "\x00" in diff_patch:
        return False, "diff_patch contains null bytes"
    lines = diff_patch.splitlines()
    has_markers = (
        any(ln.startswith("--- ") for ln in lines)
        and any(ln.startswith("+++ ") for ln in lines)
    ) or any(ln.startswith("@@ ") for ln in lines)
    if not has_markers:
        return False, "diff_patch is missing unified diff markers"
    for ln in lines:
        if ln.startswith(("--- ", "+++ ", "diff --git ")):
            low = ln.lower()
            for bad in _FORBIDDEN_DIFF_SUBSTRINGS:
                if bad in low:
                    return False, f"diff_patch touches forbidden path matching '{bad}'"
    return True, "ok"


def invoke_coder_agent(
    agent_argv: list[str],
    payload: dict[str, Any],
    *,
    timeout: float = 300.0,
) -> dict[str, Any]:
    """Invoke an external pluggable coding CLI adapter using JSON stdin/stdout."""
    proc = subprocess.run(
        agent_argv,
        input=json.dumps(payload, ensure_ascii=False),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=True,
        env=_sanitized_subproc_env(),
    )
    if len(proc.stdout) > 2_000_000:
        raise ValueError("coder adapter output too large")
    result = json.loads(proc.stdout)
    if not isinstance(result, dict):
        raise ValueError("coder adapter must output a JSON object")
    return result


def run_one_coder_round(
    client: EdgeHubClient,
    agent_argv: list[str],
    *,
    op_slug: str | None = None,
    agent_id: str = "apex-coder-worker",
    agent_timeout: float = 300.0,
    poll_timeout: float = 900.0,
    poll_interval: float = 5.0,
    sleep_fn=time.sleep,
) -> dict[str, Any]:
    """Execute one complete single-variable autonomous optimization round."""
    claim_body: dict[str, Any] = {"agent_id": agent_id}
    if op_slug:
        claim_body["op_slug"] = op_slug
    claim = client.request_json("POST", "/api/v1/workflow/claim", claim_body)
    if claim.get("status") != "CLAIMED":
        return {"status": str(claim.get("status") or "IDLE"), "claim": claim}

    task_id = str(claim["task_id"])
    target_op = str(claim["op_slug"])
    base_rev = int(claim.get("base_rev") or 0)
    cmd_block = claim.get("commander_block") or {}

    if cmd_block.get("force_handoff"):
        client.request_json(
            "POST",
            "/api/v1/workflow/release",
            {
                "task_id": task_id,
                "agent_id": agent_id,
                "reason": "FORCE_HANDOFF | coder 已自动释放租约以清空上下文",
            },
        )
        return {"status": "FORCE_HANDOFF", "op_slug": target_op, "task_id": task_id}

    work_item = select_next_work_item(claim)
    order_id = work_item.get("order_id")
    if order_id:
        try:
            client.request_json(
                "POST",
                f"/api/v1/command-center/tasks/{order_id}/ack",
                {"agent_id": agent_id, "note": f"coder claimed {target_op}"},
            )
        except EdgeError as exc:
            client.request_json(
                "POST",
                "/api/v1/workflow/release",
                {
                    "task_id": task_id,
                    "agent_id": agent_id,
                    "reason": "Order not claimable",
                },
            )
            return {
                "status": "ORDER_REJECTED",
                "order_id": order_id,
                "error_code": exc.code,
            }

    adapter_payload = {
        "op_slug": target_op,
        "bucket_key": claim.get("bucket_key"),
        "size_band": claim.get("size_band"),
        "current_level": claim.get("current_level"),
        "base_rev": base_rev,
        "golden_snapshot": claim.get("golden_snapshot"),
        "work_item": work_item,
        "pmu_summary": claim.get("pmu_summary") or {},
        "tried_strategies": claim.get("tried_strategies") or [],
        "kb_hits": claim.get("kb_hits") or [],
        "dead_ends": cmd_block.get("dead_ends") or [],
        "hard_constraints": cmd_block.get("hard_constraints") or "",
    }
    try:
        proposal = invoke_coder_agent(
            agent_argv, adapter_payload, timeout=agent_timeout
        )
    except Exception as exc:
        client.request_json(
            "POST",
            "/api/v1/workflow/release",
            {
                "task_id": task_id,
                "agent_id": agent_id,
                "reason": f"coder_error | {type(exc).__name__}: {str(exc)[:180]}",
            },
        )
        return {"status": "CODER_ERROR", "op_slug": target_op, "error": str(exc)[:200]}

    diff_patch = str(proposal.get("diff_patch") or "")
    ok, reason = validate_candidate_diff(diff_patch)
    if not ok:
        client.request_json(
            "POST",
            "/api/v1/workflow/release",
            {
                "task_id": task_id,
                "agent_id": agent_id,
                "reason": f"invalid_diff | {reason}",
            },
        )
        return {"status": "INVALID_DIFF", "op_slug": target_op, "reason": reason}

    hypothesis = str(
        proposal.get("hypothesis") or work_item.get("title") or "single-variable change"
    )[:360]
    strategy_tag = str(
        proposal.get("strategy_tag") or work_item.get("rule_id") or "coder_auto"
    )[:80]
    mech_tags = list(
        proposal.get("mechanism_tags") or work_item.get("mechanism_tags") or []
    )[:10]

    submit_body: dict[str, Any] = {
        "task_id": task_id,
        "base_rev": base_rev,
        "diff_patch": diff_patch,
        "hypothesis": hypothesis,
        "strategy_tag": strategy_tag,
        "agent_id": agent_id,
        "mechanism_tags": mech_tags,
    }
    if order_id:
        submit_body["order_id"] = order_id

    sub = client.request_json("POST", "/api/v1/workflow/candidates", submit_body)
    run_id = sub.get("run_id")
    decision = str(sub.get("decision") or "")
    if not run_id or decision == "needs_rebase":
        client.request_json(
            "POST",
            "/api/v1/workflow/release",
            {
                "task_id": task_id,
                "agent_id": agent_id,
                "reason": f"submit_{decision or 'skipped'} | 释放以基于最新 base_rev 重开",
            },
        )
        return {
            "status": decision or "SKIPPED",
            "op_slug": target_op,
            "run_id": run_id,
        }

    # Poll run to terminal decision with periodic lease heartbeat
    deadline = time.monotonic() + poll_timeout
    poll_res: dict[str, Any] = {}
    ticks = 0
    while time.monotonic() < deadline:
        poll_res = client.request_json("GET", f"/api/v1/workflow/runs/{run_id}")
        decision = str(poll_res.get("decision") or "")
        if decision in TERMINAL_DECISIONS:
            break
        ticks += 1
        if ticks % 6 == 0:
            try:
                hb = client.request_json(
                    "POST",
                    "/api/v1/workflow/heartbeat",
                    {
                        "task_id": task_id,
                        "agent_id": agent_id,
                        "progress_note": f"coder waiting run={str(run_id)[:8]} ({decision})",
                    },
                )
                if (hb.get("commander_block") or {}).get("force_handoff"):
                    break
            except EdgeError:
                pass
        sleep_fn(poll_interval)

    # Distill winning or counterexample result back into KB Curator queue
    if decision in {"promoted", "promoted_main"} or bool(
        poll_res.get("is_counterexample")
    ):
        effect = (
            "improvement" if decision in {"promoted", "promoted_main"} else "regression"
        )
        try:
            client.request_json(
                "POST",
                "/api/v1/kb/curation-propose",
                {
                    "op_slug": target_op,
                    "statement": hypothesis,
                    "category": "optimization"
                    if effect == "improvement"
                    else "anti_pattern",
                    "predicate": strategy_tag,
                    "effect": effect,
                    "run_id": str(run_id),
                    "mechanism_tags": mech_tags,
                },
            )
        except EdgeError as exc:
            logger.warning("KB propose skipped: %s", exc.code)

    # Always release lease cleanly between autonomous rounds so context stays fresh
    try:
        client.request_json(
            "POST",
            "/api/v1/workflow/release",
            {
                "task_id": task_id,
                "agent_id": agent_id,
                "reason": f"round_done | decision={decision} run={str(run_id)[:8]}",
            },
        )
    except EdgeError:
        pass

    return {
        "status": "COMPLETED",
        "op_slug": target_op,
        "run_id": str(run_id),
        "decision": decision,
        "work_source": work_item["source"],
        "order_id": order_id,
    }


def run_coder_loop(
    client: EdgeHubClient,
    agent_cmd: str,
    *,
    op_slug: str | None = None,
    agent_id: str = "apex-coder-worker",
    max_rounds: int = 0,
    idle_sleep: float = 15.0,
    agent_timeout: float = 300.0,
    poll_timeout: float = 900.0,
) -> int:
    """Run bounded or continuous autonomous coder rounds."""
    argv = shlex.split(agent_cmd)
    if not argv or not Path(argv[0]).is_absolute():
        raise ValueError("--agent-cmd must start with an absolute executable path")
    rounds = 0
    while True:
        outcome = run_one_coder_round(
            client,
            argv,
            op_slug=op_slug,
            agent_id=agent_id,
            agent_timeout=agent_timeout,
            poll_timeout=poll_timeout,
        )
        rounds += 1
        logger.info("Coder round %d outcome: %s", rounds, outcome.get("status"))
        if max_rounds > 0 and rounds >= max_rounds:
            return rounds
        if outcome.get("status") in {"IDLE", "ALL_BUCKETS_LEASED", "HALT_FOR_HUMAN"}:
            time.sleep(idle_sleep)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent-cmd", required=True)
    parser.add_argument("--op-slug", default=None)
    parser.add_argument("--agent-id", default="apex-coder-worker")
    parser.add_argument("--max-rounds", type=int, default=0)
    parser.add_argument("--idle-sleep", type=float, default=15.0)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    client = EdgeHubClient(
        os.getenv("APEX_HUB_URL", ""), os.getenv("APEX_HUB_TOKEN", "")
    )
    run_coder_loop(
        client,
        args.agent_cmd,
        op_slug=args.op_slug,
        agent_id=args.agent_id,
        max_rounds=1 if args.once else args.max_rounds,
        idle_sleep=args.idle_sleep,
    )


if __name__ == "__main__":
    main()
