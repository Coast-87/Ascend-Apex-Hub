import hashlib
import json
import math
import os
import re
import threading
from collections import Counter, OrderedDict
from collections.abc import Iterable
from uuid import UUID

import httpx
from sqlalchemy.orm import Session

from app.publisher.schemas import (
    ReleaseEntry,
    ScopeMatch,
    SearchContext,
    SearchHit,
    SearchRequest,
    SearchResult,
)
from app.publisher.service import load_snapshot

SCOPE_FIELDS = {
    "soc",
    "arch",
    "cann",
    "operator",
    "family",
    "dtype",
    "format",
    "layout",
    "total_bytes",
    "shape",
}
ENFORCEMENT_PRIORITY = {
    "protected_rule": 0,
    "hard_ban": 1,
    "conditional_warn": 2,
    "advice": 3,
}
GRADE_PRIORITY = {"L2": 0, "L1": 1, "UNVERIFIED": 2}
MAX_SEARCH_PAGE_BYTES = 256 * 1024

_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_TOKEN_RE = re.compile(r"[a-zA-Z0-9_.\-]+|[\u4e00-\u9fff]+")
_CJK_RE = re.compile(r"^[\u4e00-\u9fff]+$")

SYNONYM_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"fp16", "float16", "half"}),
    frozenset({"bf16", "bfloat16"}),
    frozenset({"fp32", "float32", "float"}),
    frozenset({"int8", "s8"}),
    frozenset({"int32", "s32"}),
    frozenset({"ub", "unified_buffer", "unifiedbuffer", "片上缓存"}),
    frozenset({"gm", "global_memory", "globalmemory", "全局显存", "显存"}),
    frozenset({"l1", "l1_buffer", "l1buffer"}),
    frozenset({"fa", "flashattention", "flash_attention", "attention"}),
    frozenset({"mm", "matmul", "gemm", "矩阵乘"}),
    frozenset({"tiling", "切分", "分块"}),
    frozenset({"doublebuffer", "double_buffer", "双缓冲", "pingpong", "乒乓"}),
    frozenset({"bankconflict", "bank_conflict", "体冲突", "bank冲突"}),
    frozenset({"vector", "vec", "向量单元"}),
    frozenset({"cube", "矩阵单元"}),
    frozenset({"910b", "ascend910b", "dav_c220", "c220"}),
    frozenset({"latency", "duration", "耗时", "延迟", "时延"}),
    frozenset({"bandwidth", "带宽", "吞吐"}),
    frozenset({"precision", "accuracy", "精度", "误差"}),
    frozenset({"pipeline", "流水", "流水线"}),
    frozenset({"mix_aiv", "mix_aiv_1_0", "kernel_type_mix_aiv_1_0", "混合核"}),
    frozenset({"aiv_only", "kernel_type_aiv_only", "纯向量核"}),
    frozenset({"datacopypad", "data_copy_pad", "非对齐搬运", "尾块搬运"}),
    frozenset({"tpipe", "zero_tpipe", "裸抽象", "ub切分"}),
    frozenset({"syncall", "hardevent", "pipebarrier", "跨核同步", "流水同步"}),
    frozenset({"initsocstate", "soc_state", "核初始化"}),
    frozenset({"noinline", "内联", "pipe_v调度"}),
    frozenset({"scalar", "pipe_s", "标量", "标量栈"}),
    frozenset({"mte2", "mte3", "搬运流水", "访存带宽"}),
)

_BM25_K1 = 1.5
_BM25_B = 0.75
_EMBED_CACHE_MAX = 256
_EMBED_CACHE: OrderedDict[str, list[float]] = OrderedDict()
_EMBED_CACHE_LOCK = threading.Lock()

_SYNONYM_LOOKUP: dict[str, frozenset[str]] = {}
for _group in SYNONYM_GROUPS:
    for _term in _group:
        _SYNONYM_LOOKUP[_term] = _group


