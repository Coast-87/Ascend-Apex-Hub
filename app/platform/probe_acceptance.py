"""Atomic decisions and their projection to the existing research ledger."""

from datetime import UTC, datetime

from app.platform.probe_plans import Attempt, Event, check, digest
from app.platform.research import ledger as research
from app.platform.research.index import consensus, graph
from app.platform.research.schema import Batch, Entry

REQUIRED = {
    "P1": {"attribute"},
    "P2": {"denominator", "overlap"},
    "P3": {"rule", "residual"},
    "P4": {"direction", "control_hit"},
    "P5": {"perturbation", "sensitivity"},
    "P6": {"repeats", "device", "window", "drift"},
}


def key_for(task, claim, revision):
    return "probe-claim-" + digest(task, claim, revision)


def current(ledger, task, cid, rev):
    decision = ledger.find("review_claim", task, cid, rev)
    if (
        not decision
        or ledger.find("withdraw_claim", task, cid, rev)
        or ledger.find("claim_record", task, cid, rev + 1)
    ):
        return None
    return decision.payload["result"]


def can_reuse(ledger, task, cid, rev):
    decision = current(ledger, task, cid, rev)
    return bool(
        decision
        and decision["acceptance"] == "accepted"
        and decision["verdict"] == "confirmed"
        and _current_entry(ledger, task, cid, rev, decision)
    )


def _current_entry(ledger, task, cid, rev, decision):
    # Also honor corrections made through the B ledger directly.
    from app.platform.probe_protocol import Save

    row = ledger.find("review_claim", task, cid, rev)
    scope = Save.model_validate(
        ledger.find("save", task, row.revision).payload["document"]
    ).brief.scope
    cache = getattr(ledger, "_state_cache", {})
    k = digest(scope.model_dump())
    if k not in cache:
        rows = research._load(ledger.db, ledger.space, scope)
        entries = {
            name: Entry.model_validate(r.record_json) for name, r in rows.items()
        }
        cache[k] = entries.keys() - graph(entries, {})[0].keys()
        ledger._state_cache = cache
    return decision["entry_id"] in cache[k]


def progress(ledger, save):
    rows = ledger.db.scalars(
        ledger.events("claim_record").where(
            Event.task_id == ledger.task, Event.revision == save.revision
        )
    )
    return progress_for_claims(ledger, save, rows)


def progress_for_claims(ledger, save, rows):
    latest = {}
    for r in rows:
        c = r.payload
        if c["claim_revision"] > latest.get(c["claim_id"], {}).get("claim_revision", 0):
            latest[c["claim_id"]] = c
    answers = {}
    for c in latest.values():
        d = current(ledger, ledger.task, c["claim_id"], c["claim_revision"])
        answers.setdefault(c["question_id"], []).append(d)
    done = []
    confirmed = []
    for qid, items in answers.items():
        if len(items) != 1 or not items[0]:
            continue
        d = items[0]
        if d["acceptance"] != "accepted":
            continue
        if d["verdict"] != "unknown" and not _current_entry(
            ledger, ledger.task, d["claim_id"], d["claim_revision"], d
        ):
            continue
        done.append(qid)
        if d["verdict"] == "confirmed":
            confirmed.append(qid)
    unresolved = sorted({q.question_id for q in save.brief.questions} - set(done))
    return dict(
        resolved=sorted(done),
        confirmed=sorted(confirmed),
        remaining=unresolved,
        status="pending"
        if not any(any(x) for x in answers.values())
        else "partial"
        if unresolved
        else "accepted",
    )


