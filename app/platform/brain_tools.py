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

from app.platform.models import ExperimentRun, OpSnapshot, ProbeRecord
from app.platform.snapshots import SnapshotStore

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
            "description": "列出当前算子快照内的文件清单与行/字节大小（rev 留空取最新可用代码快照，如黄金基线）。",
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
                        "description": "可选快照版本号（留空取最新 tar.gz 快照）。",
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
]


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
    for k in ("files", "probes", "snapshots", "hit_lines", "items", "runs"):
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
    snap_list = [
        {
            "rev": s.rev,
            "is_golden": bool(s.is_golden),
            "kind": "tar" if (s.archive_path or "").endswith(".tar.gz") else "patch",
            "summary": (s.summary or "")[:80],
        }
        for s in all_snaps[:10]
    ]
    target: OpSnapshot | None = None
    if rev is not None:
        target = session.scalar(stmt.where(OpSnapshot.rev == int(rev)))
    else:
        for sn in all_snaps:
            if (sn.archive_path or "").endswith(".tar.gz"):
                target = sn
                break
        if target is None and all_snaps:
            target = all_snaps[0]
    if target is None:
        return None, snap_list
    return (
        {
            "rev": target.rev,
            "parent_rev": target.parent_rev,
            "is_golden": bool(target.is_golden),
            "archive_path": target.archive_path or "",
            "patch_text": target.patch_text or "",
            "summary": target.summary or "",
        },
        snap_list,
    )


def _normalize_member_name(name: str) -> str:
    clean = name.replace("\\", "/").strip()
    while clean.startswith("./"):
        clean = clean[2:]
    return clean.lstrip("/")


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
    if not snap_meta["archive_path"].endswith(".tar.gz"):
        return {
            "snapshots": snap_list,
            "selected_rev": snap_meta["rev"],
            "note": "该版本是 patch 快照，可调用 diff_snapshots 查看改动。",
            "files": [],
        }
    tar_path, err = _open_tar_members(
        store, space_id, op_slug, snap_meta["archive_path"]
    )
    if err or tar_path is None:
        return {"snapshots": snap_list, "error": err}
    files: list[dict[str, Any]] = []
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
                files.append({"path": norm, "bytes": m.size})
    files.sort(key=lambda x: x["path"])
    return {
        "snapshots": snap_list,
        "selected_rev": snap_meta["rev"],
        "is_golden": bool(snap_meta["is_golden"]),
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
    tar_path, err = _open_tar_members(
        store, space_id, op_slug, snap_meta["archive_path"]
    )
    if err or tar_path is None:
        return {"error": err or "请选择 tar.gz 快照版本号"}

    norm_name, lines, r_err = _find_matching_member_and_read(tar_path, file_path)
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


def fetch_brain_tool_metadata(
    session: Session,
    space_id: UUID,
    op_slug: str,
    tool_name: str,
    args: dict[str, Any],
) -> dict[str, Any]:
    """Query ONLY Postgres metadata inside a short DB session; zero tar/disk IO here."""
    if tool_name == "list_snapshot_files":
        rev = _safe_int_arg(args.get("rev"))
        meta, snap_list = _select_tar_snapshot_meta(session, space_id, op_slug, rev)
        return {"snap_meta": meta, "snap_list": snap_list}
    if tool_name == "read_op_code_slice":
        rev = _safe_int_arg(args.get("rev"))
        meta, _ = _select_tar_snapshot_meta(session, space_id, op_slug, rev)
        return {"snap_meta": meta}
    if tool_name == "diff_snapshots":
        rev_a = _safe_int_arg(args.get("rev_a"))
        rev_b = _safe_int_arg(args.get("rev_b"))
        if rev_a is None:
            return {"error": "缺少整数参数 rev_a"}
        snap_a_row = session.scalar(
            select(OpSnapshot).where(
                OpSnapshot.space_id == space_id,
                OpSnapshot.op_slug == op_slug,
                OpSnapshot.rev == rev_a,
            )
        )
        snap_b_row = (
            session.scalar(
                select(OpSnapshot).where(
                    OpSnapshot.space_id == space_id,
                    OpSnapshot.op_slug == op_slug,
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
        }
    if tool_name == "query_probe_table":
        return {"result": _handle_query_probes(session, space_id, op_slug, args)}
    if tool_name == "query_kb":
        return {"result": _handle_query_kb(session, space_id, op_slug, args)}
    if tool_name == "inspect_run_telemetry":
        return {
            "result": _handle_inspect_run_telemetry(session, space_id, op_slug, args)
        }
    return {"error": f"未知或未授权的只读工具: {tool_name}"}


def run_brain_tool_io(
    meta: dict[str, Any],
    space_id: UUID,
    op_slug: str,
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
    store = SnapshotStore(root_dir=snapshot_root)
    try:
        if tool_name == "list_snapshot_files":
            res = _handle_list_snapshot_files(
                meta.get("snap_meta"),
                meta.get("snap_list") or [],
                space_id,
                op_slug,
                store,
            )
        elif tool_name == "read_op_code_slice":
            res = _handle_read_code_slice(
                meta.get("snap_meta"), space_id, op_slug, args, store
            )
        elif tool_name == "diff_snapshots":
            file_filter = str(args.get("file_filter") or "").strip().lower()
            res = _handle_diff_snapshots(
                meta.get("snap_a"),
                meta.get("snap_b"),
                int(meta["rev_a_int"]),
                meta.get("rev_b_int"),
                space_id,
                op_slug,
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
    op_slug: str,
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
