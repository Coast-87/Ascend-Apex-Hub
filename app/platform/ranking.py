"""Leaderboard MCP client, outlier trimming, track routing, and multi-op ROI engine.

Pure deterministic Python + optional read-only HTTP MCP client (zero LLM).
"""

from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass
from typing import Any

import httpx

DEFAULT_BOARD_MCP_URL = "https://ict.nerv-base.com/api/mcp"
DEFAULT_BOARD_MCP_TIMEOUT = 8.0

_BASE_BAND_WEIGHTS: dict[str, float] = {
    "TINY": 3.0,
    "MED": 2.0,
    "MEDIUM": 2.0,
    "LARGE": 0.6,
}

_LEVEL_MULTIPLIERS: dict[str, float] = {
    "SUFFICIENT": 0.0,
    "SEALED": 0.0,
    "CLOSED": 0.0,
    "EXHAUSTED": 0.15,
    "SATURATED": 0.15,
    "L0": 1.2,
    "UNSTARTED": 1.2,
    "OPEN": 1.2,
    "CRITICAL": 1.2,
    "L1": 1.0,
    "ACTIVE": 1.0,
    "IN_PROGRESS": 1.0,
    "L2": 0.85,
    "REFINING": 0.85,
    "L3": 0.5,
    "POLISH": 0.5,
}

DEFAULT_CONTEST_OPS: list[dict[str, Any]] = [
    {
        "op_slug": "01-concatd",
        "display_name": "ConcatD",
        "problem_id": 2322,
        "problem_object_id": "6ad9857c3ff2fef7e8fd34ab",
        "canonical_name": "concatd",
        "difficulty_weight": 3,
        "testcase_count": 50,
    },
    {
        "op_slug": "02-confusiontransposed",
        "display_name": "ConfusionTransposeD",
        "problem_id": 2323,
        "problem_object_id": "6ad9878b3ff2fef7e8fe31c1",
        "canonical_name": "confusiontransposed",
        "difficulty_weight": 3,
        "testcase_count": 50,
    },
    {
        "op_slug": "03-ctclossv2",
        "display_name": "CTCLossV2",
        "problem_id": 2325,
        "problem_object_id": "6ad9a6b63ff2fef7e80bf2ab",
        "canonical_name": "ctclossv2",
        "difficulty_weight": 2,
        "testcase_count": 50,
    },
    {
        "op_slug": "04-layernormv3",
        "display_name": "LayerNormV3",
        "problem_id": 2326,
        "problem_object_id": "6ad9a82a3ff2fef7e80ca549",
        "canonical_name": "layernormv3",
        "difficulty_weight": 2,
        "testcase_count": 50,
    },
    {
        "op_slug": "05-multilabelmarginloss",
        "display_name": "MultilabelMarginLoss",
        "problem_id": 2327,
        "problem_object_id": "6ad9a9933ff2fef7e80d562e",
        "canonical_name": "multilabelmarginloss",
        "difficulty_weight": 2,
        "testcase_count": 50,
    },
    {
        "op_slug": "06-padv3grad",
        "display_name": "PadV3Grad",
        "problem_id": 2328,
        "problem_object_id": "6ad9ab403ff2fef7e80e2a1d",
        "canonical_name": "padv3grad",
        "difficulty_weight": 3,
        "testcase_count": 50,
    },
    {
        "op_slug": "07-prelugradupdate",
        "display_name": "PReluGradUpdate",
        "problem_id": 2329,
        "problem_object_id": "6ad9acd63ff2fef7e80ed46e",
        "canonical_name": "prelugradupdate",
        "difficulty_weight": 1,
        "testcase_count": 50,
    },
    {
        "op_slug": "08-quantupdatescatter",
        "display_name": "QuantUpdateScatter",
        "problem_id": 2330,
        "problem_object_id": "6ad9af1f3ff2fef7e80fec69",
        "canonical_name": "quantupdatescatter",
        "difficulty_weight": 2,
        "testcase_count": 50,
    },
    {
        "op_slug": "09-stridedslicegrad",
        "display_name": "StridedSliceGrad",
        "problem_id": 2331,
        "problem_object_id": "6ad9b1783ff2fef7e81136f2",
        "canonical_name": "stridedslicegrad",
        "difficulty_weight": 3,
        "testcase_count": 50,
    },
    {
        "op_slug": "10-syncbatchnormgatherstats",
        "display_name": "SyncBatchNormGatherStats",
        "problem_id": 2332,
        "problem_object_id": "6ad9b33d3ff2fef7e8129852",
        "canonical_name": "syncbatchnormgatherstats",
        "difficulty_weight": 2,
        "testcase_count": 50,
    },
]


