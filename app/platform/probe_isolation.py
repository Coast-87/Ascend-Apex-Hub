"""Probe isolation, dual-track lineage checks, and code similarity gating (0-LLM)."""

from __future__ import annotations

import fnmatch
import hashlib
import io
import math
import re
import tarfile
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.platform.models import OpConfig, OpSnapshot, OpState

DEFAULT_ALLOWED_PROBE_KINDS: frozenset[str] = frozenset(
    {"shape_bisect", "hidden_score", "node_noise", "cold_scalar"}
)
DEFAULT_SCAFFOLD_WHITELIST: tuple[str, ...] = (
    "op_host/*_def.cpp",
    "op_host/*_infershape.cpp",
    "CMakeLists.txt",
)
PROBE_SHELL_SUMMARY_PREFIX = "[probe_shell:"
PROBE_ISOLATION_RULE_SUMMARY = (
    "探针号严禁提交主力代码/候选/黄金快照，仅允许基于 probe_shell_rev 打分布探针；"
    "主力候选过本地四门禁并达标后直通主号。"
)
MAX_LINEAGE_DEPTH = 128
MAX_SIMILARITY_LINES = 4000
MAX_LINE_POSITIONS = 256

_CORE_CODE_EXTS = (".h", ".hpp", ".cpp", ".cc", ".cxx", ".inl", ".inc", ".tpp")
_CPP_KEYWORDS: frozenset[str] = frozenset(
    {
        "alignas",
        "auto",
        "bool",
        "break",
        "case",
        "char",
        "class",
        "const",
        "constexpr",
        "continue",
        "default",
        "do",
        "double",
        "else",
        "enum",
        "explicit",
        "extern",
        "false",
        "float",
        "for",
        "goto",
        "if",
        "inline",
        "int",
        "int8_t",
        "int16_t",
        "int32_t",
        "int64_t",
        "long",
        "namespace",
        "nullptr",
        "operator",
        "private",
        "protected",
        "public",
        "return",
        "short",
        "signed",
        "sizeof",
        "static",
        "struct",
        "switch",
        "template",
        "this",
        "true",
        "typedef",
        "typename",
        "uint8_t",
        "uint16_t",
        "uint32_t",
        "uint64_t",
        "unsigned",
        "using",
        "void",
        "volatile",
        "while",
    }
)
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT_RE = re.compile(r"//[^\n]*")
_STR_LITERAL_RE = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'')
_TOKEN_RE = re.compile(
    r"[A-Za-z_][A-Za-z0-9_]*|0[xX][0-9A-Fa-f]+|\d+(?:\.\d+)?|==|!=|<=|>=|<<|>>|&&|\|\||->|::|[^\s]"
)
_TRIVIAL_LINE_RE = re.compile(r"^[\{\}\(\)\[\];,\s]+$")


@dataclass(frozen=True)
class ProbeIsolationConfig:
    """Normalized probe isolation policy loaded from OpConfig.bench_profile_json."""

    mode: str = "strict"
    probe_shell_rev: int | None = None
    allow_candidate_to_probe: bool = False
    allow_main_direct_from_local_gate: bool = True
    main_direct_require_rho: float = 0.75
    allowed_probe_kinds: frozenset[str] = DEFAULT_ALLOWED_PROBE_KINDS
    max_probe_added_lines: int = 120
    max_code_containment: float = 0.35
    max_contiguous_shared_lines: int = 25
    rollback_score_tolerance: float = 0.0
    rollback_hv_tolerance: float = 0.0
    scaffold_whitelist_paths: tuple[str, ...] = DEFAULT_SCAFFOLD_WHITELIST

    @property
    def is_strict(self) -> bool:
        return self.mode == "strict"

    @property
    def block_candidate_to_probe(self) -> bool:
        return self.mode == "strict" or not self.allow_candidate_to_probe


def _as_finite_float(val: Any, default: float, *, lo: float, hi: float) -> float:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        f = float(val)
        if math.isfinite(f):
            return max(lo, min(hi, f))
    return default


def _as_int(val: Any, default: int, *, lo: int, hi: int) -> int:
    if isinstance(val, int) and not isinstance(val, bool):
        return max(lo, min(hi, val))
    return default