def _expand_synonyms(token: str) -> frozenset[str]:
    return _SYNONYM_LOOKUP.get(token, frozenset({token}))


def _tokenize(text_value: str) -> list[str]:
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(text_value):
        if _CJK_RE.match(raw):
            tokens.append(raw)
            if len(raw) > 2:
                for i in range(len(raw) - 1):
                    tokens.append(raw[i : i + 2])
            if len(raw) > 3:
                for i in range(len(raw) - 2):
                    tokens.append(raw[i : i + 3])
            continue
        low = raw.casefold()
        tokens.append(low)
        if raw == low and raw.isalnum():
            continue
        split_camel = _CAMEL_BOUNDARY.sub(" ", raw)
        parts = [p.casefold() for p in re.split(r"[\s_.\-]+", split_camel) if p]
        if len(parts) > 1:
            tokens.extend(parts)
            joined = "".join(parts)
            if joined != low:
                tokens.append(joined)
    return tokens


def _equal(left, right) -> bool:
    if isinstance(left, str) and isinstance(right, str):
        return left.casefold() == right.casefold()
    if type(left) in (int, float) and type(right) in (int, float):
        return left == right
    return type(left) is type(right) and left == right


def _interval_match(constraint: dict, value) -> ScopeMatch:
    if type(value) not in (int, float):
        return "UNKNOWN"
    lower = constraint.get("min")
    upper = constraint.get("max")
    if lower is not None:
        if type(lower) not in (int, float):
            return "UNKNOWN"
        if value < lower or (
            value == lower and constraint.get("min_inclusive") is False
        ):
            return "NO_MATCH"
    if upper is not None:
        if type(upper) not in (int, float):
            return "UNKNOWN"
        if value > upper or (
            value == upper and constraint.get("max_inclusive") is False
        ):
            return "NO_MATCH"
    return "MATCH" if lower is not None or upper is not None else "UNKNOWN"


def _dimension_match(constraint, value) -> ScopeMatch:
    if constraint is None or value is None:
        return "UNKNOWN"
    if isinstance(constraint, (str, int, float)) and not isinstance(constraint, bool):
        return "MATCH" if _equal(constraint, value) else "NO_MATCH"
    if (
        isinstance(constraint, list)
        and constraint
        and all(type(item) is int for item in constraint)
    ):
        return "MATCH" if _equal(constraint, value) else "NO_MATCH"
    if not isinstance(constraint, dict):
        return "UNKNOWN"
    keys = constraint.keys()
    if keys == {"exact"}:
        if constraint["exact"] is None:
            return "UNKNOWN"
        return "MATCH" if _equal(constraint["exact"], value) else "NO_MATCH"
    if keys == {"in"} and isinstance(values := constraint["in"], list) and values:
        return "MATCH" if any(_equal(item, value) for item in values) else "NO_MATCH"
    if keys == {"all"} and constraint["all"] is True:
        return "MATCH"
    if keys <= {"min", "max", "min_inclusive", "max_inclusive"}:
        return _interval_match(constraint, value)
    return "UNKNOWN"


def _params_match(scope_params, supplied_params: dict) -> ScopeMatch:
    if scope_params is None:
        return "UNKNOWN" if supplied_params else "MATCH"
    if not isinstance(scope_params, dict):
        return "UNKNOWN"
    keys = scope_params.keys() | supplied_params.keys()
    if not keys:
        return "MATCH"
    unknown = False
    for key in keys:
        match = _dimension_match(scope_params.get(key), supplied_params.get(key))
        if match == "NO_MATCH":
            return "NO_MATCH"
        if match == "UNKNOWN":
            unknown = True
    return "UNKNOWN" if unknown else "MATCH"


def scope_match(entry: ReleaseEntry, context: SearchContext) -> ScopeMatch:
    supplied = context.model_dump(exclude_none=True, include=SCOPE_FIELDS)
    return _scope_match(entry, supplied, context.params or {})