@dataclass(slots=True)
class BoardSyncResult:
    """Structured outcome for a read-only leaderboard MCP tool call."""

    ok: bool
    tool: str
    data: Any = None
    raw_text: str | None = None
    error: str | None = None
    status_code: int | None = None


def _parse_mcp_http_response(
    tool_name: str,
    response: httpx.Response,
) -> BoardSyncResult:
    """Parse Streamable HTTP MCP JSON or SSE JSON-RPC 2.0 response safely."""
    status_code = response.status_code
    if status_code >= 400:
        return BoardSyncResult(
            ok=False,
            tool=tool_name,
            error=f"HTTP {status_code}: {response.text[:300]}",
            status_code=status_code,
        )

    content_type = response.headers.get("content-type", "").lower()
    rpc_payload: dict[str, Any] | None = None

    try:
        if "text/event-stream" in content_type:
            for raw_line in response.text.splitlines():
                line = raw_line.strip()
                if not line.startswith("data:"):
                    continue
                data_str = line[len("data:") :].strip()
                if not data_str or data_str == "[DONE]":
                    continue
                parsed = json.loads(data_str)
                if isinstance(parsed, dict) and (
                    "result" in parsed or "error" in parsed
                ):
                    rpc_payload = parsed
                    break
        else:
            parsed = response.json()
            if isinstance(parsed, dict):
                rpc_payload = parsed
    except Exception as exc:
        return BoardSyncResult(
            ok=False,
            tool=tool_name,
            error=f"Failed to parse MCP response: {exc}",
            raw_text=response.text[:1000],
            status_code=status_code,
        )

    if rpc_payload is None:
        return BoardSyncResult(
            ok=False,
            tool=tool_name,
            error="Empty or unrecognized JSON-RPC payload from MCP endpoint",
            raw_text=response.text[:1000],
            status_code=status_code,
        )

    if "error" in rpc_payload and rpc_payload["error"] is not None:
        err = rpc_payload["error"]
        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
        return BoardSyncResult(
            ok=False,
            tool=tool_name,
            error=f"MCP JSON-RPC error: {msg}",
            status_code=status_code,
        )

    result = rpc_payload.get("result")
    if not isinstance(result, dict):
        return BoardSyncResult(
            ok=True,
            tool=tool_name,
            data=result,
            status_code=status_code,
        )

    raw_text: str | None = None
    content = result.get("content")
    if isinstance(content, list):
        text_parts = [
            item.get("text", "")
            for item in content
            if isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        ]
        if text_parts:
            raw_text = "\n".join(text_parts)

    if result.get("isError"):
        return BoardSyncResult(
            ok=False,
            tool=tool_name,
            raw_text=raw_text,
            error=raw_text or "MCP tool returned isError=true",
            status_code=status_code,
        )

    if "structuredContent" in result and result["structuredContent"] is not None:
        return BoardSyncResult(
            ok=True,
            tool=tool_name,
            data=result["structuredContent"],
            raw_text=raw_text,
            status_code=status_code,
        )

    data: Any = result
    if raw_text is not None:
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError:
            data = raw_text

    return BoardSyncResult(
        ok=True,
        tool=tool_name,
        data=data,
        raw_text=raw_text,
        status_code=status_code,
    )