def project(ledger, principal, save, claim, q, cmd, obs, result):
    # Append the observation once even when several questions cite it.
    entries = []
    refs = {}
    for r in obs:
        o = r.payload
        key = "probe-observation-" + digest(ledger.task, o["observation_id"])
        refs[o["observation_id"]] = key
        # Only a persisted adapter receipt can supply a direct source fingerprint.
        native = (
            ledger.find("adapter_report", o["attempt_id"]) if o["attempt_id"] else None
        )
        evidence = {"artifact_hash": digest(native.payload)} if native else {}
        observed = datetime.fromisoformat(o["measured_at"])
        check(observed <= datetime.now(UTC), "FUTURE_OBSERVATION", 422)
        entries.append(
            Entry(
                id=key,
                kind="observation",
                available_at=max(observed, r.created_at),
                observed_at=o["measured_at"],
                execution="success" if o["value"] is not None else "unknown",
                validity="valid"
                if o["hit"] == "yes" and o["value"] is not None
                else "unknown",
                data={
                    **o,
                    **evidence,
                    "run_id": o["source"],
                    "metric": save.plan.observable,
                },
            )
        )
    prior = None
    if cmd.claim_revision > 1:
        prev = ledger.find(
            "review_claim", ledger.task, cmd.claim_id, cmd.claim_revision - 1
        )
        if prev and not ledger.find(
            "withdraw_claim", ledger.task, cmd.claim_id, cmd.claim_revision - 1
        ):
            prior = prev.payload["result"]["entry_id"]
    now = datetime.now(UTC)
    entries.append(
        Entry(
            id=result["entry_id"],
            kind="claim",
            question_id=q.question_id,
            subject=q.subject,
            attribute=q.attribute,
            available_at=now,
            reason=cmd.reason,
            execution=result["execution"],
            validity=result["validity"],
            verdict=cmd.verdict
            if cmd.acceptance in {"accepted", "partial"}
            else "unknown",
            acceptance=cmd.acceptance,
            grade=cmd.grade if cmd.acceptance in {"accepted", "partial"} else "UNKNOWN",
            value_state=cmd.value_state,
            supports=[refs[k] for k in claim["observation_ids"]],
            refutes=[refs[k] for k in claim["counterevidence"]],
            depends_on=result["dependencies"],
            supersedes=prior,
            context={
                "condition": claim["conditions"],
                "baseline": save.brief.baseline,
                "environment": save.plan.environment or "unknown",
                "window": save.plan.window or "unknown",
                "target": save.brief.target_signature,
            },
            data={
                "value": claim["value"],
                "unknown": claim["unknown"],
                "details": cmd.details,
                "interval": cmd.interval,
                "solutions": cmd.solutions,
                "relaxed_solutions": cmd.relaxed_solutions,
                "checks": result["checks"],
                "task_id": str(ledger.task),
                "revision": save.revision,
                "counterevidence": claim["counterevidence"],
            },
        )
    )
    batch = Batch(
        scope=save.brief.scope,
        producer="probe-v2",
        protocol_version="2",
        skill_version=save.plan.skill_version,
        entries=entries,
        dry_run=cmd.dry_run,
    )
    research.ingest(ledger.db, principal, batch)


