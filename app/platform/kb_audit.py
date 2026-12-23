"""Opening static KB code audit and ordered single-variable queue (Advantage 2 + C4).

Pure deterministic helper (zero LLM): matches published KB entries and built-in
Ascend C 910B rule fingerprints against ``base_rev`` source text, filters/ranks by
the operator's ``headroom_map`` / ``archetype``, and enforces ``max_kb_rules_per_run = 1``.
"""

from __future__ import annotations

import re
from typing import Any

MAX_KB_RULES_PER_RUN = 1

# Built-in high-leverage rule fingerprints derived from verified contest postmortems.
BUILTIN_RULE_FINGERPRINTS: list[dict[str, Any]] = [
    {
        "rule_id": "ovr-001",
        "title": "切换 KERNEL_TYPE_MIX_AIV_1_0 混合核模式",
        "category": "kernel_type",
        "priority": 100,
        "missing_pattern": r"KERNEL_TYPE_AIV_ONLY",
        "present_pattern": r"KERNEL_TYPE_MIX_AIV_1_0",
        "when_to_apply": {
            "archetypes": ["TINY_BOUND", "LAUNCH_BOUND", "MEMORY_BOUND"],
            "size_bands": ["TINY", "MED"],
            "description": "极小/小张量占比高或调度开销主导的 910B 算子（实测 +7~+9.9 分）",
        },
        "when_not_to_apply": {
            "description": "纯 Cube/Matmul 或已启用 MIX_AIV_1_0 的算子",
        },
        "single_var_hint": "仅修改 tiling/host 中 KERNEL_TYPE_AIV_ONLY -> KERNEL_TYPE_MIX_AIV_1_0，单独提交验证",
    },
    {
        "rule_id": "neg-001",
        "title": "规避 910B4 半核上限硬切（防线上反跌）",
        "category": "anti_pattern",
        "priority": 90,
        "anti_pattern": r"GetCoreNumAiv\s*\(\s*\)\s*/\s*2",
        "when_to_apply": {
            "archetypes": ["TINY_BOUND", "MEMORY_BOUND", "COMPUTE_BOUND"],
            "size_bands": ["TINY", "MED", "LARGE"],
            "description": "检测到硬编码核数减半逻辑时优先复核",
        },
        "when_not_to_apply": {
            "description": "910B4 半核上限在本地代理可能涨 8%，但 CANNJudge 线上实测反跌 4.6%",
        },
        "single_var_hint": "单独回退硬编码核数减半，对照线上 hv 验证",
    },
    {
        "rule_id": "neg-002",
        "title": "保留 InitSocState（禁止盲目删除）",
        "category": "anti_pattern",
        "priority": 80,
        "require_if_present_pattern": r"\b(?:Init|Process)\s*\(",
        "must_contain_pattern": r"\bInitSocState\b",
        "when_to_apply": {
            "archetypes": ["TINY_BOUND", "LAUNCH_BOUND", "MEMORY_BOUND"],
            "size_bands": ["TINY", "MED"],
            "description": "实测移除 InitSocState 会导致 hv 下跌约 0.034",
        },
        "when_not_to_apply": {
            "description": "仅在有明确 PMU/探针证据证明无副作用时才允许尝试",
        },
        "single_var_hint": "单独恢复 InitSocState 调用并测量 hv",
    },
    {
        "rule_id": "vec-001",
        "title": "检查向量化对齐与 DataCopyPad 使用",
        "category": "vectorization",
        "priority": 65,
        "missing_pattern": r"DataCopyPad",
        "when_to_apply": {
            "archetypes": ["MEMORY_BOUND", "TAIL_BOUND"],
            "size_bands": ["MED", "LARGE"],
            "description": "中大 shape 且存在非 32B 对齐尾部搬运开销时优先尝试",
        },
        "when_not_to_apply": {
            "description": "全对齐或纯调度受限极小张量收益有限",
        },
        "single_var_hint": "仅将尾部标量拷换为 DataCopyPad，单独验证精度与 memcheck",
    },
    {
        "rule_id": "pipe-001",
        "title": "评估双缓冲 / 多级流水重叠",
        "category": "pipeline",
        "priority": 55,
        "missing_pattern": r"BUFFER_NUM\s*=\s*2|InitBuffer\([^,]+,\s*2\s*,",
        "when_to_apply": {
            "archetypes": ["MEMORY_BOUND", "COMPUTE_BOUND"],
            "size_bands": ["MED", "LARGE"],
            "description": "搬运与计算时间可比且 UB 容量充裕时启用双缓冲",
        },
        "when_not_to_apply": {
            "description": "极小张量（<=16KB）单次搬完，双缓冲只会增加初始化开销",
        },
        "single_var_hint": "仅把单缓冲改为 BUFFER_NUM=2，检查 UB 占用与大 shape 耗时",
    },
]