class BoardMcpClient:
    """Read-only Streamable HTTP JSON-RPC 2.0 client for the contest leaderboard MCP."""

    def __init__(
        self,
        url: str | None = None,
        team_name: str | None = None,
        timeout: float = DEFAULT_BOARD_MCP_TIMEOUT,
    ) -> None:
        env_url = os.getenv("APEX_BOARD_MCP_URL", DEFAULT_BOARD_MCP_URL)
        self.url = (
            url if url is not None else env_url
        ).strip() or DEFAULT_BOARD_MCP_URL
        env_team = os.getenv("APEX_BOARD_TEAM_NAME")
        self.team_name = (
            team_name
            if team_name is not None
            else (env_team.strip() if env_team else None)
        )
        self.timeout = float(timeout)
        self._request_id = 0

    def _build_rpc_request(
        self, tool_name: str, arguments: dict[str, Any]
    ) -> tuple[dict[str, str], dict[str, Any]]:
        self._request_id += 1
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        body = {
            "jsonrpc": "2.0",
            "id": self._request_id,
            "method": "tools/call",
            "params": {
                "name": tool_name,
                "arguments": arguments,
            },
        }
        return headers, body

    def call_tool(
        self, tool_name: str, arguments: dict[str, Any] | None = None
    ) -> BoardSyncResult:
        """Synchronously invoke a read-only MCP tool; never raises network exceptions."""
        headers, body = self._build_rpc_request(tool_name, arguments or {})
        try:
            with httpx.Client(timeout=self.timeout) as client:
                response = client.post(self.url, headers=headers, json=body)
            return _parse_mcp_http_response(tool_name, response)
        except Exception as exc:
            return BoardSyncResult(
                ok=False,
                tool=tool_name,
                error=f"Board MCP request failed: {exc}",
            )

    async def acall_tool(
        self, tool_name: str, arguments: dict[str, Any] | None = None
    ) -> BoardSyncResult:
        """Asynchronously invoke a read-only MCP tool; never raises network exceptions."""
        headers, body = self._build_rpc_request(tool_name, arguments or {})
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(self.url, headers=headers, json=body)
            return _parse_mcp_http_response(tool_name, response)
        except Exception as exc:
            return BoardSyncResult(
                ok=False,
                tool=tool_name,
                error=f"Board MCP request failed: {exc}",
            )

    @staticmethod
    def _compact_args(kwargs: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in kwargs.items() if v is not None}

    def list_boards(self, **extra: Any) -> BoardSyncResult:
        return self.call_tool("ict_list_boards", self._compact_args(extra))

    async def alist_boards(self, **extra: Any) -> BoardSyncResult:
        return await self.acall_tool("ict_list_boards", self._compact_args(extra))

    def get_team(
        self,
        team_name: str | None = None,
        *,
        board_id: str | None = None,
        **extra: Any,
    ) -> BoardSyncResult:
        resolved_team = team_name if team_name is not None else self.team_name
        if not resolved_team:
            return BoardSyncResult(
                ok=False,
                tool="ict_get_team",
                error="team_name is required (pass explicitly or set APEX_BOARD_TEAM_NAME)",
            )
        args = self._compact_args({"team": resolved_team, **extra})
        return self.call_tool("ict_get_team", args)

    async def aget_team(
        self,
        team_name: str | None = None,
        *,
        board_id: str | None = None,
        **extra: Any,
    ) -> BoardSyncResult:
        resolved_team = team_name if team_name is not None else self.team_name
        if not resolved_team:
            return BoardSyncResult(
                ok=False,
                tool="ict_get_team",
                error="team_name is required (pass explicitly or set APEX_BOARD_TEAM_NAME)",
            )
        args = self._compact_args({"team": resolved_team, **extra})
        return await self.acall_tool("ict_get_team", args)

    def analyze_cutoff(
        self,
        *,
        board_id: str | None = None,
        rank: int | None = None,
        team: str | None = None,
        **extra: Any,
    ) -> BoardSyncResult:
        args = self._compact_args(
            {"boardId": board_id, "rank": rank, "team": team, **extra}
        )
        return self.call_tool("ict_analyze_cutoff", args)

    async def aanalyze_cutoff(
        self,
        *,
        board_id: str | None = None,
        rank: int | None = None,
        team: str | None = None,
        **extra: Any,
    ) -> BoardSyncResult:
        args = self._compact_args(
            {"boardId": board_id, "rank": rank, "team": team, **extra}
        )
        return await self.acall_tool("ict_analyze_cutoff", args)

    def analyze_problem(
        self,
        *,
        problem_name: str | None = None,
        problem_id: int | str | None = None,
        board_id: str | None = None,
        **extra: Any,
    ) -> BoardSyncResult:
        resolved_board = board_id
        if (
            resolved_board is None
            and isinstance(problem_name, str)
            and problem_name.strip()
        ):
            resolved_board = problem_name.strip().lower()
        args = self._compact_args({"boardId": resolved_board, **extra})
        return self.call_tool("ict_analyze_problem", args)

    async def aanalyze_problem(
        self,
        *,
        problem_name: str | None = None,
        problem_id: int | str | None = None,
        board_id: str | None = None,
        **extra: Any,
    ) -> BoardSyncResult:
        resolved_board = board_id
        if (
            resolved_board is None
            and isinstance(problem_name, str)
            and problem_name.strip()
        ):
            resolved_board = problem_name.strip().lower()
        args = self._compact_args({"boardId": resolved_board, **extra})
        return await self.acall_tool("ict_analyze_problem", args)