def get_probe_isolation_cfg(
    op_cfg: OpConfig | None,
    *,
    session: Session | None = None,
) -> ProbeIsolationConfig:
    """Resolve probe isolation settings with strict mode enabled by default."""
    prof = (
        op_cfg.bench_profile_json
        if (op_cfg is not None and isinstance(op_cfg.bench_profile_json, dict))
        else {}
    )
    raw = prof.get("probe_isolation")
    block = raw if isinstance(raw, dict) else {}

    raw_mode = str(block.get("mode") or "strict").strip().lower()
    mode = "legacy" if raw_mode == "legacy" else "strict"

    raw_rev = block.get("probe_shell_rev")
    probe_shell_rev: int | None = None
    if isinstance(raw_rev, int) and not isinstance(raw_rev, bool) and raw_rev >= 0:
        probe_shell_rev = int(raw_rev)
    elif op_cfg is not None and session is not None:
        shell_id = getattr(op_cfg, "probe_shell_snapshot_id", None)
        if shell_id is not None:
            shell_snap = session.get(OpSnapshot, shell_id)
            if shell_snap is not None:
                probe_shell_rev = int(shell_snap.rev)

    raw_allow_cand = block.get("allow_candidate_to_probe")
    if isinstance(raw_allow_cand, bool):
        allow_candidate_to_probe = raw_allow_cand if mode == "legacy" else False
    else:
        allow_candidate_to_probe = mode == "legacy"

    raw_direct = block.get("allow_main_direct_from_local_gate")
    allow_main_direct = raw_direct if isinstance(raw_direct, bool) else True

    require_rho = _as_finite_float(
        block.get("main_direct_require_rho"), 0.75, lo=-1.0, hi=1.0
    )

    raw_kinds = block.get("allowed_probe_kinds")
    if isinstance(raw_kinds, (list, tuple, set, frozenset)) and raw_kinds:
        allowed_kinds = frozenset(str(k).strip() for k in raw_kinds if str(k).strip())
        if not allowed_kinds:
            allowed_kinds = DEFAULT_ALLOWED_PROBE_KINDS
    else:
        allowed_kinds = DEFAULT_ALLOWED_PROBE_KINDS

    max_added_lines = _as_int(block.get("max_probe_added_lines"), 120, lo=1, hi=5000)
    max_containment = _as_finite_float(
        block.get("max_code_containment"), 0.35, lo=0.05, hi=1.0
    )
    max_shared_lines = _as_int(
        block.get("max_contiguous_shared_lines"), 25, lo=5, hi=500
    )
    rollback_score_tol = _as_finite_float(
        block.get("rollback_score_tolerance"), 0.0, lo=0.0, hi=50.0
    )
    rollback_hv_tol = _as_finite_float(
        block.get("rollback_hv_tolerance"), 0.0, lo=0.0, hi=5.0
    )

    raw_wl = block.get("scaffold_whitelist_paths")
    if isinstance(raw_wl, (list, tuple)) and raw_wl:
        wl = tuple(str(p).strip().replace("\\", "/") for p in raw_wl if str(p).strip())
        whitelist = wl or DEFAULT_SCAFFOLD_WHITELIST
    else:
        whitelist = DEFAULT_SCAFFOLD_WHITELIST

    return ProbeIsolationConfig(
        mode=mode,
        probe_shell_rev=probe_shell_rev,
        allow_candidate_to_probe=allow_candidate_to_probe,
        allow_main_direct_from_local_gate=allow_main_direct,
        main_direct_require_rho=require_rho,
        allowed_probe_kinds=allowed_kinds,
        max_probe_added_lines=max_added_lines,
        max_code_containment=max_containment,
        max_contiguous_shared_lines=max_shared_lines,
        rollback_score_tolerance=rollback_score_tol,
        rollback_hv_tolerance=rollback_hv_tol,
        scaffold_whitelist_paths=whitelist,
    )


def format_commander_probe_isolation(
    op_cfg: OpConfig | None,
    *,
    compact: bool = False,
    session: Session | None = None,
) -> dict[str, Any]:
    """Build compact probe_isolation policy block for commander_block broadcasts."""
    iso = get_probe_isolation_cfg(op_cfg, session=session)
    if compact:
        return {
            "mode": iso.mode,
            "probe_shell_rev": iso.probe_shell_rev,
        }
    return {
        "mode": iso.mode,
        "probe_shell_rev": iso.probe_shell_rev,
        "rule_summary": PROBE_ISOLATION_RULE_SUMMARY,
    }


def is_probe_shell_track(snap: OpSnapshot | None) -> bool:
    """Return True when a snapshot is explicitly marked on the probe_shell track."""
    if snap is None:
        return False
    track = getattr(snap, "track", None)
    if isinstance(track, str) and track.strip():
        return track.strip() == "probe_shell"
    return str(getattr(snap, "summary", "") or "").startswith(
        PROBE_SHELL_SUMMARY_PREFIX
    )