def _scope_match(
    entry: ReleaseEntry, supplied: dict, supplied_params: dict
) -> ScopeMatch:
    scope = entry.payload.get("scope")
    if not isinstance(scope, dict) or not scope:
        return "UNKNOWN"
    dimensions = (scope.keys() | supplied.keys()) - {"params"}
    unknown = False
    for dimension in dimensions:
        if dimension not in SCOPE_FIELDS:
            unknown = True
            continue
        match = _dimension_match(scope.get(dimension), supplied.get(dimension))
        if match == "NO_MATCH":
            return "NO_MATCH"
        if match == "UNKNOWN":
            unknown = True
    if "params" in scope or supplied_params:
        pmatch = _params_match(scope.get("params"), supplied_params)
        if pmatch == "NO_MATCH":
            return "NO_MATCH"
        if pmatch == "UNKNOWN":
            unknown = True
    return "UNKNOWN" if unknown else "MATCH"


def _extract_document(entry: ReleaseEntry) -> tuple[set[str], str, Counter[str]]:
    claim = entry.payload.get("claim")
    aliases = entry.payload.get("aliases", [])
    exact_fields = [str(entry.entry_id), entry.payload.get("legacy_id")]
    if isinstance(claim, dict):
        exact_fields.extend([claim.get("subject"), claim.get("predicate")])
    if isinstance(aliases, list):
        exact_fields.extend(aliases)
    exact = {value.casefold() for value in exact_fields if isinstance(value, str)}
    searchable = json.dumps(
        {
            key: entry.payload.get(key)
            for key in ("claim", "category", "boundary", "error_codes", "scope")
        },
        ensure_ascii=False,
    ).casefold()
    token_counts = Counter(_tokenize(searchable))
    for ex in exact:
        token_counts.update(_tokenize(ex))
    return exact, searchable, token_counts


def _query_groups(query: str) -> list[tuple[str, frozenset[str]]]:
    raw_terms = [t.strip() for t in query.split() if t.strip()]
    groups: list[tuple[str, frozenset[str]]] = []
    for raw in raw_terms:
        low = raw.casefold()
        expanded = set(_expand_synonyms(low))
        for tok in _tokenize(raw):
            expanded.update(_expand_synonyms(tok))
        groups.append((low, frozenset(expanded)))
    return groups


def _bm25_tf(tf: float, doc_len: float, avg_dl: float) -> float:
    if tf <= 0.0:
        return 0.0
    norm = 1.0 - _BM25_B + _BM25_B * (doc_len / max(avg_dl, 1.0))
    return (tf * (_BM25_K1 + 1.0)) / (tf + _BM25_K1 * norm)


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (na * nb)