def _quantile(sorted_asc: list[float], q: float) -> float:
    """Linear-interpolation quantile on a non-empty ascending list."""
    n = len(sorted_asc)
    if n == 1:
        return sorted_asc[0]
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_asc[lo]
    frac = pos - lo
    return sorted_asc[lo] + frac * (sorted_asc[hi] - sorted_asc[lo])


def trim_outlier_tbest(
    scores: list[float],
) -> tuple[float | None, float | None, list[float]]:
    """Trim anomalous high-end outlier scores to obtain a clean reference leader.

    Returns ``(raw_leader, clean_leader, outliers)`` using IQR upper-fence and
    MAD-based modified Z-score (> 3.5) filtering on finite scores.
    """
    finite = [float(s) for s in scores if math.isfinite(s)]
    if not finite:
        return (None, None, [])

    asc = sorted(finite)
    raw_leader = asc[-1]
    if len(asc) < 4:
        return (raw_leader, raw_leader, [])

    q1 = _quantile(asc, 0.25)
    med = _quantile(asc, 0.50)
    q3 = _quantile(asc, 0.75)
    iqr = q3 - q1
    iqr_upper = q3 + 1.5 * iqr

    abs_devs = sorted(abs(x - med) for x in asc)
    mad = _quantile(abs_devs, 0.50)
    mean_ad = sum(abs_devs) / len(abs_devs)

    outliers: list[float] = []
    clean: list[float] = []

    for x in reversed(asc):
        is_outlier = False
        if x > med:
            if iqr > 0.0 and x > iqr_upper:
                is_outlier = True
            elif mad > 0.0 and (0.6745 * (x - med) / mad) > 3.5:
                is_outlier = True
            elif iqr == 0.0 and mad == 0.0 and mean_ad > 0.0:
                mod_z_fallback = (x - med) / (1.253314 * mean_ad)
                if mod_z_fallback > 3.5 and (x - q3) >= 3.0:
                    is_outlier = True

        if is_outlier:
            outliers.append(x)
        else:
            clean.append(x)

    clean_leader = clean[0] if clean else raw_leader
    return (raw_leader, clean_leader, outliers)


def determine_route_track(
    *,
    online_rank: int | None,
    min_w_bi_ratio: float | None,
    median_w_bi_ratio: float | None,
    vis_mean: float | None,
    est_hid: float | None,
) -> str:
    """Route an operator to its deterministic optimization track."""
    if (online_rank is None or online_rank > 60) or (
        median_w_bi_ratio is not None and median_w_bi_ratio < 0.75
    ):
        return "BASIC_ARCH"

    if (
        online_rank <= 20
        and vis_mean is not None
        and est_hid is not None
        and (vis_mean - est_hid) > 8.0
        and (min_w_bi_ratio is None or min_w_bi_ratio >= 0.90)
    ):
        return "BLIND_SPOT"

    if online_rank <= 20:
        return "FRAMEWORK_OPT"

    return "PARADIGM_SWAP"