def _extract_dominant_bands(headroom_map: list[Any] | None) -> set[str]:
    bands: set[str] = set()
    for item in headroom_map or []:
        if not isinstance(item, dict):
            continue
        band = str(item.get("size_band") or item.get("band") or "").strip().upper()
        weight = item.get("weight")
        if band in {"TINY", "MED", "MEDIUM", "LARGE"}:
            norm = "MED" if band == "MEDIUM" else band
            if weight is None or (
                isinstance(weight, (int, float))
                and not isinstance(weight, bool)
                and float(weight) >= 0.15
            ):
                bands.add(norm)
    return bands


def _rule_score(
    rule: dict[str, Any],
    *,
    archetype: str,
    dominant_bands: set[str],
) -> tuple[float, list[str]]:
    base = float(rule.get("priority", 50))
    reasons: list[str] = []
    when_cfg = (
        rule.get("when_to_apply") if isinstance(rule.get("when_to_apply"), dict) else {}
    )
    arch_list = [str(a).upper() for a in (when_cfg.get("archetypes") or [])]
    if archetype and archetype.upper() in arch_list:
        base += 20.0
        reasons.append(f"命中算子画像 {archetype}")
    band_list = [
        ("MED" if str(b).upper() == "MEDIUM" else str(b).upper())
        for b in (when_cfg.get("size_bands") or [])
    ]
    overlap = dominant_bands & set(band_list)
    if overlap:
        base += 15.0 * len(overlap)
        reasons.append(f"命中 headroom_map 主导分桶 {','.join(sorted(overlap))}")
    return base, reasons


def _find_match_locations(
    pattern: str | None,
    file_sources: dict[str, str] | None,
    *,
    file_glob: str = "",
    max_hits: int = 3,
) -> list[dict[str, Any]]:
    if not pattern or not file_sources:
        return []
    try:
        rx = re.compile(pattern)
    except re.error:
        return []
    globs = [g.strip() for g in file_glob.split("|") if g.strip()]
    locations: list[dict[str, Any]] = []
    from fnmatch import fnmatch

    for rel_path in sorted(file_sources):
        if globs and not any(
            fnmatch(rel_path, g) or fnmatch(rel_path.rsplit("/", 1)[-1], g)
            for g in globs
        ):
            continue
        content = file_sources[rel_path]
        for idx, line in enumerate(content.splitlines(), start=1):
            if rx.search(line):
                locations.append(
                    {
                        "file": rel_path,
                        "line": idx,
                        "snippet": line.strip()[:140],
                    }
                )
                if len(locations) >= max_hits:
                    return locations
    return locations


def _match_kb_hits(
    kb_hits: list[dict[str, Any]],
    *,
    source_text: str,
    file_sources: dict[str, str] | None = None,
    archetype: str,
    dominant_bands: set[str],
) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    has_source = bool((source_text or "").strip())
    for hit in kb_hits:
        payload = hit.get("payload") if isinstance(hit.get("payload"), dict) else {}
        claim = payload.get("claim") if isinstance(payload.get("claim"), dict) else {}
        statement = str(claim.get("statement") or payload.get("summary") or "").strip()
        if not statement:
            continue
        when_to = str(
            payload.get("when_to_apply") or payload.get("boundary") or ""
        ).strip()
        when_not = str(payload.get("when_not_to_apply") or "").strip()
        rule_id = str(hit.get("entry_id") or "")[:16]
        fp = payload.get("code_fingerprint")
        locations: list[dict[str, Any]] = []
        fp_reason = "来自空间已发布 KB（按算子画像加权）"
        if isinstance(fp, str) and fp.strip() and has_source:
            try:
                if re.search(fp.strip(), source_text):
                    continue
            except re.error:
                pass
        elif isinstance(fp, dict) and has_source:
            present_pat = fp.get("present_pattern")
            missing_pat = fp.get("missing_pattern")
            anti_pat = fp.get("anti_pattern")
            req_if = fp.get("require_if_present_pattern")
            must_contain = fp.get("must_contain_pattern")
            file_glob = str(fp.get("file_glob") or "")
            try:
                if present_pat and re.search(str(present_pat), source_text):
                    continue
                if req_if and must_contain:
                    if not re.search(str(req_if), source_text) or re.search(
                        str(must_contain), source_text
                    ):
                        continue
                    locations = _find_match_locations(
                        str(req_if), file_sources, file_glob=file_glob
                    )
                    fp_reason = f"KB 指纹命中：缺少必需调用 `{must_contain}`"
                elif anti_pat:
                    if not re.search(str(anti_pat), source_text):
                        continue
                    locations = _find_match_locations(
                        str(anti_pat), file_sources, file_glob=file_glob
                    )
                    fp_reason = f"KB 反例指纹命中：`{anti_pat}`"
                elif missing_pat:
                    if not re.search(str(missing_pat), source_text):
                        continue
                    locations = _find_match_locations(
                        str(missing_pat), file_sources, file_glob=file_glob
                    )
                    fp_reason = f"KB 待优化指纹命中：`{missing_pat}`"
            except re.error:
                pass
        score = 45.0
        if locations:
            score += 18.0
        if hit.get("scope_match") == "MATCH" or hit.get("scope_match") is True:
            score += 15.0
        if hit.get("grade") in {"L2", "verified", "stable", "gold"}:
            score += 10.0
        if archetype and archetype.lower() in (when_to + " " + statement).lower():
            score += 12.0
        if dominant_bands and any(
            b.lower() in (when_to + " " + statement).lower() for b in dominant_bands
        ):
            score += 10.0
        entry_out: dict[str, Any] = {
            "rule_id": rule_id or "kb-hit",
            "source": "kb",
            "title": statement[:100],
            "when_to_apply": when_to or f"适用画像：{archetype or '通用'}",
            "when_not_to_apply": when_not or "未命中前提条件或出现反向探针信号时禁用",
            "single_var_hint": "单独作为 1 个实验变量提交验证（max_kb_rules_per_run=1）",
            "_score": score,
            "reason": fp_reason,
        }
        if locations:
            entry_out["match_locations"] = locations
        matched.append(entry_out)
    return matched