def is_probe_shell_lineage(
    session: Session,
    space_id: UUID,
    op_slug: str,
    snap: OpSnapshot | None,
    probe_shell_rev: int | None,
    *,
    op_state: OpState | None = None,
) -> tuple[bool, str]:
    """Verify snap traces strictly back to probe_shell_rev with zero golden/mainline nodes."""
    if snap is None:
        return False, "snapshot_missing"
    if probe_shell_rev is None:
        return False, "probe_shell_rev_unset"

    target_root_rev = int(probe_shell_rev)
    best_id = op_state.best_snapshot_id if op_state is not None else None
    cur: OpSnapshot | None = snap
    visited: set[int] = set()
    seen_explicit_main = False

    for _ in range(MAX_LINEAGE_DEPTH):
        if cur is None:
            return False, "parent_not_found"
        cur_rev = int(cur.rev)
        if cur_rev in visited:
            return False, "lineage_cycle_detected"
        visited.add(cur_rev)

        if bool(getattr(cur, "is_golden", False)):
            return False, f"golden_snapshot_in_lineage:rev{cur_rev}"
        if best_id is not None and getattr(cur, "id", None) == best_id:
            return False, f"best_snapshot_in_lineage:rev{cur_rev}"

        cur_track = getattr(cur, "track", None)
        if isinstance(cur_track, str) and cur_track.strip() == "main":
            seen_explicit_main = True

        if cur_rev == target_root_rev:
            if seen_explicit_main:
                return False, f"main_track_in_lineage:rev{cur_rev}"
            return True, "ok"

        if cur.parent_rev is None:
            return False, f"root_rev_mismatch:{cur_rev}!={target_root_rev}"

        if seen_explicit_main:
            return False, f"main_track_in_lineage:rev{cur_rev}"

        next_snap = session.scalar(
            select(OpSnapshot).where(
                OpSnapshot.space_id == space_id,
                OpSnapshot.op_slug == op_slug,
                OpSnapshot.rev == int(cur.parent_rev),
            )
        )
        if next_snap is None:
            return False, f"parent_not_found:rev{cur.parent_rev}"
        cur = next_snap

    return False, "lineage_depth_exceeded"


def count_effective_added_lines(diff_patch: str) -> int:
    """Count non-empty, non-comment added lines in a unified diff."""
    if not diff_patch:
        return 0
    in_block_comment = False
    count = 0
    for raw in diff_patch.splitlines():
        if raw.startswith("+++ ") or not raw.startswith("+"):
            continue
        body = raw[1:].strip()
        if not body:
            continue
        if in_block_comment:
            if "*/" in body:
                after = body.split("*/", 1)[1].strip()
                in_block_comment = False
                if not after or after.startswith("//"):
                    continue
            else:
                continue
        if body.startswith("/*"):
            if "*/" in body[2:]:
                after = body.split("*/", 1)[1].strip()
                if not after or after.startswith("//"):
                    continue
            else:
                in_block_comment = True
                continue
        if body.startswith("//"):
            continue
        count += 1
    return count


def inspect_tarball_has_probe_marker(tarball_bytes: bytes) -> bool:
    """Return True if tarball contains a regular .probe-shell-only file at root or 1 wrapper dir."""
    try:
        with tarfile.open(fileobj=io.BytesIO(tarball_bytes), mode="r:*") as tf:
            for member in tf.getmembers():
                if not member.isfile() or member.issym() or member.islnk():
                    continue
                norm = _normalize_rel_path(member.name)
                if not norm:
                    continue
                parts = norm.split("/")
                if ".." in parts:
                    continue
                if parts[-1] == ".probe-shell-only" and len(parts) <= 2:
                    return True
    except (tarfile.TarError, OSError, ValueError):
        return False
    return False


def _normalize_rel_path(rel_path: str) -> str:
    cleaned = rel_path.replace("\\", "/").strip()
    if cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    return "/".join(p for p in cleaned.split("/") if p not in ("", "."))


def is_scaffold_whitelisted_path(
    rel_path: str, whitelist: tuple[str, ...] = DEFAULT_SCAFFOLD_WHITELIST
) -> bool:
    norm = _normalize_rel_path(rel_path).lower()
    if not norm:
        return False
    parts = norm.split("/")
    for pat in whitelist:
        p_low = _normalize_rel_path(pat).lower()
        if not p_low:
            continue
        p_parts = p_low.split("/")
        if len(p_parts) == 1:
            if len(parts) in (1, 2) and fnmatch.fnmatch(parts[-1], p_parts[0]):
                return True
            continue
        # Match exact segment length, or with at most 1 top-level archive wrapper dir
        # so `*` can never cross `/` (prevents op_kernel/fake/op_host/*_def.cpp bypass).
        candidates = [parts]
        if len(parts) == len(p_parts) + 1:
            candidates.append(parts[1:])
        for cand in candidates:
            if len(cand) == len(p_parts) and all(
                fnmatch.fnmatch(c, p) for c, p in zip(cand, p_parts)
            ):
                return True
    return False