def should_seal_large_bucket(
    size_band: str,
    w_bi_ratio: float | None,
    threshold: float = 0.95,
) -> bool:
    """Return True iff a LARGE bucket meets or exceeds the SUFFICIENT sealing threshold."""
    return (
        size_band.strip().upper() == "LARGE"
        and w_bi_ratio is not None
        and w_bi_ratio >= threshold
    )


def compute_bucket_priority(
    size_band: str,
    w_bi_ratio: float | None,
    current_level: str,
    *,
    custom_weight: float = 1.0,
) -> float:
    """Compute bucket scheduling priority with TINY/MED budget tilt and headroom scaling."""
    band_key = size_band.strip().upper()
    base_weight = _BASE_BAND_WEIGHTS.get(band_key, 1.0)

    level_key = current_level.strip().upper()
    level_mult = _LEVEL_MULTIPLIERS.get(level_key, 1.0)
    if level_mult <= 0.0:
        return 0.0

    effective_ratio = (
        0.5
        if (w_bi_ratio is None or not math.isfinite(w_bi_ratio))
        else max(0.0, w_bi_ratio)
    )
    headroom = 1.2 - min(effective_ratio, 1.15)
    weight = max(0.0, float(custom_weight)) if math.isfinite(custom_weight) else 1.0

    return round(base_weight * headroom * level_mult * weight, 6)


def compute_op_roi(
    *,
    main_best_score: float,
    leader_score_clean: float | None,
    target_cutoff: float | None,
    difficulty_weight: int,
    online_rank: int | None,
) -> float:
    """Compute expected weighted total-score ROI for allocating effort to an operator."""
    weight = max(1, int(difficulty_weight))
    score = float(main_best_score) if math.isfinite(main_best_score) else 0.0

    leader_gap: float | None = None
    if leader_score_clean is not None and math.isfinite(leader_score_clean):
        leader_gap = max(0.0, float(leader_score_clean) - score)

    cutoff_gap = 0.0
    if target_cutoff is not None and math.isfinite(target_cutoff):
        cutoff_gap = max(0.0, float(target_cutoff) - score)

    if leader_gap is not None:
        headroom = max(leader_gap, cutoff_gap)
    elif target_cutoff is not None and math.isfinite(target_cutoff):
        headroom = cutoff_gap
    else:
        headroom = max(0.0, 100.0 - score)

    base_gain = headroom * weight
    cutoff_urgency = 0.25 * cutoff_gap * weight

    top1_bonus = 0.0
    already_first = online_rank is not None and online_rank == 1
    if not already_first:
        close_by_gap = leader_gap is not None and 0.0 < leader_gap <= 10.0
        close_by_rank = (
            online_rank is not None
            and 2 <= online_rank <= 5
            and (leader_gap is None or leader_gap <= 15.0)
        )
        if close_by_gap or close_by_rank:
            top1_bonus = 10.0 * weight

    return round(base_gain + cutoff_urgency + top1_bonus, 4)


def compute_weighted_score_gap(
    *,
    live_main_score: float,
    target_score: float | None,
    leader_score_clean: float | None,
    difficulty_weight: int,
) -> float:
    """Compute ``difficulty_weight * (target_score - live_main_score)`` for global ROI scheduling."""
    weight = max(1, int(difficulty_weight))
    live = float(live_main_score) if math.isfinite(live_main_score) else 0.0
    if target_score is not None and math.isfinite(target_score):
        target = float(target_score)
    elif leader_score_clean is not None and math.isfinite(leader_score_clean):
        target = float(leader_score_clean)
    else:
        target = 100.0
    return round(weight * max(0.0, target - live), 4)


def default_soft_probe_cap(difficulty_weight: int) -> int | None:
    """Apply a soft probe cap for ×1 low-weight problems while prioritizing ×3/×2."""
    w = max(1, int(difficulty_weight))
    if w == 1:
        return 20
    return None