def _optional_embedding_rerank(
    query: str, docs: list[tuple[UUID, str]]
) -> dict[UUID, float]:
    """Optional OpenAI-compatible embedding cosine boost (silent no-op when unconfigured)."""
    raw_url = os.getenv("APEX_EMBEDDING_URL", "").strip()
    if not raw_url or not query.strip() or not docs:
        return {}
    try:
        from app.platform.commander import validate_provider_base_url

        safe_base = validate_provider_base_url(raw_url, resolve_dns=True)
    except Exception:
        return {}
    endpoint = (
        safe_base
        if safe_base.rstrip("/").endswith("/embeddings")
        else f"{safe_base.rstrip('/')}/embeddings"
    )
    model = os.getenv("APEX_EMBEDDING_MODEL", "text-embedding-3-small").strip()
    api_key = os.getenv("APEX_EMBEDDING_API_KEY", "").strip()

    texts_needed: list[tuple[str, str]] = []
    q_text = query.strip()[:512]
    q_hash = hashlib.sha256(f"{endpoint}|{model}|{q_text}".encode()).hexdigest()

    doc_hashes: list[tuple[UUID, str, str]] = []
    for eid, text_val in docs[:24]:
        d_text = text_val.strip()[:512]
        d_hash = hashlib.sha256(f"{endpoint}|{model}|{d_text}".encode()).hexdigest()
        doc_hashes.append((eid, d_hash, d_text))

    with _EMBED_CACHE_LOCK:
        if q_hash not in _EMBED_CACHE:
            texts_needed.append((q_hash, q_text))
        for _, d_hash, d_text in doc_hashes:
            if d_hash not in _EMBED_CACHE and all(h != d_hash for h, _ in texts_needed):
                texts_needed.append((d_hash, d_text))

    if texts_needed:
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        try:
            resp = httpx.post(
                endpoint,
                headers=headers,
                json={"model": model, "input": [t for _, t in texts_needed]},
                timeout=2.0,
                trust_env=False,
                follow_redirects=False,
            )
            if resp.status_code != 200:
                return {}
            data = resp.json().get("data") or []
            if len(data) != len(texts_needed):
                return {}
            parsed_vecs: list[tuple[str, list[float]]] = []
            for (h, _), vec_obj in zip(texts_needed, data, strict=False):
                emb = vec_obj.get("embedding") if isinstance(vec_obj, dict) else None
                if not isinstance(emb, list) or not emb:
                    return {}
                clean_vec: list[float] = []
                for x in emb:
                    if not isinstance(x, (int, float)) or isinstance(x, bool):
                        return {}
                    fx = float(x)
                    if not math.isfinite(fx):
                        return {}
                    clean_vec.append(fx)
                parsed_vecs.append((h, clean_vec))
            with _EMBED_CACHE_LOCK:
                for h, clean_vec in parsed_vecs:
                    _EMBED_CACHE[h] = clean_vec
                    _EMBED_CACHE.move_to_end(h)
                    while len(_EMBED_CACHE) > _EMBED_CACHE_MAX:
                        _EMBED_CACHE.popitem(last=False)
        except Exception:
            return {}

    with _EMBED_CACHE_LOCK:
        q_vec = _EMBED_CACHE.get(q_hash)
        if not q_vec:
            return {}
        doc_vecs = [(eid, _EMBED_CACHE.get(d_hash)) for eid, d_hash, _ in doc_hashes]

    boosts: dict[UUID, float] = {}
    for eid, d_vec in doc_vecs:
        if d_vec:
            sim = _cosine_similarity(q_vec, d_vec)
            if math.isfinite(sim) and sim > 0.0:
                boosts[eid] = sim * 4.0
    return boosts


def _hybrid_score(
    entry: ReleaseEntry,
    exact: set[str],
    searchable: str,
    token_counts: Counter[str],
    query_groups: list[tuple[str, frozenset[str]]],
    idf: dict[str, float],
    error_codes: set[str],
    *,
    doc_len: float = 1.0,
    avg_dl: float = 1.0,
) -> tuple[bool, float] | None:
    codes = entry.payload.get("error_codes", [])
    if isinstance(codes, list):
        matched_errors = sum(
            isinstance(code, str) and code.casefold() in error_codes for code in codes
        )
    else:
        matched_errors = 0

    if not query_groups:
        return True, float(matched_errors * 8)

    matched_groups = 0
    score = float(matched_errors * 8)

    for primary, variants in query_groups:
        weight = idf.get(primary, 1.0)
        if primary in exact:
            matched_groups += 1
            score += 6.0 * weight
        elif primary in searchable:
            matched_groups += 1
            tf = token_counts.get(primary, 1)
            score += (2.5 + _bm25_tf(float(tf), doc_len, avg_dl)) * weight
        else:
            # Check synonym / sub-token matches
            hit_tf = 0
            for variant in variants:
                if variant in exact:
                    hit_tf = max(hit_tf, 3)
                elif variant in token_counts:
                    hit_tf = max(hit_tf, token_counts[variant])
                elif len(variant) >= 2 and variant in searchable:
                    hit_tf = max(hit_tf, 1)
            if hit_tf > 0:
                matched_groups += 1
                score += (
                    1.8 + 0.65 * _bm25_tf(float(hit_tf), doc_len, avg_dl)
                ) * weight

    if matched_errors > 0 and matched_groups == 0:
        return False, score

    total_groups = len(query_groups)
    full_match = matched_groups == total_groups
    if not full_match:
        # Allow high-coverage fuzzy recall for multi-term natural language queries (>=3 terms)
        if total_groups < 3 or (matched_groups / total_groups) < 0.6:
            return None
    return full_match, score