def build_kb_audit_queue(
    *,
    source_text: str = "",
    file_sources: dict[str, str] | None = None,
    archetype: str = "",
    headroom_map: list[Any] | None = None,
    kb_hits: list[dict[str, Any]] | None = None,
    tried_strategy_tags: set[str] | None = None,
    limit: int = 5,
) -> dict[str, Any]:
    """Build an ordered single-variable KB audit queue for ``wf_claim_task`` (C4 enforced)."""
    dominant_bands = _extract_dominant_bands(headroom_map)
    tried_low = {str(t).strip().lower() for t in (tried_strategy_tags or set()) if t}
    candidates: list[dict[str, Any]] = []

    has_source = bool((source_text or "").strip())
    for rule in BUILTIN_RULE_FINGERPRINTS:
        rid = str(rule["rule_id"])
        if rid.lower() in tried_low:
            continue
        present_pat = rule.get("present_pattern")
        missing_pat = rule.get("missing_pattern")
        anti_pat = rule.get("anti_pattern")
        req_if = rule.get("require_if_present_pattern")
        must_contain = rule.get("must_contain_pattern")
        hit_reason = ""
        locations: list[dict[str, Any]] = []
        if has_source:
            if present_pat and re.search(present_pat, source_text):
                continue
            if req_if and must_contain:
                if not re.search(req_if, source_text) or re.search(
                    must_contain, source_text
                ):
                    continue
                locations = _find_match_locations(req_if, file_sources)
                hit_reason = f"源码检测到 `{req_if}` 但缺少必需调用 `{must_contain}`"
            elif anti_pat:
                if not re.search(anti_pat, source_text):
                    continue
                locations = _find_match_locations(anti_pat, file_sources)
                hit_reason = f"源码检测到反例指纹 `{anti_pat}`"
            elif missing_pat:
                if not re.search(missing_pat, source_text):
                    continue
                locations = _find_match_locations(missing_pat, file_sources)
                hit_reason = f"源码命中待优化指纹 `{missing_pat}`"
        else:
            # Without source text, only surface positive high-priority rules for manual check
            if anti_pat or req_if:
                continue
            hit_reason = "基线源码暂未提供（建议开局第一时间核查）"

        score, extra_reasons = _rule_score(
            rule, archetype=archetype, dominant_bands=dominant_bands
        )
        when_cfg = rule.get("when_to_apply") or {}
        when_not_cfg = rule.get("when_not_to_apply") or {}
        cand_out: dict[str, Any] = {
            "rule_id": rid,
            "source": "builtin_fingerprint",
            "title": rule["title"],
            "when_to_apply": str(when_cfg.get("description") or ""),
            "when_not_to_apply": str(when_not_cfg.get("description") or ""),
            "single_var_hint": str(rule.get("single_var_hint") or ""),
            "reason": "；".join([hit_reason, *extra_reasons]),
            "_score": score,
        }
        if locations:
            cand_out["match_locations"] = locations
        candidates.append(cand_out)

    candidates.extend(
        _match_kb_hits(
            list(kb_hits or []),
            source_text=source_text,
            file_sources=file_sources,
            archetype=archetype,
            dominant_bands=dominant_bands,
        )
    )

    candidates.sort(key=lambda item: (-float(item["_score"]), str(item["rule_id"])))
    ordered: list[dict[str, Any]] = []
    for idx, item in enumerate(candidates[: max(1, int(limit))], start=1):
        clean = {k: v for k, v in item.items() if k != "_score"}
        clean["priority_rank"] = idx
        clean["must_run_solo"] = True
        ordered.append(clean)

    return {
        "max_kb_rules_per_run": MAX_KB_RULES_PER_RUN,
        "source_inspected": has_source,
        "archetype": archetype,
        "dominant_bands": sorted(dominant_bands),
        "queue": ordered,
        "discipline_note": (
            "C4 单变量纪律：每次实验最多应用 1 条 KB 规则（优先从 priority_rank=1 开始），"
            "严禁打包混测。"
        ),
    }
