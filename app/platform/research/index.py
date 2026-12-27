"""Build the evidence graph from immutable records visible at the requested cutoff."""

import json
from collections import Counter, defaultdict
from graphlib import TopologicalSorter
from hashlib import sha256

from .schema import Entry, Lookup


def fingerprint(value):
    return sha256(
        json.dumps(
            value,
            sort_keys=True,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


def consensus(candidates):
    """Missing fields are not implied by any of the other solutions."""
    if not candidates or not all(isinstance(x, dict) for x in candidates):
        return {}
    return {
        k: v
        for k, v in candidates[0].items()
        if all(
            k in row and fingerprint(row[k]) == fingerprint(v) for row in candidates[1:]
        )
    }


def distinct_key(e):
    d = e.data
    if e.kind == "evidence" and d.get("artifact_hash"):
        return ("artifact", d["artifact_hash"])
    if e.kind == "observation" and (d.get("submission_id") or d.get("run_id")):
        return (
            "measurement",
            fingerprint(
                [
                    d.get(k)
                    for k in (
                        "submission_id",
                        "run_id",
                        "case_id",
                        "metric",
                        "window",
                        "snapshot_id",
                        "unit",
                    )
                ]
                + [e.attribute, e.context]
            ),
        )
    if e.kind == "claim":
        return (
            "claim",
            fingerprint(
                [e.subject, e.attribute, e.context, e.value_state, d.get("value")]
            ),
        )
    return (e.kind, e.id)


def graph(entries, context):
    state, conflicts, _ = _reviewed_graph(entries, context)
    return state, conflicts


def _reviewed_graph(entries, context):
    state = {}
    conflicts = defaultdict(set)
    groups = defaultdict(list)
    children = defaultdict(set)
    for key, e in entries.items():
        for ref in e.parents:
            children[ref].add(key)
            # Check the dependency directly. set.issubset(dict) copies every
            # key in the ledger even when the record has no dependencies.
            if ref not in entries:
                state.setdefault(key, "review")
        if e.kind == "quarantine":
            state.setdefault(key, "review")
        if e.supersedes:
            state[e.supersedes] = {"withdraw": "withdrawn", "review": "review"}.get(
                e.data.get("action"), "superseded"
            )
        # A withdrawal decision targets its dependencies. A revision of that
        # decision targets the decision itself and must be applied first.
        if e.acceptance == "withdrawn" and e.kind != "acceptance":
            state[key] = "withdrawn"
        elif e.validity == "invalid" or e.execution in ("failed", "interrupted"):
            state.setdefault(key, "review")
        if e.kind == "claim":
            groups[fingerprint([e.subject, e.attribute, e.context])].append(e)
        if context and e.context:
            if any(k in context and context[k] != v for k, v in e.context.items()):
                state.setdefault(key, "historical")
            elif e.context.keys() - context.keys():
                state.setdefault(key, "conditional")
    for key, e in entries.items():
        if e.verdict == "conflict" or e.value_state == "CONFLICT":
            state.setdefault(key, "conflict")
    _propagate(state, children)
    # An acceptance can itself be reviewed. Decide its status before applying
    # it to any of its targets, independently of the input dictionary order.
    decisions = defaultdict(list)
    for key, decision in entries.items():
        if decision.kind == "acceptance" and key not in state:
            for target in decision.depends_on:
                decisions[target].append(key)
    reviews = {}
    priority = {"withdrawn": 2, "returned": 1}
    for target in TopologicalSorter(decisions).static_order():
        active = (
            entries[i] for i in reversed(decisions.get(target, ())) if i not in state
        )
        decision = max(
            active, key=lambda e: priority.get(e.acceptance, 0), default=None
        )
        if decision is None:
            continue
        reviews[target] = decision
        if decision.acceptance == "withdrawn":
            state[target] = "withdrawn"
        elif decision.acceptance == "returned":
            state.setdefault(target, "review")
    _propagate(state, children)
    for items in groups.values():
        active = [
            e
            for e in items
            if e.id not in state
            and e.verdict == "confirmed"
            and e.data.get("form", "exact") == "exact"
        ]
        if len({distinct_key(e) for e in active}) > 1:
            for e in active:
                conflicts[e.id].update(x.id for x in active if x.id != e.id)
                state[e.id] = "conflict"
    _propagate(state, children)
    # Keep effective negative decisions visible even though invalidating the
    # target also propagates to its dependants, including the decision itself.
    reviews = {
        k: review
        for k, review in reviews.items()
        if review.id not in state or review.acceptance in priority
    }
    return state, conflicts, reviews


def _propagate(state, children):
    pending = list(state)
    while pending:
        parent = pending.pop()
        for child in children[parent]:
            reason = "conditional" if state[parent] == "conditional" else "review"
            if child not in state or (
                state[child] == "conditional" and reason == "review"
            ):
                state[child] = reason
                pending.append(child)


def _link_index(entries):
    # Trace links also cover refutations and revisions. Only parents carry
    # review state in _reviewed_graph.
    parents = {k: e.links for k, e in entries.items()}
    children = defaultdict(list)
    for k, values in parents.items():
        for p in values:
            children[p].append(k)
    return parents, children


def connected(entries, root, *, downstream_only=False):
    return _connected(_link_index(entries), root, downstream_only=downstream_only)


def _connected(index, root, *, downstream_only=False):
    # Ancestors and dependants, without pulling in unrelated siblings.
    parents, children = index
    result = set()
    for links in (children,) if downstream_only else (parents, children):
        todo = [root]
        seen = set()
        while todo:
            k = todo.pop()
            if k in seen or k not in parents:
                continue
            seen.add(k)
            todo.extend(links.get(k, ()))
        result.update(seen)
    return result


def summary(entries, results, state):
    submissions = set()
    versions = set()
    files = set()
    measurements = set()
    claims = set()
    pairs = set()
    values = defaultdict(dict)
    grades = Counter()
    independent = Counter()
    for k, e in entries.items():
        d = e.data
        if e.kind == "claim":
            claims.add(distinct_key(e))
            grades[e.grade] += 1
        if e.kind in ("observation", "snapshot", "evidence"):
            sub = d.get("submission_id")
            if sub and e.execution == "success" and e.validity in ("valid", "partial"):
                submissions.add(sub)
                if d.get("version_hash") and type(d.get("actual_score")) in (
                    int,
                    float,
                ):
                    values[d["version_hash"]][sub] = d["actual_score"]
        if e.kind == "observation":
            measurements.add(distinct_key(e))
        if d.get("artifact_hash"):
            files.add(d["artifact_hash"])
        if d.get("version_hash"):
            versions.add(d["version_hash"])
        r = results[k]
        if e.kind == "feedback" and "actual_delta" in r and k not in state:
            pair = tuple(sorted([r["baseline_hash"], r["candidate_hash"]]))
            pairs.add(pair)
            independent[(r["kind"], pair)] += 1
    return dict(
        counts=dict(Counter(e.kind for e in entries.values())),
        distinct_receipts=len(submissions),
        distinct_versions=len(versions),
        distinct_artifacts=len(files),
        distinct_measurements=len(measurements),
        distinct_claims=len(claims),
        grades=dict(grades),
        unknown=sum(
            e.kind == "claim" and e.value_state in ("UNKNOWN", "UNTESTED")
            for e in entries.values()
        ),
        conflicts=sum(state.get(k) == "conflict" for k in entries),
        same_code_ranges=[
            {
                "version_hash": v,
                "n": len(scores),
                "observed_range": max(scores.values()) - min(scores.values()),
            }
            for v, scores in values.items()
            if len(scores) > 1
        ],
        version_pairs=len(pairs),
        pairs_by_kind=dict(Counter(k[0] for k in independent)),
    )


def render(rows, q: Lookup):
    entries = {k: Entry.model_validate(row.record_json) for k, row in rows.items()}
    state, conflicts, reviews = _reviewed_graph(entries, q.context)
    results = {k: r.result_json for k, r in rows.items()}
    links = _link_index(entries) if q.entry_id else None
    trace = _connected(links, q.entry_id) if links is not None else None
    role_kinds = {
        "probe": (
            "claim",
            "relation",
            "request",
            "batch",
            "observation",
            "question",
            "quarantine",
            "calculation",
        ),
        "optimization": (
            "experiment",
            "observation",
            "prediction",
            "feedback",
            "snapshot",
            "calculation",
            "claim",
        ),
        "planning": (
            "decision",
            "acceptance",
            "revision",
            "prediction",
            "feedback",
            "claim",
            "calculation",
            "question",
        ),
    }

    def selected(e):
        if trace is not None and e.id not in trace:
            return False
        if (
            q.question_id
            and e.question_id != q.question_id
            and not (
                e.kind == "observation"
                and isinstance(e.data.get("question_ids"), list)
                and q.question_id in e.data["question_ids"]
            )
        ):
            return False
        if q.subject and e.subject != q.subject:
            return False
        if q.version_hash and q.version_hash not in (
            e.data.get("version_hash"),
            e.data.get("baseline_hash"),
            e.data.get("candidate_hash"),
            e.context.get("version_hash"),
        ):
            return False
        if q.view in ("case_profile", "group_profile"):
            return (
                e.kind in ("claim", "relation", "observation")
                and e.data.get("subject_kind", "case") == q.view.split("_")[0]
            )
        if q.view == "knowledge_gaps":
            return (
                e.id in state
                or bool(results[e.id].get("missing"))
                or (
                    e.kind == "claim"
                    and (
                        e.verdict == "unknown"
                        or e.value_state in ("UNKNOWN", "UNTESTED")
                    )
                )
            )
        if q.view == "experiment_history":
            return e.kind == "experiment"
        if q.view == "counterexamples":
            return bool(
                e.refutes
                or e.data.get("regressions")
                or e.execution == "failed"
                or results[e.id].get("regressed")
                or results[e.id].get("direction_match") is False
            )
        if q.view == "compare_versions":
            return e.operation == "compare_versions"
        if q.view == "prediction_review":
            return e.operation in (
                "forecast",
                "feedback",
                "backtest",
                "calibrate",
                "explain_error",
            )
        if q.view == "handoff":
            return e.kind in role_kinds[q.role] or e.id in state or bool(e.refutes)
        return True

    visible = {k: e for k, e in entries.items() if selected(e)}
    out = []
    for key in list(visible)[::-1][q.offset : q.offset + q.limit]:
        e = entries[key]
        x = dict(
            id=key,
            kind=e.kind,
            subject=e.subject,
            attribute=e.attribute,
            grade=e.grade,
            verdict=e.verdict,
            execution=e.execution,
            validity=e.validity,
            acceptance=reviews.get(key, e).acceptance,
            acceptance_id=reviews[key].id if key in reviews else None,
            value_state=e.value_state,
            applicability=state.get(
                key, "conditional" if e.verdict == "conditional" else "current"
            ),
            conflicts=sorted(conflicts[key]),
        )
        if e.restricted:
            x["restricted"] = True
            x["reference"] = e.data.get("approved_ref")
        else:
            x["result"] = results[key]
            if results[key].get("missing"):
                x["applicability"] = state.get(key, "review")
            if e.kind == "claim" and e.verdict == "unknown":
                x["applicability"] = state.get(key, "review")
            if e.kind == "claim":
                x["usable_as_confirmed"] = (
                    x["acceptance"] == "accepted"
                    and e.verdict == "confirmed"
                    and e.validity == "valid"
                    and x["applicability"] == "current"
                )
            if e.supersedes:
                if links is None:
                    links = _link_index(entries)
                affected = _connected(links, e.supersedes, downstream_only=True)
                x["affected"] = {
                    kind: sorted(
                        i
                        for i in affected
                        if entries[i].kind == kind and state.get(i) == "review"
                    )
                    for kind in (
                        "claim",
                        "calculation",
                        "prediction",
                        "decision",
                        "feedback",
                    )
                }
            x["summary"] = {
                k: e.data[k]
                for k in (
                    "value",
                    "limits",
                    "unknown",
                    "method",
                    "hit",
                    "regressions",
                    "retry_conditions",
                    "alternatives",
                    "risk",
                    "budget",
                    "tested",
                    "unconfirmed",
                    "untested",
                    "history_budget",
                    "baseline_hash",
                    "candidate_hash",
                    "version_hash",
                    "window",
                    "drift",
                    "platform_status",
                    "excluded",
                    "not_excluded",
                    "impact",
                    "basis",
                    "unit",
                    "recommendation",
                    "assumptions",
                    "missing_reason",
                    "review_status",
                )
                if k in e.data
            }
            if q.level >= 2:
                x.update(
                    context=e.context,
                    reason=e.reason,
                    depends_on=e.depends_on,
                    supports=e.supports,
                    refutes=e.refutes,
                    supersedes=e.supersedes,
                    inputs=e.inputs,
                    observed_at=e.observed_at,
                    available_at=e.available_at,
                )
            if q.level == 3:
                x.update(
                    record=rows[key].record_json,
                    fingerprint=rows[key].fingerprint,
                    recorded_at=rows[key].created_at,
                    actor_id=str(rows[key].actor_id),
                )
        out.append(x)
    return {
        "scope": q.scope.model_dump(),
        "view": q.view,
        "role": q.role,
        "summary": summary(visible, results, state),
        "total": len(visible),
        "offset": q.offset,
        "items": out,
    }