def review(ledger, principal, save, cmd):
    check(ledger.admin, "MAINTAINER_REQUIRED", 403)
    ref = (ledger.task, cmd.claim_id, cmd.claim_revision)
    doc = cmd.model_dump(mode="json", exclude={"dry_run"})
    withdrawing = cmd.acceptance == "withdrawn"
    kind = "withdraw_claim" if withdrawing else "review_claim"
    previous = ledger.find(kind, *ref)
    if previous:
        check(previous.payload["document"] == doc, "REVIEW_CONFLICT")
        return {**previous.payload["result"], "replayed": True}
    row = ledger.find("claim_record", *ref)
    check(
        row
        and row.revision == cmd.revision
        and row.payload["question_id"] == cmd.question_id,
        "UNKNOWN_CLAIM",
    )
    claim = row.payload
    q = ledger.questions[cmd.question_id]
    entry = key_for(*ref)
    if withdrawing:
        check(ledger.find("review_claim", *ref), "NOT_REVIEWED")
        research.ingest(
            ledger.db,
            principal,
            Batch(
                scope=save.brief.scope,
                producer="probe-v2",
                protocol_version="2",
                dry_run=cmd.dry_run,
                entries=[
                    Entry(
                        id="withdraw-" + entry,
                        kind="revision",
                        available_at=datetime.now(UTC),
                        supersedes=entry,
                        reason=cmd.reason,
                        data={"action": "withdraw"},
                    )
                ],
            ),
        )
        result = {"entry_id": entry, "acceptance": "withdrawn"}
    else:
        check(
            not ledger.find(
                "claim_record", ledger.task, cmd.claim_id, cmd.claim_revision + 1
            ),
            "SUPERSEDED_CLAIM",
        )
        obs = [
            ledger.find("observation", ledger.task, k)
            for k in claim["observation_ids"] + claim["counterevidence"]
        ]
        check(
            all(
                o
                and o.revision == cmd.revision
                and q.question_id in o.payload["question_ids"]
                for o in obs
            ),
            "INVALID_OBSERVATION",
        )
        data = [r.payload for r in obs[: len(claim["observation_ids"])]]
        answer = claim["value"]
        if cmd.failure_attempt:
            fail = ledger.find("adapter_report", cmd.failure_attempt)
            check(
                fail
                and fail.task_id == ledger.task
                and fail.revision == save.revision
                and fail.payload["execution"] != "success",
                "INVALID_FAILURE",
            )
            a = ledger.db.get(Attempt, cmd.failure_attempt)
            check(
                a
                and a.space_id == ledger.space
                and q.question_id
                in ledger.find("request", a.actor_id, a.request_id).payload["document"][
                    "question_ids"
                ],
                "INVALID_FAILURE",
            )
            execution = fail.payload["execution"]
        else:
            execution = (
                "success"
                if data and all(o["value"] is not None for o in data)
                else "unknown"
            )
        known = cmd.verdict in {"range", "confirmed", "conditional"}
        accepting = cmd.acceptance in {"accepted", "partial"}
        check(
            known == (cmd.value_state in {"VALUE", "FALSE"})
            and (cmd.verdict == "conflict") == (cmd.value_state == "CONFLICT"),
            "VALUE_STATE_MISMATCH",
            422,
        )
        check(not known or answer is not None, "MISSING_CLAIM_VALUE", 422)
        check(
            cmd.value_state != "FALSE" or answer.lower() == "false",
            "VALUE_STATE_MISMATCH",
            422,
        )
        deps = []
        for k in claim["dependencies"]:
            # Bind the revision visible when the dependent claim was recorded.
            # A later correction requires a new dependent claim, never silent rebinding.
            parent = ledger.db.scalar(
                ledger.events("claim_record")
                .where(
                    Event.task_id == ledger.task,
                    Event.revision == row.revision,
                    Event.created_at <= row.created_at,
                    Event.payload["claim_id"].as_string() == k,
                )
                .order_by(Event.payload["claim_revision"].as_integer().desc())
                .limit(1)
            )
            if parent:
                rev = parent.payload["claim_revision"]
                if can_reuse(ledger, ledger.task, k, rev):
                    deps.append(key_for(ledger.task, k, rev))
        agreed = True
        if cmd.solutions is not None or cmd.relaxed_solutions is not None:
            agreed = bool(cmd.solutions) and all(
                consensus(s).get(q.attribute) == answer
                for s in (cmd.solutions, cmd.relaxed_solutions)
                if s is not None
            )
        if cmd.verdict == "range":
            agreed = bool(cmd.interval and cmd.interval[0] <= cmd.interval[1])
            if agreed:
                for candidates in (cmd.solutions, cmd.relaxed_solutions):
                    if candidates is None:
                        continue
                    try:
                        agreed = (
                            agreed
                            and bool(candidates)
                            and all(
                                cmd.interval[0]
                                <= float(c[q.attribute])
                                <= cmd.interval[1]
                                for c in candidates
                            )
                        )
                    except (KeyError, ValueError):
                        agreed = False
            if cmd.relaxed_solutions is not None and not cmd.solutions:
                agreed = False
        matching = all(
            o["window"] == save.plan.window and o["version"] == save.brief.baseline
            for o in data
        )
        checks = dict(
            source=bool(data) and all(o["source"] for o in data),
            scope=bool(
                save.plan.environment
                and save.plan.material_ref
                and claim["conditions"] == q.condition
            ),
            hit=bool(data) and all(o["hit"] == "yes" for o in data),
            comparable=matching and bool(data) and len({o["unit"] for o in data}) == 1,
            identifiable=bool(known and agreed and not claim["counterevidence"]),
            sufficient=execution == "success"
            and len(deps) == len(claim["dependencies"])
            and REQUIRED[q.problem_type] <= cmd.details.keys()
            and cmd.grade not in {"UNKNOWN", "D"},
        )
        if accepting:
            ledger.live(save, ledger.latest())
            if known and cmd.grade == "A":
                check(
                    not cmd.solutions and not cmd.relaxed_solutions,
                    "DERIVATION_REQUIRES_GRADE_B",
                )
                check(
                    all(str(o["value"]) == answer for o in data),
                    "DIRECT_VALUE_MISMATCH",
                )
                check(
                    all(
                        o["attempt_id"]
                        and ledger.find("adapter_report", o["attempt_id"])
                        for o in data
                    ),
                    "DIRECT_RECEIPT_REQUIRED",
                )
            if known and q.problem_type == "P2":
                denominator = cmd.details.get("denominator", "")
                check(
                    denominator.isascii()
                    and denominator.isdecimal()
                    and int(denominator) > 0,
                    "INVALID_DENOMINATOR",
                )
            if known and q.problem_type == "P6":
                repeats = cmd.details.get("repeats", "")
                check(
                    repeats.isascii()
                    and repeats.isdecimal()
                    and int(repeats) >= 2
                    and cmd.details.get("window") == save.plan.window,
                    "MISSING_REPEAT_CONTEXT",
                )
            if (
                known
                and cmd.verdict == "confirmed"
                and q.problem_type == "P1"
                and not cmd.solutions
            ):
                # A derived value that differs from the readings needs an explicit derivation.
                check(
                    all(str(o["value"]) == answer for o in data)
                    or (cmd.grade == "B" and cmd.details.get("derivation")),
                    "UNEXPLAINED_VALUE",
                )
            if known:
                check(all(checks.values()), "INSUFFICIENT_EVIDENCE")
                check(
                    q.problem_type != "P1" or cmd.details["attribute"] == q.attribute,
                    "ATTRIBUTE_MISMATCH",
                )
                check(
                    cmd.verdict != "conditional" or cmd.acceptance == "partial",
                    "CONDITIONAL_ONLY",
                )
            else:
                check(
                    cmd.verdict == "unknown"
                    and claim["unknown"]
                    and cmd.value_state == "UNKNOWN",
                    "UNKNOWN_REASON_REQUIRED",
                )
        result = dict(
            entry_id=entry,
            execution=execution,
            validity="valid"
            if all(checks.values())
            else "unknown"
            if not known
            else "invalid",
            checks=checks,
            acceptance=cmd.acceptance,
            verdict=cmd.verdict,
            claim_id=cmd.claim_id,
            claim_revision=cmd.claim_revision,
            dependencies=deps,
        )
        project(ledger, principal, save, claim, q, cmd, obs, result)
    if not cmd.dry_run:
        ledger.record(kind, ref, save.revision, {"document": doc, "result": result})
        ledger._state_cache = {}
        if ledger.latest().revision == save.revision:
            summary = progress(ledger, save)
            if summary["status"] == "accepted":
                ledger.interrupt(save.revision)
    return {**result, "dry_run": cmd.dry_run, "replayed": False}
