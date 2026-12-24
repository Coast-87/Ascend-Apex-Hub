"""Bounded read-only tools enabling the Commander / Probe Analyst LLM to inspect real op code, diffs, and probes."""

from __future__ import annotations

import difflib
import json
import math
import tarfile
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.platform.models import ExperimentRun, OpSnapshot, OpState, ProbeRecord
from app.platform.snapshots import SnapshotStore
from app.platform.source_materialize import (
    _normalize_member_path,
    _strip_diff_prefix,
    apply_unified_diff_to_files,
    fetch_materialization_meta,
)

MAX_TOOL_OUTPUT_CHARS = 10_000
MAX_SLICE_LINES = 220
MAX_TAR_MEMBERS = 600
MAX_TAR_SINGLE_FILE_BYTES = 1_500_000
MAX_TAR_TOTAL_BYTES = 20_000_000
MAX_DIFF_LINES_PER_FILE = 2_000
MAX_PATTERN_LEN = 120

BRAIN_TOOL_SPECS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_snapshot_files",
            "description": "列出当前算子快照内的文件清单与行/字节大小（rev 留空优先取本地最新工作前沿 working_rev，否则取最新可用源码快照）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "rev": {
                        "type": "integer",
                        "description": "可选快照版本号（如 1）。",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_op_code_slice",
            "description": "读取算子源码指定文件片段，或按字面量关键字/函数名检索命中行及上下文（最多 220 行）。发修改指令前务必先核实真实代码！",
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "相对路径或文件名后缀（如 op_kernel/ctc_loss_v2.h 或 ctc_loss_v2.h）。",
                    },
                    "rev": {
                        "type": "integer",
                        "description": "可选快照版本号（留空优先读取本地工作前沿 working_rev 或最新源码快照，自动展开补丁链）。",
                    },
                    "pattern": {
                        "type": "string",
                        "description": "可选字面量搜索关键字或函数名（如 RunMediumFastMicro，忽略大小写）。",
                    },
                    "start_line": {
                        "type": "integer",
                        "description": "可选起始行号（1-based）。",
                    },
                    "end_line": {
                        "type": "integer",
                        "description": "可选结束行号（1-based）。",
                    },
                },
                "required": ["file_path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "diff_snapshots",
            "description": "查看两个快照版本之间的统一 diff（若 rev_a 本身是 .patch 快照且未指定 rev_b 可直接返回 patch 内容）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "rev_a": {"type": "integer", "description": "基准或补丁版本号。"},
                    "rev_b": {
                        "type": "integer",
                        "description": "可选对比目标版本号（若对比两份 tar.gz）。",
                    },
                    "file_filter": {
                        "type": "string",
                        "description": "可选文件名包含过滤。",
                    },
                },
                "required": ["rev_a"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_probe_table",
            "description": "查询当前算子的结构化探针历史表（得分、est_hid、去噪标记、结论），支持过滤掉 X-Ray 探针。",
            "parameters": {
                "type": "object",
                "properties": {
                    "non_xray_only": {
                        "type": "boolean",
                        "description": "是否仅返回候选评估探针（剔除 xray_/shape_bisect/node_noise）。",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "返回条数（1-30，默认 20）。",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_kb",
            "description": "检索当前空间最新已发布 Layer 1 知识库正文（含适用/禁用边界、code_fingerprint、证据等级与硬禁标记）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "检索关键词（算子名、瓶颈名、机制或错误码）。",
                    },
                    "archetype": {
                        "type": "string",
                        "description": "可选算子画像（如 TINY_BOUND/MEMORY_BOUND/COMPUTE_BOUND）。",
                    },
                    "dominant_pipe": {
                        "type": "string",
                        "description": "可选主导流水线（vec/mte2/mte3/scalar/mac）。",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "返回条数（1-12，默认 6）。",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_run_telemetry",
            "description": "查看当前算子最近或指定 ExperimentRun 的四组 PMU 摘要、硬门禁结果、local_proxy 与线上 score/hv 偏差及精炼报错。",
            "parameters": {
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "string",
                        "description": "可选指定实验 run_id（UUID）。",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "返回条数（1-10，默认 5）。",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_roi_ranking",
            "description": "查询全空间 10 道题的实时冲榜 ROI 优先级榜（按 距榜首×难度权重 排序），包含排名、最高分、榜首分、瓶颈画像、已封口 LARGE 桶与停滞状态。",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "返回条数（1-20，默认 10）。",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_active_orders",
            "description": "查询当前活跃或待审批的指挥工单（CommandCenterTask），用于核对哪些算子已有工单在跑、谁已认领以及是否存在阻塞项。",
            "parameters": {
                "type": "object",
                "properties": {
                    "op_slug": {
                        "type": "string",
                        "description": "可选按算子过滤。",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "返回条数（1-25，默认 15）。",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_compute_and_judge_health",
            "description": "查询 910B NPU 算力池在线/空闲状态、评测排队数、主号/探针提测通道配额及在线活跃租约。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_kb_curation_queue",
            "description": "查询 L3 KB Curator 知识策划队列（待审/处理中的跨算子泛化、结构化蒸馏、冲突拆分或失效降级提案）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "op_slug": {
                        "type": "string",
                        "description": "可选按算子过滤。",
                    },
                    "status": {
                        "type": "string",
                        "description": "可选状态过滤（pending/processing/approved/dismissed，默认 pending）。",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "返回条数（1-20，默认 10）。",
                    },
                },
            },
        },
    },
]

GLOBAL_BRAIN_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "get_roi_ranking",
        "list_active_orders",
        "get_compute_and_judge_health",
        "query_kb_curation_queue",
        "query_kb",
    }
)