def rank_entries(
    entries: Iterable[ReleaseEntry], request: SearchRequest
) -> SearchResult:
    query_groups = _query_groups(request.query)
    terms = {term for term, _ in query_groups}
    context = request.context
    supplied = context.model_dump(exclude_none=True, include=SCOPE_FIELDS)
    candidates: list[
        tuple[ReleaseEntry, ScopeMatch, set[str], str, Counter[str], float]
    ] = []
    doc_freq: Counter[str] = Counter()
    total_tokens = 0.0

    for entry in entries:
        match = _scope_match(entry, supplied, context.params)
        if match == "NO_MATCH":
            continue
        # Empty queries only use error codes, scope, enforcement and grade.
        if not query_groups:
            candidates.append((entry, match, set(), "", Counter(), 1.0))
            continue
        exact, searchable, token_counts = _extract_document(entry)
        doc_len = float(sum(token_counts.values()) or 1)
        total_tokens += doc_len
        candidates.append((entry, match, exact, searchable, token_counts, doc_len))
        doc_freq.update(terms & token_counts.keys())

    total_docs = max(1, len(candidates))
    avg_dl = total_tokens / total_docs if candidates else 1.0
    idf = {
        term: math.log(1.0 + (total_docs - df + 0.5) / (df + 0.5))
        for term, df in doc_freq.items()
    }

    error_codes = {code.casefold() for code in request.context.error_codes}

    scored_hits: list[tuple[ReleaseEntry, ScopeMatch, bool, float, str]] = []
    for entry, match, exact, searchable, token_counts, doc_len in candidates:
        scored = _hybrid_score(
            entry,
            exact,
            searchable,
            token_counts,
            query_groups,
            idf,
            error_codes,
            doc_len=doc_len,
            avg_dl=avg_dl,
        )
        if scored is None:
            continue
        full_match, score = scored
        scored_hits.append((entry, match, full_match, score, searchable))

    boosts: dict[UUID, float] = {}

    def priority(item):
        entry, match, full_match, score, _ = item
        return (
            match != "MATCH",
            not full_match,
            ENFORCEMENT_PRIORITY[entry.enforcement],
            -round(score + boosts.get(entry.entry_id, 0.0), 4),
            GRADE_PRIORITY[entry.grade],
            entry.entry_id,
        )

    ranked = sorted(scored_hits, key=priority)
    if query_groups and ranked:
        boosts = _optional_embedding_rerank(
            request.query,
            [(entry.entry_id, text) for entry, _, _, _, text in ranked[:24]],
        )
        if boosts:
            # Start from input order again, preserving stable ties.
            ranked = sorted(scored_hits, key=priority)

    page = []
    remaining = MAX_SEARCH_PAGE_BYTES
    for entry, match, *_ in ranked[request.cursor : request.cursor + request.limit]:
        hit = SearchHit(entry=entry, scope_match=match)
        # Preserve an offset for omitted hits so a client can fetch the next page.
        hit_size = len(hit.model_dump_json().encode("utf-8")) + 1
        if page and hit_size > remaining:
            break
        page.append(hit)
        remaining -= hit_size
    end = request.cursor + len(page)
    return SearchResult(
        release=request.release,
        items=page,
        next_cursor=end if len(ranked) > end else None,
    )


def search_entries(
    session: Session, space_id: UUID, request: SearchRequest
) -> SearchResult:
    entries = load_snapshot(session, space_id, release_seq=request.release)
    return rank_entries(entries, request)