def is_core_code_path(
    rel_path: str, whitelist: tuple[str, ...] = DEFAULT_SCAFFOLD_WHITELIST
) -> bool:
    norm = _normalize_rel_path(rel_path)
    low = norm.lower()
    if not low or is_scaffold_whitelisted_path(norm, whitelist):
        return False
    if not low.endswith(_CORE_CODE_EXTS):
        return False
    if "/op_kernel/" in f"/{low}" or low.startswith("op_kernel/"):
        return True
    if "/op_host/" in f"/{low}" or low.startswith("op_host/"):
        return True
    return False


def normalize_code_tokens(text: str) -> list[str]:
    """Strip comments, normalize strings and non-keyword identifiers for Winnowing."""
    if not text:
        return []
    stripped = _BLOCK_COMMENT_RE.sub(" ", text)
    stripped = _LINE_COMMENT_RE.sub(" ", stripped)
    stripped = _STR_LITERAL_RE.sub(" STR ", stripped)
    tokens: list[str] = []
    for tok in _TOKEN_RE.findall(stripped):
        if tok[0].isalpha() or tok[0] == "_":
            if tok == "STR":
                tokens.append("S")
            elif tok in _CPP_KEYWORDS:
                tokens.append(tok)
            else:
                tokens.append("ID")
        elif tok[0].isdigit():
            tokens.append("N")
        else:
            tokens.append(tok)
    return tokens


def winnow_fingerprints(tokens: list[str], *, k: int = 7, window: int = 4) -> set[int]:
    """Compute Winnowing k-gram fingerprints over normalized tokens."""
    n = len(tokens)
    if n < k:
        return set()
    hashes: list[int] = []
    for i in range(n - k + 1):
        gram = "\x1f".join(tokens[i : i + k]).encode("utf-8")
        digest = hashlib.blake2b(gram, digest_size=8).digest()
        hashes.append(int.from_bytes(digest, "big"))
    if len(hashes) <= window:
        return set(hashes)
    fps: set[int] = set()
    for i in range(len(hashes) - window + 1):
        fps.add(min(hashes[i : i + window]))
    return fps


def normalize_code_lines(text: str) -> list[str]:
    """Strip comments/whitespace and drop empty or brace-only lines."""
    if not text:
        return []
    stripped = _BLOCK_COMMENT_RE.sub("", text)
    lines: list[str] = []
    for raw in stripped.splitlines():
        no_comment = _LINE_COMMENT_RE.sub("", raw)
        collapsed = " ".join(no_comment.split())
        if not collapsed or _TRIVIAL_LINE_RE.match(collapsed):
            continue
        lines.append(collapsed)
        if len(lines) >= MAX_SIMILARITY_LINES:
            break
    return lines


def max_contiguous_matching_lines(probe_lines: list[str], main_lines: list[str]) -> int:
    """Return length of the longest contiguous matching line block."""
    if not probe_lines or not main_lines:
        return 0
    positions: dict[str, list[int]] = {}
    for j, ln in enumerate(main_lines):
        bucket = positions.get(ln)
        if bucket is None:
            positions[ln] = [j]
        elif len(bucket) < MAX_LINE_POSITIONS:
            bucket.append(j)

    best = 0
    prev: dict[int, int] = {}
    for ln in probe_lines:
        hits = positions.get(ln)
        if not hits:
            prev = {}
            continue
        cur: dict[int, int] = {}
        for j in hits:
            run_len = prev.get(j - 1, 0) + 1
            cur[j] = run_len
            if run_len > best:
                best = run_len
        prev = cur
    return best


def extract_added_files_from_patch(patch_text: str) -> dict[str, str]:
    """Fallback extractor converting added lines of a unified diff into pseudo-files."""
    if not patch_text or not patch_text.strip():
        return {}
    files: dict[str, list[str]] = {}
    cur_path = ""
    for line in patch_text.splitlines():
        if line.startswith("+++ "):
            raw = line[4:].strip().split("\t", 1)[0].strip()
            if raw == "/dev/null":
                cur_path = ""
                continue
            if raw.startswith(("a/", "b/")):
                raw = raw[2:]
            cur_path = _normalize_rel_path(raw)
            if cur_path and cur_path not in files:
                files[cur_path] = []
        elif line.startswith("+") and not line.startswith("+++ ") and cur_path:
            files[cur_path].append(line[1:])
    return {k: "\n".join(v) for k, v in files.items() if v}