def fetch_cannjudge_problem_ranking(
    problem_object_id: str,
    *,
    team_name: str | None = None,
    user_id: str | None = None,
    base_url: str | None = None,
    max_pages: int = 10,
    timeout: float = 8.0,
) -> BoardSyncResult:
    """Read-only direct fetch of CANNJudge ``/api/problems/{objectId}/ranking`` (P0-2)."""
    oid = str(problem_object_id or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{24}", oid):
        return BoardSyncResult(
            ok=False, tool="cannjudge_ranking", error="invalid problem_object_id"
        )
    origin = (
        base_url or os.getenv("CANNJUDGE_BASE_URL", "https://cannjudge.cn")
    ).rstrip("/")
    scores: list[float] = []
    matched_score: float | None = None
    matched_rank: int | None = None
    top10_cutoff: float | None = None
    rank_cursor = 0
    team_low = (team_name or "").strip().lower()
    uid_clean = (user_id or "").strip()
    try:
        with httpx.Client(timeout=timeout, follow_redirects=False) as client:
            for page in range(1, max(1, int(max_pages)) + 1):
                url = f"{origin}/api/problems/{oid}/ranking?page={page}&size=100"
                resp = client.get(url, headers={"Accept": "application/json"})
                if resp.status_code == 429:
                    return BoardSyncResult(
                        ok=bool(scores),
                        tool="cannjudge_ranking",
                        status_code=429,
                        data=(
                            {
                                "problem_object_id": oid,
                                "scores": scores,
                                "leader_score": max(scores) if scores else None,
                                "target_cutoff": top10_cutoff,
                                **(
                                    {"main_best_score": matched_score}
                                    if matched_score is not None
                                    else {}
                                ),
                                **(
                                    {"online_rank": matched_rank}
                                    if matched_rank is not None
                                    else {}
                                ),
                            }
                            if scores
                            else None
                        ),
                        error="HTTP 429 rate limited",
                    )
                if resp.status_code != 200:
                    if page == 1:
                        return BoardSyncResult(
                            ok=False,
                            tool="cannjudge_ranking",
                            status_code=resp.status_code,
                            error=f"HTTP {resp.status_code}",
                        )
                    break
                payload = resp.json()
                rows = payload.get("rows") if isinstance(payload, dict) else None
                if not isinstance(rows, list) or not rows:
                    break
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    rank_cursor += 1
                    row_rank = (
                        int(row["rank"])
                        if isinstance(row.get("rank"), int) and row["rank"] > 0
                        else rank_cursor
                    )
                    rs = row.get("score")
                    score_val = (
                        float(rs)
                        if isinstance(rs, (int, float))
                        and not isinstance(rs, bool)
                        and math.isfinite(float(rs))
                        else None
                    )
                    if score_val is not None:
                        scores.append(score_val)
                        if top10_cutoff is None and row_rank >= 10:
                            top10_cutoff = score_val
                    user_obj = (
                        row.get("user") if isinstance(row.get("user"), dict) else {}
                    )
                    r_uid = str(row.get("user_id") or user_obj.get("_id") or "").strip()
                    r_name = (
                        str(
                            row.get("team_name")
                            or row.get("team")
                            or user_obj.get("username")
                            or user_obj.get("name")
                            or ""
                        )
                        .strip()
                        .lower()
                    )
                    if matched_score is None and score_val is not None:
                        if (uid_clean and r_uid == uid_clean) or (
                            team_low and r_name and r_name == team_low
                        ):
                            matched_score = score_val
                            matched_rank = row_rank
                try:
                    pages_total = int((payload or {}).get("pages") or 1)
                except (TypeError, ValueError):
                    pages_total = 1
                # Avoid hammering public ranking pages when no explicit user_id/team_name can match
                if not uid_clean and not team_low and top10_cutoff is not None:
                    break
                if page >= pages_total or (
                    matched_score is not None and top10_cutoff is not None
                ):
                    break
    except Exception as exc:
        return BoardSyncResult(ok=False, tool="cannjudge_ranking", error=str(exc))

    data: dict[str, Any] = {
        "problem_object_id": oid,
        "scores": scores,
        "leader_score": max(scores) if scores else None,
        "target_cutoff": top10_cutoff,
    }
    if matched_score is not None:
        data["main_best_score"] = matched_score
    if matched_rank is not None:
        data["online_rank"] = matched_rank
    return BoardSyncResult(ok=True, tool="cannjudge_ranking", data=data)