def get_brain_tool_specs(
    allowed_names: set[str] | frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """Return all or a role-scoped subset of read-only brain tool specifications."""
    if not allowed_names:
        return list(BRAIN_TOOL_SPECS)
    return [
        spec
        for spec in BRAIN_TOOL_SPECS
        if spec.get("function", {}).get("name") in allowed_names
    ]


GLOBAL_BRAIN_TOOL_SPECS: list[dict[str, Any]] = get_brain_tool_specs(
    GLOBAL_BRAIN_TOOL_NAMES
)


def is_xray_probe(probe_kind: str | None, target_signature: str | None) -> bool:
    """Single source of truth identifying X-Ray / noise-baseline probes across Brain, Commander, and Probe Ledger."""
    kind = (probe_kind or "").strip().lower()
    if kind in {"shape_bisect", "node_noise"}:
        return True
    s = (target_signature or "").strip().lower()
    return s.startswith(("xray_", "xray:")) or "_100ms" in s


def _safe_int_arg(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(float(value)):
        return None
    return int(value)


def _clamp_json(payload: dict[str, Any], max_chars: int = MAX_TOOL_OUTPUT_CHARS) -> str:
    """Guarantee valid JSON output within max_chars by trimming large strings or list tails."""
    raw = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    if len(raw) <= max_chars:
        return raw
    slim = dict(payload)
    slim["_truncated"] = True
    for k in ("content", "diff", "matches"):
        if k in slim and isinstance(slim[k], str) and len(slim[k]) > 600:
            raw = json.dumps(slim, ensure_ascii=False, allow_nan=False)
            budget = max(300, max_chars - (len(raw) - len(slim[k])) - 80)
            slim[k] = slim[k][:budget] + "\n...[truncated]"
            raw = json.dumps(slim, ensure_ascii=False, allow_nan=False)
            if len(raw) <= max_chars:
                return raw
    for k in (
        "files",
        "probes",
        "snapshots",
        "hit_lines",
        "items",
        "runs",
        "ops",
        "orders",
        "nodes",
    ):
        if k in slim and isinstance(slim[k], list):
            while (
                slim[k]
                and len(json.dumps(slim, ensure_ascii=False, allow_nan=False))
                > max_chars
            ):
                slim[k] = slim[k][: max(0, len(slim[k]) // 2)]
    final_raw = json.dumps(slim, ensure_ascii=False, allow_nan=False)
    if len(final_raw) <= max_chars:
        return final_raw
    return json.dumps(
        {"_truncated": True, "error": "输出超过单次工具上限"}, ensure_ascii=False
    )


def _select_tar_snapshot_meta(
    session: Session, space_id: UUID, op_slug: str, rev: int | None
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    stmt = select(OpSnapshot).where(
        OpSnapshot.space_id == space_id, OpSnapshot.op_slug == op_slug
    )
    all_snaps = list(
        session.scalars(stmt.order_by(OpSnapshot.rev.desc()).limit(20)).all()
    )
    op_state = session.scalar(
        select(OpState).where(OpState.space_id == space_id, OpState.op_slug == op_slug)
    )
    lf = (
        (op_state.dossier_json or {}).get("local_frontier")
        if op_state is not None and isinstance(op_state.dossier_json, dict)
        else None
    )
    working_rev = (
        int(lf["working_rev"])
        if isinstance(lf, dict)
        and isinstance(lf.get("working_rev"), int)
        and not isinstance(lf.get("working_rev"), bool)
        else None
    )
    working_opt_tag = (
        str(lf.get("opt_tag") or "").strip()[:64] if isinstance(lf, dict) else ""
    )
    op_base_rev = (
        int(getattr(op_state, "base_rev", 0) or 0) if op_state is not None else 0
    )
    working_rev_fresh = working_rev is not None and working_rev >= op_base_rev
    snap_list = [
        {
            "rev": s.rev,
            "is_golden": bool(s.is_golden),
            "is_working_frontier": working_rev_fresh and s.rev == working_rev,
            "kind": "tar" if (s.archive_path or "").endswith(".tar.gz") else "patch",
            "summary": (s.summary or "")[:80],
        }
        for s in all_snaps[:10]
    ]
    target: OpSnapshot | None = None
    if rev is not None:
        target = session.scalar(stmt.where(OpSnapshot.rev == int(rev)))
    else:
        if working_rev_fresh and working_rev is not None:
            target = session.scalar(stmt.where(OpSnapshot.rev == working_rev))
        if target is None:
            for sn in all_snaps:
                if (sn.archive_path or "").endswith(".tar.gz"):
                    target = sn
                    break
        if target is None and all_snaps:
            target = all_snaps[0]
    if target is None:
        return None, snap_list
    is_tar = (target.archive_path or "").endswith(".tar.gz")
    mat_meta: dict[str, Any] = {}
    if not is_tar:
        mat_meta = fetch_materialization_meta(session, space_id, op_slug, target)
    return (
        {
            "rev": target.rev,
            "parent_rev": target.parent_rev,
            "is_golden": bool(target.is_golden),
            "is_working_frontier": working_rev_fresh and target.rev == working_rev,
            "opt_tag": (
                working_opt_tag
                if working_rev_fresh and target.rev == working_rev
                else ""
            ),
            "archive_path": target.archive_path or "",
            "patch_text": target.patch_text or "",
            "summary": target.summary or "",
            "base_archive_path": str(mat_meta.get("base_archive_path") or ""),
            "patch_chain": list(mat_meta.get("patch_chain") or []),
        },
        snap_list,
    )


def _extract_patch_path_states(
    patch_chain: list[str],
) -> tuple[list[str], set[str], set[str]]:
    """Return (active_patched_paths, added_paths, deleted_paths) across the ordered patch chain."""
    states: dict[str, str] = {}
    order: list[str] = []
    for patch_text in patch_chain:
        if not isinstance(patch_text, str) or not patch_text.strip():
            continue
        lines = patch_text.splitlines()
        for idx, line in enumerate(lines):
            if (
                line.startswith("--- ")
                and idx + 1 < len(lines)
                and lines[idx + 1].startswith("+++ ")
            ):
                raw_old = line[4:].strip().split("\t", 1)[0].strip()
                raw_new = lines[idx + 1][4:].strip().split("\t", 1)[0].strip()
                old_p = _strip_diff_prefix(line[4:])
                new_p = _strip_diff_prefix(lines[idx + 1][4:])
                if raw_new == "/dev/null" and old_p:
                    states[old_p] = "deleted"
                elif raw_old == "/dev/null" and new_p:
                    states[new_p] = "added"
                    if new_p not in order:
                        order.append(new_p)
                else:
                    target = new_p or old_p
                    if target:
                        if states.get(target) != "added":
                            states[target] = "modified"
                        if target not in order:
                            order.append(target)
    active = [p for p in order if states.get(p) in {"added", "modified"}]
    added = {p for p, st in states.items() if st == "added"}
    deleted = {p for p, st in states.items() if st == "deleted"}
    return active, added, deleted


def _normalize_member_name(name: str) -> str:
    return _normalize_member_path(name)


def _open_tar_members(
    store: SnapshotStore, space_id: UUID, op_slug: str, archive_path: str
) -> tuple[Path | None, str]:
    if not archive_path or not archive_path.endswith(".tar.gz"):
        return None, "当前快照不是 tar.gz 源码包"
    expected_prefix = f"{space_id}/{op_slug}/"
    if not archive_path.startswith(expected_prefix):
        return None, "快照归档路径与当前空间/题目不匹配"
    try:
        full_path = store._resolve_within_root(archive_path)
    except ValueError as exc:
        return None, f"非法快照路径: {exc}"
    if not full_path.exists():
        return None, f"快照文件不存在: {archive_path}"
    return full_path, ""


def _read_tar_text_files(tar_path: Path, *, max_files: int = 80) -> dict[str, str]:
    files: dict[str, str] = {}
    total_bytes = 0
    seen_members = 0
    with tarfile.open(tar_path, "r:gz") as tf:
        for member in tf:
            seen_members += 1
            if seen_members > MAX_TAR_MEMBERS:
                break
            if (
                not member.isfile()
                or member.size <= 0
                or member.size > MAX_TAR_SINGLE_FILE_BYTES
            ):
                continue
            norm = _normalize_member_name(member.name)
            if not norm or ".." in Path(norm).parts:
                continue
            fobj = tf.extractfile(member)
            if fobj is None:
                continue
            data = fobj.read(MAX_TAR_SINGLE_FILE_BYTES + 1)
            if len(data) > MAX_TAR_SINGLE_FILE_BYTES or b"\x00" in data[:1024]:
                continue
            total_bytes += len(data)
            if total_bytes > MAX_TAR_TOTAL_BYTES:
                break
            files[norm] = data.decode("utf-8", errors="replace")
            if len(files) >= max_files:
                break
    return files


def _find_matching_member_and_read(
    tar_path: Path, query_path: str
) -> tuple[str | None, list[str] | None, str]:
    q = _normalize_member_name(query_path).lower()
    if not q:
        return None, None, "缺少有效 file_path"
    exact_name: str | None = None
    exact_data: bytes | None = None
    suffix_name: str | None = None
    suffix_data: bytes | None = None
    seen_members = 0
    with tarfile.open(tar_path, "r:gz") as tf:
        for m in tf:
            seen_members += 1
            if seen_members > MAX_TAR_MEMBERS:
                break
            if not m.isfile() or m.size > MAX_TAR_SINGLE_FILE_BYTES:
                continue
            norm = _normalize_member_name(m.name)
            if not norm or ".." in Path(norm).parts:
                continue
            low = norm.lower()
            is_exact = low == q
            is_suffix = low.endswith("/" + q)
            if not (is_exact or is_suffix):
                continue
            fobj = tf.extractfile(m)
            if fobj is None:
                continue
            raw = fobj.read(MAX_TAR_SINGLE_FILE_BYTES + 1)
            if len(raw) > MAX_TAR_SINGLE_FILE_BYTES:
                return (
                    None,
                    None,
                    f"文件过大 (>{MAX_TAR_SINGLE_FILE_BYTES} B)，超出只读限制",
                )
            if b"\x00" in raw[:1024]:
                return None, None, "目标文件是二进制文件"
            if is_exact:
                exact_name, exact_data = norm, raw
                break
            if suffix_name is None:
                suffix_name, suffix_data = norm, raw
    chosen_name = exact_name or suffix_name
    chosen_data = exact_data if exact_name is not None else suffix_data
    if chosen_name is None or chosen_data is None:
        return None, None, f"快照中未找到文件 '{query_path}'"
    return chosen_name, chosen_data.decode("utf-8", errors="replace").splitlines(), ""


def _filter_unified_diff(diff_txt: str, file_filter: str) -> str:
    if not file_filter:
        return diff_txt
    if "diff --git " in diff_txt:
        parts = diff_txt.split("diff --git ")
        kept = [p for p in parts[1:] if file_filter in p.split("\n", 1)[0].lower()]
        return "".join("diff --git " + p for p in kept)
    # Handle plain unified diffs ("--- a/path\n+++ b/path")
    chunks: list[str] = []
    cur: list[str] = []
    for line in diff_txt.splitlines(keepends=True):
        if line.startswith("--- ") and cur:
            chunks.append("".join(cur))
            cur = [line]
        else:
            cur.append(line)
    if cur:
        chunks.append("".join(cur))
    kept_chunks = []
    for ch in chunks:
        header = "\n".join(ch.splitlines()[:2]).lower()
        if file_filter in header:
            kept_chunks.append(ch)
    return "".join(kept_chunks)


def _handle_list_snapshot_files(
    snap_meta: dict[str, Any] | None,
    snap_list: list[dict[str, Any]],
    space_id: UUID,
    op_slug: str,
    store: SnapshotStore,
) -> dict[str, Any]:
    if snap_meta is None:
        return {"snapshots": snap_list, "files": [], "error": "未找到可用快照"}
    is_tar = str(snap_meta.get("archive_path") or "").endswith(".tar.gz")
    effective_tar_rel = (
        str(snap_meta["archive_path"])
        if is_tar
        else str(snap_meta.get("base_archive_path") or "")
    )
    patch_chain = list(snap_meta.get("patch_chain") or [])
    if not effective_tar_rel.endswith(".tar.gz"):
        return {
            "snapshots": snap_list,
            "selected_rev": snap_meta["rev"],
            "note": "该版本是 patch 快照且缺少基线 tar.gz，可调用 diff_snapshots 查看改动。",
            "files": [],
        }
    tar_path, err = _open_tar_members(store, space_id, op_slug, effective_tar_rel)
    if err or tar_path is None:
        return {"snapshots": snap_list, "error": err}
    patched_paths, added_paths, deleted_paths = (
        _extract_patch_path_states(patch_chain) if not is_tar else ([], set(), set())
    )
    patched_set = set(patched_paths)
    files: list[dict[str, Any]] = []
    present_paths: set[str] = set()
    seen = 0
    with tarfile.open(tar_path, "r:gz") as tf:
        for m in tf:
            seen += 1
            if seen > MAX_TAR_MEMBERS:
                break
            if not m.isfile():
                continue
            norm = _normalize_member_name(m.name)
            if norm and ".." not in Path(norm).parts:
                if norm in deleted_paths:
                    continue
                present_paths.add(norm)
                item: dict[str, Any] = {"path": norm, "bytes": m.size}
                if norm in patched_set:
                    item["patched"] = True
                files.append(item)
    for added in patched_paths:
        if (
            added in added_paths
            and added not in present_paths
            and added not in deleted_paths
        ):
            files.append({"path": added, "bytes": None, "patched": True, "added": True})
    files.sort(key=lambda x: (0 if x.get("patched") else 1, x["path"]))
    return {
        "snapshots": snap_list,
        "selected_rev": snap_meta["rev"],
        "is_golden": bool(snap_meta["is_golden"]),
        "is_working_frontier": bool(snap_meta.get("is_working_frontier")),
        **({"opt_tag": snap_meta["opt_tag"]} if snap_meta.get("opt_tag") else {}),
        **({"patched_files": patched_paths[:20]} if patched_paths else {}),
        **({"deleted_files": sorted(deleted_paths)[:20]} if deleted_paths else {}),
        "file_count": len(files),
        "files": files[:80],
    }


def _handle_read_code_slice(
    snap_meta: dict[str, Any] | None,
    space_id: UUID,
    op_slug: str,
    args: dict[str, Any],
    store: SnapshotStore,
) -> dict[str, Any]:
    file_path = str(args.get("file_path") or "").strip()
    if not file_path:
        return {"error": "缺少 file_path"}
    if snap_meta is None:
        return {"error": "未找到可用源码快照"}
    is_tar = str(snap_meta.get("archive_path") or "").endswith(".tar.gz")
    effective_tar_rel = (
        str(snap_meta["archive_path"])
        if is_tar
        else str(snap_meta.get("base_archive_path") or "")
    )
    patch_chain = list(snap_meta.get("patch_chain") or [])
    tar_path, err = _open_tar_members(store, space_id, op_slug, effective_tar_rel)
    if err or tar_path is None:
        return {"error": err or "请选择可用源码快照版本号"}

    norm_name, lines, r_err = _find_matching_member_and_read(tar_path, file_path)
    if not is_tar and patch_chain:
        patched_paths, added_paths, deleted_paths = _extract_patch_path_states(
            patch_chain
        )
        q_low = _normalize_member_name(file_path).lower()
        # Reject deleted files explicitly
        if norm_name is not None and norm_name in deleted_paths:
            return {
                "error": f"文件 '{norm_name}' 已在快照 rev={snap_meta['rev']} 中被删除"
            }
        # Only fall back to patch-added files when base tar returned not-found (never swallow binary/oversize errors!)
        is_not_found_err = bool(r_err) and "未找到文件" in r_err
        if norm_name is None and is_not_found_err:
            for cand in deleted_paths:
                c_low = cand.lower()
                if c_low == q_low or c_low.endswith("/" + q_low):
                    return {
                        "error": f"文件 '{cand}' 已在快照 rev={snap_meta['rev']} 中被删除"
                    }
            exact_cand = next(
                (c for c in patched_paths if c in added_paths and c.lower() == q_low),
                None,
            )
            suffix_cand = next(
                (
                    c
                    for c in patched_paths
                    if c in added_paths and c.lower().endswith("/" + q_low)
                ),
                None,
            )
            matched_added = exact_cand or suffix_cand
            if matched_added is not None:
                norm_name = matched_added
                lines = []
                r_err = ""
        if norm_name is not None and not r_err:
            base_map = {norm_name: "\n".join(lines or [])}
            for patch_txt in patch_chain:
                if isinstance(patch_txt, str) and patch_txt.strip():
                    if "\x00" in patch_txt:
                        return {"error": "补丁包含非法空字节，拒绝展开"}
                    base_map = apply_unified_diff_to_files(
                        base_map,
                        patch_txt,
                        allowed_paths={norm_name},
                        max_file_bytes=MAX_TAR_TOTAL_BYTES,
                    )
                    cur_val = base_map.get(norm_name, "")
                    if "\x00" in cur_val:
                        return {"error": "目标文件补丁展开后包含二进制空字节"}
                    if (
                        len(cur_val.encode("utf-8", errors="ignore"))
                        > MAX_TAR_SINGLE_FILE_BYTES
                    ):
                        return {
                            "error": f"文件补丁展开后过大 (>{MAX_TAR_SINGLE_FILE_BYTES} B)，超出只读限制"
                        }
            lines = base_map.get(norm_name, "").splitlines()
    if r_err or norm_name is None or lines is None:
        return {
            "error": r_err or f"快照 rev={snap_meta['rev']} 中未找到文件 '{file_path}'"
        }

    total_lines = len(lines)
    pattern = str(args.get("pattern") or "").strip()
    if len(pattern) > MAX_PATTERN_LEN:
        return {"error": f"pattern 长度超出限制（最多 {MAX_PATTERN_LEN} 字符）"}
    start_int = _safe_int_arg(args.get("start_line"))
    end_int = _safe_int_arg(args.get("end_line"))

    if pattern:
        # Safe literal case-insensitive search (zero ReDoS risk); restrict window if start/end given
        lo_bound = max(0, (start_int or 1) - 1)
        hi_bound = min(total_lines, end_int if end_int is not None else total_lines)
        if lo_bound >= hi_bound:
            lo_bound, hi_bound = 0, total_lines
        needle = pattern.lower()
        hit_indices = [
            i for i in range(lo_bound, hi_bound) if needle in lines[i].lower()
        ]
        if not hit_indices:
            return {
                "rev": snap_meta["rev"],
                "file": norm_name,
                "total_lines": total_lines,
                "hit_count": 0,
                "matches": "",
            }
        ranges: list[tuple[int, int]] = []
        for idx in hit_indices[:4]:
            lo = max(0, idx - 6)
            hi = min(total_lines, idx + 28)
            if ranges and lo <= ranges[-1][1]:
                ranges[-1] = (ranges[-1][0], max(ranges[-1][1], hi))
            else:
                ranges.append((lo, hi))
        chunks: list[str] = []
        emitted = 0
        for lo, hi in ranges:
            if emitted >= MAX_SLICE_LINES:
                break
            hi = min(hi, lo + (MAX_SLICE_LINES - emitted))
            body = "\n".join(f"{i + 1}: {lines[i]}" for i in range(lo, hi))
            chunks.append(f"--- L{lo + 1}-L{hi} ---\n{body}")
            emitted += hi - lo
        return {
            "rev": snap_meta["rev"],
            "file": norm_name,
            "total_lines": total_lines,
            "hit_count": len(hit_indices),
            "hit_lines": [i + 1 for i in hit_indices[:40]],
            "matches": "\n".join(chunks),
        }

    if total_lines == 0:
        return {
            "rev": snap_meta["rev"],
            "file": norm_name,
            "total_lines": 0,
            "range": [0, 0],
            "content": "",
        }
    s_ln = max(1, min(total_lines, start_int if start_int is not None else 1))
    e_ln = (
        max(s_ln, min(total_lines, end_int))
        if end_int is not None
        else min(total_lines, s_ln + MAX_SLICE_LINES - 1)
    )
    if e_ln - s_ln + 1 > MAX_SLICE_LINES:
        e_ln = s_ln + MAX_SLICE_LINES - 1
    content = "\n".join(f"{i}: {lines[i - 1]}" for i in range(s_ln, e_ln + 1))
    return {
        "rev": snap_meta["rev"],
        "file": norm_name,
        "total_lines": total_lines,
        "range": [s_ln, e_ln],
        "content": content,
    }


def _handle_diff_snapshots(
    snap_a: dict[str, Any] | None,
    snap_b: dict[str, Any] | None,
    rev_a_int: int,
    rev_b_int: int | None,
    space_id: UUID,
    op_slug: str,
    file_filter: str,
    store: SnapshotStore,
) -> dict[str, Any]:
    if snap_a is None:
        return {"error": f"快照 rev={rev_a_int} 不存在"}
    if rev_b_int is None:
        if snap_a["patch_text"]:
            return {
                "rev_a": snap_a["rev"],
                "parent_rev": snap_a["parent_rev"],
                "summary": snap_a["summary"][:160],
                "diff": _filter_unified_diff(snap_a["patch_text"], file_filter),
            }
        return {"error": "对比 tar.gz 快照需同时指定 rev_b"}

    if snap_b is None:
        return {"error": f"快照 rev={rev_b_int} 不存在"}
    if snap_b["patch_text"] and snap_b["parent_rev"] == snap_a["rev"]:
        return {
            "rev_a": snap_a["rev"],
            "rev_b": snap_b["rev"],
            "summary": snap_b["summary"][:160],
            "diff": _filter_unified_diff(snap_b["patch_text"], file_filter),
        }
    pa, ea = _open_tar_members(store, space_id, op_slug, snap_a["archive_path"])
    pb, eb = _open_tar_members(store, space_id, op_slug, snap_b["archive_path"])
    if ea or eb or pa is None or pb is None:
        return {"error": ea or eb or "快照文件缺失（若为 patch 版本请仅传 rev_a）"}
    fa = _read_tar_text_files(pa)
    fb = _read_tar_text_files(pb)
    diffs: list[str] = []
    for key in sorted(set(fa) | set(fb)):
        if file_filter and file_filter not in key.lower():
            continue
        ta = fa.get(key, "")
        tb = fb.get(key, "")
        if ta == tb:
            continue
        la = ta.splitlines()
        lb = tb.splitlines()
        if len(la) > MAX_DIFF_LINES_PER_FILE or len(lb) > MAX_DIFF_LINES_PER_FILE:
            diffs.append(
                f"--- {key}: 文件行数过多 ({len(la)} vs {len(lb)})，已跳过自动 diff"
            )
            continue
        ud = list(
            difflib.unified_diff(
                la,
                lb,
                fromfile=f"rev{snap_a['rev']}/{key}",
                tofile=f"rev{snap_b['rev']}/{key}",
                n=2,
                lineterm="",
            )
        )
        if ud:
            diffs.append("\n".join(ud))
        if sum(len(x) for x in diffs) >= MAX_TOOL_OUTPUT_CHARS:
            break
    return {
        "rev_a": snap_a["rev"],
        "rev_b": snap_b["rev"],
        "changed_files": len(diffs),
        "diff": "\n".join(diffs) if diffs else "(无代码差异)",
    }


def _handle_query_probes(
    session: Session, space_id: UUID, op_slug: str, args: dict[str, Any]
) -> dict[str, Any]:
    non_xray = bool(args.get("non_xray_only", False))
    raw_lim = _safe_int_arg(args.get("limit"))
    limit = max(1, min(30, raw_lim if raw_lim is not None else 20))
    stmt = select(ProbeRecord).where(
        ProbeRecord.space_id == space_id, ProbeRecord.op_slug == op_slug
    )
    if non_xray:
        stmt = stmt.where(
            ProbeRecord.probe_kind.not_in(("shape_bisect", "node_noise")),
            ~ProbeRecord.target_signature.ilike("xray_%"),
            ~ProbeRecord.target_signature.ilike("xray:%"),
            ~ProbeRecord.target_signature.ilike("%_100ms%"),
        )
    rows = list(
        session.scalars(
            stmt.order_by(ProbeRecord.created_at.desc()).limit(limit * 2)
        ).all()
    )
    if non_xray:
        rows = [r for r in rows if not is_xray_probe(r.probe_kind, r.target_signature)]
    rows = rows[:limit]
    return {
        "op_slug": op_slug,
        "count": len(rows),
        "probes": [
            {
                "sig": r.target_signature,
                "kind": r.probe_kind,
                "status": r.status,
                "score": round(float(r.score), 2) if r.score is not None else None,
                "est_hid": round(float(r.est_hid), 2)
                if r.est_hid is not None
                else None,
                "noise": r.node_noise_tag,
                "conclusion": (r.conclusion or "")[:200],
                "at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ],
    }


def _handle_query_kb(
    session: Session, space_id: UUID, op_slug: str, args: dict[str, Any]
) -> dict[str, Any]:
    from app.publisher.schemas import SearchContext, SearchRequest
    from app.publisher.search import rank_entries
    from app.publisher.service import get_head, load_snapshot

    head = get_head(session, space_id)
    if head.head_seq <= 0:
        return {"release": 0, "items": [], "message": "尚无已发布 Layer 1 知识版本"}
    entries = load_snapshot(session, space_id, release_seq=head.head_seq)
    if not entries:
        return {"release": head.head_seq, "items": []}
    raw_lim = _safe_int_arg(args.get("limit"))
    limit = max(1, min(12, raw_lim if raw_lim is not None else 6))
    parts = [
        str(args.get("query") or "").strip(),
        str(args.get("archetype") or "").strip().replace("_", " "),
        str(args.get("dominant_pipe") or "").strip(),
    ]
    q_text = " ".join(p for p in parts if p).strip() or op_slug
    res = rank_entries(
        entries,
        SearchRequest(
            release=head.head_seq,
            query=q_text[:300],
            context=SearchContext(soc="Ascend910B", arch="dav_c220"),
            limit=limit,
        ),
    )
    items: list[dict[str, Any]] = []
    for hit in res.items:
        p = hit.entry.payload if isinstance(hit.entry.payload, dict) else {}
        claim = p.get("claim") if isinstance(p.get("claim"), dict) else {}
        items.append(
            {
                "entry_id": str(hit.entry.entry_id),
                "grade": hit.entry.grade,
                "enforcement": hit.entry.enforcement,
                "scope_match": hit.scope_match,
                "category": p.get("category"),
                "statement": str(claim.get("statement") or "")[:240],
                "when_to_apply": str(p.get("when_to_apply") or p.get("boundary") or "")[
                    :180
                ],
                "when_not_to_apply": str(p.get("when_not_to_apply") or "")[:180],
                "has_fingerprint": bool(p.get("code_fingerprint")),
            }
        )
    return {"release": head.head_seq, "count": len(items), "items": items}


def _handle_inspect_run_telemetry(
    session: Session, space_id: UUID, op_slug: str, args: dict[str, Any]
) -> dict[str, Any]:
    raw_run_id = str(args.get("run_id") or "").strip()
    raw_lim = _safe_int_arg(args.get("limit"))
    limit = max(1, min(10, raw_lim if raw_lim is not None else 5))
    stmt = select(ExperimentRun).where(
        ExperimentRun.space_id == space_id,
        ExperimentRun.op_slug == op_slug,
    )
    if raw_run_id:
        try:
            stmt = stmt.where(ExperimentRun.id == UUID(raw_run_id))
        except ValueError:
            return {"error": "run_id 不是合法 UUID"}
    rows = list(
        session.scalars(
            stmt.order_by(ExperimentRun.created_at.desc()).limit(limit)
        ).all()
    )
    runs_out: list[dict[str, Any]] = []
    for r in rows:
        pmu = (
            {
                k: v
                for k, v in (r.pmu_summary_json or {}).items()
                if not str(k).startswith("_")
            }
            if isinstance(r.pmu_summary_json, dict)
            else {}
        )
        runs_out.append(
            {
                "run_id": str(r.id),
                "base_rev": r.base_rev,
                "level": r.level,
                "strategy_tag": r.strategy_tag,
                "mechanism_tags": list(getattr(r, "mechanism_tags_json", None) or [])[
                    :8
                ],
                "hypothesis": (r.hypothesis or "")[:180],
                "local_proxy": r.local_proxy,
                "probe_median_score": r.probe_median_score,
                "est_hid": r.est_hid,
                "hv": r.hv,
                "guard_passed": r.guard_passed,
                "accuracy_passed": r.accuracy_passed,
                "sanitizer_passed": r.sanitizer_passed,
                "decision": r.decision,
                "next_action": r.next_action,
                "is_counterexample": bool(r.is_counterexample),
                "fail_reason": (r.fail_reason or "")[:200],
                "pmu_summary": pmu,
                "at": r.created_at.isoformat() if r.created_at else None,
            }
        )
    return {"op_slug": op_slug, "count": len(runs_out), "runs": runs_out}


def _handle_get_roi_ranking(
    session: Session, space_id: UUID, args: dict[str, Any]
) -> dict[str, Any]:
    from app.platform.models import OpBucket, OpConfig, OpState
    from app.platform.ranking import compute_weighted_score_gap

    limit_raw = _safe_int_arg(args.get("limit"))
    limit = max(1, min(20, limit_raw if limit_raw is not None else 10))
    configs = session.scalars(
        select(OpConfig).where(OpConfig.space_id == space_id).order_by(OpConfig.op_slug)
    ).all()
    states = {
        st.op_slug: st
        for st in session.scalars(
            select(OpState).where(OpState.space_id == space_id)
        ).all()
    }
    buckets_by_op: dict[str, list[OpBucket]] = {}
    for b in session.scalars(
        select(OpBucket).where(OpBucket.space_id == space_id)
    ).all():
        buckets_by_op.setdefault(b.op_slug, []).append(b)
    ops_out: list[dict[str, Any]] = []
    for cfg in configs:
        st = states.get(cfg.op_slug)
        if st is None:
            continue
        leader = (
            st.leader_score_clean
            if st.leader_score_clean is not None
            else st.leader_score
        )
        wgap = compute_weighted_score_gap(
            live_main_score=st.main_best_score,
            target_score=st.target_cutoff,
            leader_score_clean=st.leader_score_clean,
            difficulty_weight=cfg.difficulty_weight,
        )
        raw_gap = (
            round(max(0.0, float(leader) - float(st.main_best_score or 0.0)), 2)
            if leader is not None
            else None
        )
        op_buckets = buckets_by_op.get(cfg.op_slug, [])
        large_sealed = any(
            (b.size_band or "").upper() == "LARGE"
            and (b.status or "").upper() in {"SUFFICIENT", "SEALED"}
            for b in op_buckets
        )
        ops_out.append(
            {
                "op_slug": cfg.op_slug,
                "display_name": cfg.display_name,
                "difficulty_weight": cfg.difficulty_weight,
                "online_rank": st.online_rank,
                "main_best_score": round(float(st.main_best_score or 0.0), 2),
                "leader_score": round(float(leader), 2) if leader is not None else None,
                "score_gap": raw_gap,
                "weighted_gap": round(wgap, 2),
                "archetype": st.archetype,
                "route_track": st.route_track,
                "bench_mode": st.bench_mode,
                "large_sealed": large_sealed,
                "base_rev": st.base_rev,
            }
        )
    ops_out.sort(
        key=lambda item: (
            -float(item["weighted_gap"]),
            -(item["score_gap"] if item["score_gap"] is not None else -1.0),
            item["op_slug"],
        )
    )
    return {"count": len(ops_out[:limit]), "ops": ops_out[:limit]}


def _handle_list_active_orders(
    session: Session, space_id: UUID, args: dict[str, Any]
) -> dict[str, Any]:
    from app.platform.models import CommandCenterTask

    limit_raw = _safe_int_arg(args.get("limit"))
    limit = max(1, min(25, limit_raw if limit_raw is not None else 15))
    op_filter = str(args.get("op_slug") or "").strip()
    stmt = select(CommandCenterTask).where(
        CommandCenterTask.space_id == space_id,
        CommandCenterTask.status.in_(
            (
                "proposed",
                "queued",
                "acknowledged",
                "running",
                "waiting_evidence",
                "blocked",
            )
        ),
    )
    if op_filter:
        stmt = stmt.where(CommandCenterTask.op_slug == op_filter)
    rows = session.scalars(
        stmt.order_by(
            CommandCenterTask.priority.desc(), CommandCenterTask.created_at.desc()
        ).limit(limit)
    ).all()
    orders = [
        {
            "id": str(row.id),
            "op_slug": row.op_slug,
            "task_kind": row.task_kind,
            "title": row.title,
            "status": row.status,
            "approval_status": row.approval_status,
            "target_agent_id": row.target_agent_id or None,
            "target_path": row.target_path or None,
            "mechanism_tags": list(row.mechanism_tags_json or [])[:6],
            "priority": row.priority,
        }
        for row in rows
    ]
    return {"count": len(orders), "orders": orders}


def _handle_get_compute_and_judge_health(
    session: Session, space_id: UUID
) -> dict[str, Any]:
    from datetime import UTC, datetime

    from app.platform.models import (
        BucketLease,
        EvalJob,
        JudgeSubmission,
        JudgeSubmitter,
        NpuNode,
    )

    now = datetime.now(UTC)
    nodes = session.scalars(select(NpuNode).where(NpuNode.space_id == space_id)).all()
    online_nodes = [n for n in nodes if n.status != "offline"]
    idle_nodes = [n for n in nodes if n.status == "online"]
    busy_nodes = [n for n in nodes if n.status == "busy"]
    queued_jobs = session.scalars(
        select(EvalJob.id).where(
            EvalJob.space_id == space_id, EvalJob.status.in_(("queued", "running"))
        )
    ).all()
    submitters = session.scalars(
        select(JudgeSubmitter).where(JudgeSubmitter.space_id == space_id)
    ).all()
    main_sub = next((s for s in submitters if s.kind == "main"), None)
    probe_subs = [s for s in submitters if s.kind == "probe" and s.status != "offline"]
    pending_subs = session.scalars(
        select(JudgeSubmission.id).where(
            JudgeSubmission.space_id == space_id,
            JudgeSubmission.queue_status.in_(("queued", "dispatched")),
        )
    ).all()
    active_leases = session.scalars(
        select(BucketLease).where(
            BucketLease.space_id == space_id, BucketLease.expires_at > now
        )
    ).all()
    return {
        "npu": {
            "total": len(nodes),
            "online": len(online_nodes),
            "idle": len(idle_nodes),
            "busy": len(busy_nodes),
            "queued_or_running_jobs": len(queued_jobs),
        },
        "judge": {
            "main_status": main_sub.status if main_sub else "offline",
            "main_daily_used": int(main_sub.daily_used) if main_sub else 0,
            "main_daily_limit": int(main_sub.daily_limit) if main_sub else 50,
            "probe_online_count": len(probe_subs),
            "pending_submissions": len(pending_subs),
        },
        "active_leases": [
            {
                "op_slug": ls.op_slug,
                "agent_id": ls.holder_agent_id,
                "actor_name": ls.holder_name,
            }
            for ls in active_leases[:12]
        ],
    }


def _handle_query_kb_curation_queue(
    session: Session, space_id: UUID, args: dict[str, Any]
) -> dict[str, Any]:
    from app.platform.models import KbCurationItem

    limit_raw = _safe_int_arg(args.get("limit"))
    limit = max(1, min(20, limit_raw if limit_raw is not None else 10))
    status_filter = str(args.get("status") or "pending").strip().lower()
    op_filter = str(args.get("op_slug") or "").strip()
    stmt = select(KbCurationItem).where(KbCurationItem.space_id == space_id)
    if status_filter == "pending":
        stmt = stmt.where(
            KbCurationItem.status.in_(
                ("pending_curate", "ready_review", "auto_submitted")
            )
        )
    elif status_filter and status_filter != "all":
        stmt = stmt.where(KbCurationItem.status == status_filter)
    if op_filter:
        stmt = stmt.where(KbCurationItem.op_slug == op_filter)
    rows = session.scalars(
        stmt.order_by(KbCurationItem.created_at.desc()).limit(limit)
    ).all()
    items = []
    for row in rows:
        draft = (
            row.draft_payload_json if isinstance(row.draft_payload_json, dict) else {}
        )
        mtags = draft.get("mechanism_tags")
        items.append(
            {
                "id": str(row.id),
                "curation_kind": row.curation_kind,
                "status": row.status,
                "op_slug": row.op_slug,
                "title": row.title,
                "statement": str(draft.get("statement") or "")[:200],
                "mechanism_tags": list(mtags)[:6] if isinstance(mtags, list) else [],
                "confidence": str(row.confidence or "medium"),
            }
        )
    return {"count": len(items), "items": items}


def fetch_brain_tool_metadata(
    session: Session,
    space_id: UUID,
    op_slug: str | None,
    tool_name: str,
    args: dict[str, Any],
) -> dict[str, Any]:
    """Query ONLY Postgres metadata inside a short DB session; zero tar/disk IO here."""
    if tool_name == "get_roi_ranking":
        return {"result": _handle_get_roi_ranking(session, space_id, args)}
    if tool_name == "list_active_orders":
        return {"result": _handle_list_active_orders(session, space_id, args)}
    if tool_name == "get_compute_and_judge_health":
        return {"result": _handle_get_compute_and_judge_health(session, space_id)}
    if tool_name == "query_kb_curation_queue":
        return {"result": _handle_query_kb_curation_queue(session, space_id, args)}

    effective_op = (op_slug or "").strip() or str(args.get("op_slug") or "").strip()
    if tool_name == "query_kb":
        return {"result": _handle_query_kb(session, space_id, effective_op, args)}
    if not effective_op:
        return {"error": f"工具 {tool_name} 需要指定 op_slug"}
    if tool_name == "list_snapshot_files":
        rev = _safe_int_arg(args.get("rev"))
        meta, snap_list = _select_tar_snapshot_meta(
            session, space_id, effective_op, rev
        )
        return {"snap_meta": meta, "snap_list": snap_list, "_op_slug": effective_op}
    if tool_name == "read_op_code_slice":
        rev = _safe_int_arg(args.get("rev"))
        meta, _ = _select_tar_snapshot_meta(session, space_id, effective_op, rev)
        return {"snap_meta": meta, "_op_slug": effective_op}
    if tool_name == "diff_snapshots":
        rev_a = _safe_int_arg(args.get("rev_a"))
        rev_b = _safe_int_arg(args.get("rev_b"))
        if rev_a is None:
            return {"error": "缺少整数参数 rev_a"}
        snap_a_row = session.scalar(
            select(OpSnapshot).where(
                OpSnapshot.space_id == space_id,
                OpSnapshot.op_slug == effective_op,
                OpSnapshot.rev == rev_a,
            )
        )
        snap_b_row = (
            session.scalar(
                select(OpSnapshot).where(
                    OpSnapshot.space_id == space_id,
                    OpSnapshot.op_slug == effective_op,
                    OpSnapshot.rev == rev_b,
                )
            )
            if rev_b is not None
            else None
        )

        def _pack(s: Any) -> dict[str, Any] | None:
            if s is None:
                return None
            return {
                "rev": s.rev,
                "parent_rev": s.parent_rev,
                "archive_path": s.archive_path or "",
                "patch_text": s.patch_text or "",
                "summary": s.summary or "",
            }

        pack = _pack
        return {
            "rev_a_int": rev_a,
            "rev_b_int": rev_b,
            "snap_a": pack(snap_a_row),
            "snap_b": pack(snap_b_row),
            "_op_slug": effective_op,
        }
    if tool_name == "query_probe_table":
        return {"result": _handle_query_probes(session, space_id, effective_op, args)}
    if tool_name == "inspect_run_telemetry":
        return {
            "result": _handle_inspect_run_telemetry(
                session, space_id, effective_op, args
            )
        }
    return {"error": f"未知或未授权的只读工具: {tool_name}"}


def run_brain_tool_io(
    meta: dict[str, Any],
    space_id: UUID,
    op_slug: str | None,
    tool_name: str,
    args: dict[str, Any],
    *,
    snapshot_root: str | Path | None = None,
) -> str:
    """Execute tar/disk IO completely outside any database session."""
    if "error" in meta:
        return _clamp_json({"error": meta["error"]})
    if "result" in meta:
        return _clamp_json(meta["result"])
    effective_op = str(meta.get("_op_slug") or op_slug or "").strip()
    store = SnapshotStore(root_dir=snapshot_root)
    try:
        if tool_name == "list_snapshot_files":
            res = _handle_list_snapshot_files(
                meta.get("snap_meta"),
                meta.get("snap_list") or [],
                space_id,
                effective_op,
                store,
            )
        elif tool_name == "read_op_code_slice":
            res = _handle_read_code_slice(
                meta.get("snap_meta"), space_id, effective_op, args, store
            )
        elif tool_name == "diff_snapshots":
            file_filter = str(args.get("file_filter") or "").strip().lower()
            res = _handle_diff_snapshots(
                meta.get("snap_a"),
                meta.get("snap_b"),
                int(meta["rev_a_int"]),
                meta.get("rev_b_int"),
                space_id,
                effective_op,
                file_filter,
                store,
            )
        else:
            res = {"error": f"未知或未授权的只读工具: {tool_name}"}
    except Exception as exc:
        res = {"error": f"工具执行失败: {type(exc).__name__}: {str(exc)[:180]}"}
    return _clamp_json(res)


def execute_brain_tool(
    session: Session,
    space_id: UUID,
    op_slug: str | None,
    tool_name: str,
    arguments: dict[str, Any] | str | None,
    *,
    snapshot_root: str | Path | None = None,
) -> str:
    """Convenience wrapper combining metadata fetch + disk IO for direct callers & tests."""
    if isinstance(arguments, str):
        try:
            args = json.loads(arguments) if arguments.strip() else {}
        except json.JSONDecodeError:
            return _clamp_json({"error": "工具参数不是合法 JSON"})
    elif isinstance(arguments, dict):
        args = arguments
    else:
        args = {}
    if not isinstance(args, dict):
        return _clamp_json({"error": "工具参数必须是 JSON 对象"})
    meta = fetch_brain_tool_metadata(session, space_id, op_slug, tool_name, args)
    return run_brain_tool_io(
        meta, space_id, op_slug, tool_name, args, snapshot_root=snapshot_root
    )
