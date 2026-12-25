"""A13 decoded tables -> scoped journal entries. Files and paths are never opened."""

from hashlib import sha256

from .index import fingerprint
from .schema import Batch, Entry, Handoff


def _links(raw):
    if isinstance(raw, list):
        return raw
    return [
        v.strip()
        for v in str(raw or "").split(";")
        if v.strip() not in ("", "UNKNOWN", "NA")
    ]


def convert(bundle: Handoff):
    from .ledger import contains_restricted

    if contains_restricted(bundle.summary) or contains_restricted(bundle.tables):
        raise ValueError("only sanitized references may be imported")
    meta = bundle.summary
    batch = meta.get("batch_id")
    question = meta.get("question_id")
    questions = meta.get("question_ids", [question])
    supplied = bundle.scope.model_dump()

    def quarantine(reason):
        return Batch(
            scope=bundle.scope,
            entries=[
                Entry(
                    id="legacy:"
                    + fingerprint(bundle.model_dump(mode="json", exclude={"dry_run"})),
                    kind="quarantine",
                    available_at=bundle.available_at,
                    reason=reason,
                    data={
                        "missing_reason": reason,
                        "archive": bundle.model_dump(mode="json", exclude={"dry_run"}),
                    },
                )
            ],
            producer="handoff",
            dry_run=bundle.dry_run,
        )

    if (
        not batch
        or not isinstance(questions, list)
        or not questions
        or not all(isinstance(q, str) and q.strip() for q in questions)
        or len(set(questions)) != len(questions)
        or (question and question not in questions)
        or not meta.get("operator")
        or any(meta.get(k, v) != v for k, v in supplied.items())
    ):
        return quarantine("missing or conflicting handoff identity")
    if (
        meta["operator"].casefold() != supplied["op_slug"].casefold()
        and "op_slug" not in meta
    ):
        return quarantine("explicit operator mapping required")
    if any(
        row.get("batch_id", batch) != batch
        for table in bundle.tables.values()
        for row in table
    ):
        return quarantine("ambiguous batch alias")
    question = question or (questions[0] if len(questions) == 1 else None)
    entries = []

    def key(kind, alias):
        return (
            "a13:" + sha256(f"{len(batch)}:{batch}:{kind}:{alias}".encode()).hexdigest()
        )

    def add(kind, alias, d, **kw):
        entries.append(
            Entry(
                id=key(kind, alias),
                kind=kind,
                batch_id=batch,
                question_id=kw.pop("qid", question),
                available_at=bundle.available_at,
                data=d,
                **kw,
            )
        )

    for qid in questions:
        add("question", qid, {"goal": meta.get("goal")}, qid=qid)
    add("batch", batch, meta, depends_on=[e.id for e in entries])
    parent = [entries[-1].id]
    for alias, ref in meta.get("source_map", {}).items():
        add("evidence", alias, {"alias": alias, "source_ref": ref}, depends_on=parent)
    for kind, table, field in [
        ("request", "costs", "request_id"),
        ("observation", "observations", "observation_id"),
        ("claim", "conclusions", "conclusion_id"),
        ("relation", "relations", "relation_id"),
    ]:
        for row in bundle.tables.get(table, []):
            if not row.get(field):
                return quarantine("missing row identity")
            alias = row[field]
            raw = dict(row)
            qid = row.get("question_id", question)
            if qid is not None and qid not in questions:
                return quarantine("unknown question reference")
            if kind == "claim" and (
                not qid or (len(questions) > 1 and "question_id" not in row)
            ):
                return quarantine("missing atomic question")
            if kind == "observation" and len(questions) > 1:
                linked = _links(row.get("question_ids") or row.get("question_id"))
                if not linked or not set(linked) <= set(questions):
                    return quarantine("unknown observation scope")
                raw["question_ids"] = linked
            if kind == "claim" and len(questions) > 1:
                for x in _links(row.get("observation_ids")):
                    if not any(
                        e.id == key("observation", x)
                        and qid in e.data.get("question_ids", [])
                        for e in entries
                    ):
                        return quarantine("observation outside claim scope")
            kw = {
                "depends_on": parent.copy(),
                "execution": {
                    "成功": "success",
                    "失败": "failed",
                    "中断": "interrupted",
                    "未执行": "pending",
                    "执行中": "running",
                }.get(row.get("execution"), "unknown"),
                "validity": {
                    "有效": "valid",
                    "部分有效": "partial",
                    "无效": "invalid",
                }.get(row.get("validity"), "unknown"),
            }
            if kind == "observation":
                kw["observed_at"] = row.get("observed_at")
                kw["depends_on"] += [
                    key("evidence", x) for x in _links(row.get("source_id"))
                ]
                kw["depends_on"] += [
                    key("request", r["request_id"])
                    for r in bundle.tables.get("costs", [])
                    if alias in _links(r.get("observation_id"))
                ]
            elif kind == "claim":
                raw["claim_id"] = key(kind, alias)
                refs = [
                    key("observation", x) for x in _links(row.get("observation_ids"))
                ] + [key("evidence", x) for x in _links(row.get("source_ids"))]
                verdict = {
                    "已确认": "confirmed",
                    "范围确认": "range",
                    "条件推断": "conditional",
                    "冲突": "conflict",
                }.get(row.get("verdict"), "unknown")
                grade = row.get("grade", "UNKNOWN")
                value = row.get("value")
                state = (
                    value
                    if value in ("UNKNOWN", "UNTESTED", "FALSE", "NA", "CONFLICT")
                    else ("UNKNOWN" if value is None else "VALUE")
                )
                if grade == "A":
                    grade = (
                        "UNKNOWN"  # archive label alone cannot verify original bytes
                    )
                if (
                    not refs
                    or not any(
                        x.id in refs
                        and x.execution == "success"
                        and x.validity == "valid"
                        for x in entries
                    )
                    or grade not in ("B", "C")
                    or state not in ("VALUE", "FALSE")
                ) and verdict in ("confirmed", "range"):
                    verdict = "unknown"
                kw.update(
                    subject=row.get("scope") or question,
                    attribute=row.get("claim") or alias,
                    supports=refs,
                    grade=grade,
                    verdict=verdict,
                    value_state=state,
                )
            elif kind == "relation":
                kw["depends_on"] += [
                    key("claim", x) for x in _links(row.get("conclusion_ids"))
                ]
            add(kind, alias, raw, qid=qid, **kw)
    ids = {e.id for e in entries}
    if len(ids) != len(entries) or any(e.links - ids for e in entries):
        return quarantine("incomplete or duplicated handoff references")
    return Batch(
        scope=bundle.scope,
        producer=meta.get("producer", "handoff"),
        protocol_version=meta.get("protocol_version", "legacy"),
        skill_version=meta.get("skill_version"),
        entries=entries,
        dry_run=bundle.dry_run,
    )