def scan_probe_similarity(
    probe_files: dict[str, str],
    main_files_list: list[tuple[str, dict[str, str]]],
    *,
    common_files: dict[str, str] | None = None,
    max_containment: float = 0.35,
    max_contiguous_lines: int = 25,
    whitelist: tuple[str, ...] = DEFAULT_SCAFFOLD_WHITELIST,
) -> dict[str, Any]:
    """Compare materialized probe core code against main snapshots minus common scaffold."""
    probe_core = {
        _normalize_rel_path(k): v
        for k, v in (probe_files or {}).items()
        if is_core_code_path(k, whitelist)
    }
    if not probe_core or not main_files_list:
        return {
            "blocked": False,
            "containment": 0.0,
            "max_contiguous_lines": 0,
            "matched_ref": "",
            "matched_files": [],
            "reason": "",
        }

    common_core = {
        _normalize_rel_path(k): v
        for k, v in (common_files or {}).items()
        if is_core_code_path(k, whitelist)
    }
    f_common: set[int] = set()
    common_lines_set: set[str] = set()
    for text in common_core.values():
        f_common.update(winnow_fingerprints(normalize_code_tokens(text)))
        common_lines_set.update(normalize_code_lines(text))

    f_probe: set[int] = set()
    probe_lines_by_file: dict[str, list[str]] = {}
    for rel, text in probe_core.items():
        f_probe.update(winnow_fingerprints(normalize_code_tokens(text)))
        probe_lines_by_file[rel] = [
            ln for ln in normalize_code_lines(text) if ln not in common_lines_set
        ]
    f_probe_uniq = f_probe - f_common

    worst_containment = 0.0
    worst_block = 0
    matched_ref = ""
    matched_files: list[str] = []

    for label, main_files in main_files_list:
        main_core = {
            _normalize_rel_path(k): v
            for k, v in (main_files or {}).items()
            if is_core_code_path(k, whitelist)
        }
        if not main_core:
            continue

        f_main: set[int] = set()
        main_lines_by_file: dict[str, list[str]] = {}
        for rel, text in main_core.items():
            f_main.update(winnow_fingerprints(normalize_code_tokens(text)))
            main_lines_by_file[rel] = [
                ln for ln in normalize_code_lines(text) if ln not in common_lines_set
            ]
        f_main_uniq = f_main - f_common

        containment = (
            len(f_probe_uniq & f_main_uniq) / len(f_probe_uniq) if f_probe_uniq else 0.0
        )

        ref_best_block = 0
        ref_matched_files: list[str] = []
        for p_rel, p_lines in probe_lines_by_file.items():
            if not p_lines:
                continue
            for m_rel, m_lines in main_lines_by_file.items():
                if not m_lines:
                    continue
                blk = max_contiguous_matching_lines(p_lines, m_lines)
                if blk > ref_best_block:
                    ref_best_block = blk
                if blk >= max_contiguous_lines and p_rel not in ref_matched_files:
                    ref_matched_files.append(p_rel)

        if containment >= max_containment and not ref_matched_files:
            ref_matched_files = sorted(probe_core.keys())[:5]

        if containment > worst_containment or ref_best_block > worst_block:
            if (
                containment >= max_containment or ref_best_block >= max_contiguous_lines
            ) or (
                not matched_ref
                or containment > worst_containment
                or ref_best_block > worst_block
            ):
                matched_ref = label
                if ref_matched_files:
                    matched_files = ref_matched_files
        worst_containment = max(worst_containment, containment)
        worst_block = max(worst_block, ref_best_block)

    blocked = (
        worst_containment >= max_containment or worst_block >= max_contiguous_lines
    )
    reasons: list[str] = []
    if worst_containment >= max_containment:
        reasons.append(f"containment={worst_containment:.3f}>={max_containment:.2f}")
    if worst_block >= max_contiguous_lines:
        reasons.append(f"contiguous_lines={worst_block}>={max_contiguous_lines}")

    return {
        "blocked": blocked,
        "containment": round(worst_containment, 4),
        "max_contiguous_lines": worst_block,
        "matched_ref": matched_ref,
        "matched_files": matched_files,
        "reason": "; ".join(reasons),
    }
