from collections import defaultdict
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from itertools import combinations
from json import dumps
from math import isfinite
from re import fullmatch

from app.governance.scope import (
    Overlap,
    covers_scope,
    scope_fields,
    scope_overlap,
    unknown_scope_fields,
)


class Action(StrEnum):
    CREATE_ENTRY = "CREATE_ENTRY"
    MERGE_EVIDENCE = "MERGE_EVIDENCE"
    CREATE_REVISION = "CREATE_REVISION"
    SPLIT_SCOPE = "SPLIT_SCOPE"
    MARK_DISPUTED = "MARK_DISPUTED"
    REQUEST_VERIFICATION = "REQUEST_VERIFICATION"
    REJECT = "REJECT"
    NEEDS_EVIDENCE = "NEEDS_EVIDENCE"
    PROTECTED_REVIEW = "PROTECTED_REVIEW"


@dataclass(frozen=True)
class Decision:
    action: Action
    reason_codes: tuple[str, ...]
    overlap: Overlap = Overlap.UNKNOWN
    targets: tuple[dict, ...] = ()
    evidence_ids: tuple[str, ...] = ()
    evidence_fingerprints: tuple[str, ...] = ()
    verification_spec: dict | None = None
    base_head_seq: int | None = None
    schema_version: int = 1


@dataclass(frozen=True)
class Observation:
    evidence_id: str
    artifact_hash: str
    fingerprint: str
    problem_id: str
    effect: str

    @property
    def identities(self) -> tuple[str, str]:
        return self.fingerprint, f"artifact:{self.artifact_hash}"


_PROTECTED = {"hard_ban", "protected_rule"}
_ENVIRONMENT = {"soc", "arch", "cann", "operator"}
_EXPERIMENT_STRINGS = _ENVIRONMENT | {
    "dtype",
    "problem_id",
    "experiment_id",
    "workspace_id",
    "round_id",
    "device_fingerprint",
    "compiler",
    "case_signature",
    "build_vendor",
    "profiling_protocol",
    "measurement_unit",
}
_DIGESTS = ("baseline_code_hash", "candidate_code_hash", "artifact_sha256")
_FINGERPRINT_FIELDS = (
    "soc",
    "arch",
    "cann",
    "device_fingerprint",
    "compiler",
    "build_flags",
    "baseline_code_hash",
    "candidate_code_hash",
    "dataset",
    "seed",
    "case_signature",
    "dtype",
    "format",
    "layout",
    "total_bytes",
    "shape",
    "correctness_result",
    "build_vendor",
    "opp_path_verified",
    "profiling_protocol",
    "warm",
    "first3",
    "repetition_count",
    "measurement_unit",
    "baseline_metrics",
    "candidate_metrics",
)
_TIME_UNITS = {
    "ns": {"ns"},
    "us": {"us", "µs"},
    "ms": {"ms"},
    "s": {"s"},
}


def _measurements(value: object) -> list[float | int]:
    values = value if isinstance(value, list) else [value]
    if values and all(
        type(item) is int or (type(item) is float and isfinite(item)) for item in values
    ):
        return values
    return []


def _observed_effect(record: dict, claim: dict) -> str | None:
    if record.get("correctness_result") == "failed":
        return "unsupported"
    direction = claim.get("direction")
    if direction == "not_applicable":
        return "compatible"
    if not (record["warm"] is True and record["first3"] is True):
        return None
    if direction not in {"lower_is_better", "higher_is_better"}:
        return None
    metric = claim["metric"]
    known_units = _TIME_UNITS.get(metric.rsplit("_", 1)[-1])
    if known_units and record["measurement_unit"] not in known_units:
        return None

    base_map = record.get("baseline_metrics") or {}
    cand_map = record.get("candidate_metrics") or {}
    baseline = _measurements(base_map.get(metric))
    candidate = _measurements(cand_map.get(metric))
    if baseline and len(baseline) == len(candidate):
        # Raw repetitions must separate in the same direction. A verified aggregate
        # can carry one summary value per arm for a complete experiment.
        lower = max(candidate) < min(baseline)
        higher = min(candidate) > max(baseline)
        if not (lower or higher):
            return None
        improved = lower if direction == "lower_is_better" else higher
        return "improvement" if improved else "regression"

    # Support paired per-case metrics (e.g. case_a_warm / case_b_first3) when all
    # shared cases move consistently in the same direction.
    shared_keys = [k for k in base_map if k in cand_map]
    if not shared_keys:
        return None
    pair_dirs: set[bool] = set()
    for key in shared_keys:
        b_vals = _measurements(base_map.get(key))
        c_vals = _measurements(cand_map.get(key))
        if not b_vals or len(b_vals) != len(c_vals):
            return None
        if max(c_vals) < min(b_vals):
            pair_dirs.add(True)
        elif min(c_vals) > max(b_vals):
            pair_dirs.add(False)
        else:
            return None
    if len(pair_dirs) != 1:
        return None
    lower = pair_dirs.pop()
    improved = lower if direction == "lower_is_better" else not lower
    return "improvement" if improved else "regression"


def _observed_scope(record: dict, fields: set[str]) -> dict:
    return {field: record[field] for field in fields if record.get(field) is not None}


def _observation(record: dict, claim: dict, scope: dict) -> Observation | None:
    if (
        record.get("source_type") != "direct_measurement"
        or record.get("verification_status") != "verified"
    ):
        return None
    if not all(
        isinstance(record.get(field), str) and record[field]
        for field in _EXPERIMENT_STRINGS
    ):
        return None
    if not all(
        isinstance(record.get(field), str)
        and fullmatch(r"[0-9a-fA-F]{64}", record[field])
        for field in _DIGESTS
    ):
        return None
    if record.get("opp_path_verified") is not True or record.get(
        "correctness_result"
    ) not in {"passed", "failed"}:
        return None
    repetitions = record.get("repetition_count")
    if type(repetitions) is not int or repetitions < 3:
        return None
    if any(
        record.get(field) is None
        for field in ("build_flags", "warm", "first3", "shape")
    ):
        return None
    if any(
        not isinstance(record.get(field), dict)
        for field in ("baseline_metrics", "candidate_metrics")
    ):
        return None
    fields = scope_fields(scope)
    if not _ENVIRONMENT <= fields or not covers_scope(
        _observed_scope(record, fields), scope
    ):
        return None
    effect = _observed_effect(record, claim)
    if effect is None:
        return None
    try:
        profile = dumps(
            {field: record.get(field) for field in _FINGERPRINT_FIELDS},
            sort_keys=True,
            allow_nan=False,
        )
    except (ValueError, TypeError):
        return None
    return Observation(
        str(record["id"]),
        record["artifact_sha256"].lower(),
        sha256(profile.encode()).hexdigest(),
        record["problem_id"],
        effect,
    )


def _independent(observations: list[Observation]) -> list[Observation]:
    """Group records linked by any experiment fingerprint or artifact digest."""
    by_identity = defaultdict(list)
    for index, observation in enumerate(observations):
        for identity in observation.identities:
            by_identity[identity].append(index)
    seen, distinct = set(), []
    for index, observation in enumerate(observations):
        if index in seen:
            continue
        distinct.append(observation)
        pending = [index]
        while pending:
            member = pending.pop()
            seen.add(member)
            for identity in observations[member].identities:
                pending.extend(by_identity.pop(identity, []))
    return distinct


def _payload(record: dict) -> dict:
    payload = record.get("payload")
    return payload if isinstance(payload, dict) else record


def _claim(record: dict) -> dict:
    claim = _payload(record).get("claim")
    return claim if isinstance(claim, dict) else {}


def claim_fingerprint(proposal: dict) -> str:
    """Identify the supplied claim and boundary independently of released rendering."""
    canonical = dumps(
        {"claim": _claim(proposal), "boundary": _payload(proposal).get("boundary")},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    return sha256(canonical.encode()).hexdigest()


def _protected(record: dict) -> bool:
    return any(
        str(value).lower() in _PROTECTED
        for value in (record.get("enforcement"), _payload(record).get("enforcement"))
    )


def _entry_id(record: dict) -> str:
    return str(record.get("entry_id", record.get("id", "")))


def _references(records: list[dict]) -> tuple[dict, ...]:
    return tuple(
        {"id": _entry_id(record), "revision": record["revision"]}
        for record in records
        if _entry_id(record) and record.get("revision") is not None
    )


def _verification_spec(
    scope: dict, claim: dict, reason: str, missing_fields: set[str]
) -> dict:
    return {
        "reason": reason,
        "scope": {
            **{
                field: {"unknown": True}
                for field in (missing_fields - scope_fields(scope))
            },
            **scope,
        },
        "missing_fields": sorted(missing_fields),
        "claim": {
            field: claim[field]
            for field in ("subject", "predicate", "metric", "effect")
        },
        "required_evidence": {
            "source_type": "direct_measurement",
            "repetition_count": 3,
            "comparator": "paired_baseline_and_candidate",
            "hold_constant": [
                "hardware",
                "toolchain",
                "test_case",
                "profiling_protocol",
            ],
            "vary_only": claim["subject"],
            "before_performance": ["correctness_result", "opp_path_verified"],
        },
    }


def assess(proposal: dict, evidence: list[dict], existing: list[dict]) -> Decision:
    """Assess a proposal using authorized evidence and a fixed snapshot of existing entries."""
    scope = proposal.get("scope", {})
    claim = _claim(proposal)
    scope = scope if isinstance(scope, dict) else {}
    operation = proposal.get("operation")
    base_head_seq = proposal.get("base_head_seq", proposal.get("base_release"))
    target_id = str(proposal.get("target_id", ""))
    linked_ids = {str(value) for value in (proposal.get("evidence_ids") or [])}

    def result(action: Action, reason: str, **kwargs) -> Decision:
        if action in {Action.MARK_DISPUTED, Action.REQUEST_VERIFICATION}:
            kwargs["verification_spec"] = _verification_spec(
                scope, claim, reason, kwargs.pop("missing_fields", set())
            )
        return Decision(action, (reason,), base_head_seq=base_head_seq, **kwargs)

    if _protected(proposal):
        return result(Action.PROTECTED_REVIEW, "PROTECTED_ENFORCEMENT")
    for record in existing:
        prior = _payload(record)
        prior_claim = _claim(record)
        if not _protected(record):
            continue
        if (target_id and target_id == _entry_id(record)) or (
            claim.get("subject")
            and claim["subject"] == prior_claim.get("subject")
            and scope_overlap(scope, prior.get("scope", {})) != Overlap.DISJOINT
        ):
            return result(
                Action.PROTECTED_REVIEW,
                "PROTECTED_ENTRY_MATCH",
                targets=_references([record]),
            )

    if operation not in {
        "propose_claim",
        "request_promotion",
        "revise_claim",
        "report_conflict",
    }:
        return result(Action.REJECT, "UNSUPPORTED_OPERATION")
    if not scope or not all(
        isinstance(claim.get(field), str) and claim[field]
        for field in ("subject", "predicate", "metric", "effect")
    ):
        return result(Action.REJECT, "INVALID_CLAIM")

    observations = []
    for record in evidence:
        if str(record.get("id")) in linked_ids and (
            item := _observation(record, claim, scope)
        ):
            observations.append(item)
    supported = _independent(
        [item for item in observations if item.effect == claim["effect"]]
    )
    opposing = [item for item in observations if item.effect != claim["effect"]]
    if opposing:
        return result(Action.REQUEST_VERIFICATION, "EVIDENCE_CONTRADICTS_CLAIM")
    if not supported:
        return result(Action.NEEDS_EVIDENCE, "VERIFIED_IN_SCOPE_EVIDENCE_REQUIRED")
    grade = proposal.get("requested_grade", "L1")
    if grade not in {"L1", "L2"}:
        return result(Action.NEEDS_EVIDENCE, "VERIFIABLE_GRADE_REQUIRED")
    if grade == "L2" and not any(
        first.problem_id != second.problem_id
        for first, second in combinations(supported, 2)
    ):
        return result(
            Action.NEEDS_EVIDENCE, "INDEPENDENT_CROSS_PROBLEM_REPLICATION_REQUIRED"
        )

    records = [
        record
        for record in existing
        if _claim(record).get("subject") == claim["subject"]
        and _claim(record).get("predicate") == claim["predicate"]
    ]
    matches = [
        (record, scope_overlap(scope, _payload(record).get("scope", {})))
        for record in records
    ]
    overlapping = [record for record, overlap in matches if overlap == Overlap.OVERLAP]
    unresolved = [record for record, overlap in matches if overlap == Overlap.UNKNOWN]
    verified = {
        "evidence_ids": tuple(item.evidence_id for item in supported),
        "evidence_fingerprints": tuple(
            identity for item in supported for identity in item.identities
        ),
    }

    conflicting = [
        record
        for record in overlapping
        if (prior_claim := _claim(record)).get("metric") == claim["metric"]
        and prior_claim.get("direction") == claim.get("direction")
        and prior_claim.get("effect") != claim["effect"]
    ]
    if conflicting:
        return result(
            Action.MARK_DISPUTED,
            "CONFLICTING_EFFECT",
            overlap=Overlap.OVERLAP,
            targets=_references(conflicting),
            **verified,
        )
    if unresolved:
        missing_fields = unknown_scope_fields(scope)
        for entry in unresolved:
            prior_scope = _payload(entry).get("scope", {})
            missing_fields.update(
                unknown_scope_fields(prior_scope)
                | (scope_fields(prior_scope) - scope_fields(scope))
            )
        return result(
            Action.REQUEST_VERIFICATION,
            "SCOPE_UNKNOWN",
            targets=_references(unresolved),
            missing_fields=missing_fields,
            **verified,
        )
    if operation == "report_conflict":
        return result(
            Action.REQUEST_VERIFICATION,
            "CONFLICT_REQUIRES_REVIEW",
            targets=_references(overlapping),
            **verified,
        )

    if overlapping:
        prior = _payload(overlapping[0])
        source_hash = prior.get("source_claim_hash")
        same_source = (
            source_hash == claim_fingerprint(proposal)
            if source_hash is not None
            else prior.get("claim") == claim
            and prior.get("boundary") == proposal.get("boundary")
        )
        exact_match = (
            len(overlapping) == 1
            and same_source
            and covers_scope(prior["scope"], scope)
            and covers_scope(scope, prior["scope"])
        )
        targets = _references(overlapping)
        if not exact_match:
            return result(
                Action.REQUEST_VERIFICATION,
                "OVERLAPPING_NONIDENTICAL_CLAIM",
                overlap=Overlap.OVERLAP,
                targets=targets,
                **verified,
            )
        same_entry = target_id == _entry_id(overlapping[0])
        if operation == "request_promotion" and same_entry and grade == "L2":
            if proposal.get("expected_revision") != overlapping[0].get("revision"):
                return result(
                    Action.REQUEST_VERIFICATION,
                    "STALE_TARGET_REVISION",
                    targets=targets,
                    **verified,
                )
            return result(
                Action.CREATE_REVISION,
                "VERIFIED_PROMOTION",
                overlap=Overlap.OVERLAP,
                targets=targets,
                **verified,
            )
        if operation != "propose_claim":
            return result(
                Action.REQUEST_VERIFICATION,
                "REVISION_REQUIRES_REVIEW",
                targets=targets,
                **verified,
            )
        existing_ids = {
            str(value)
            for value in (
                overlapping[0].get("evidence_ids") or prior.get("evidence_ids") or []
            )
        }
        prior_fingerprints = set(
            overlapping[0].get("evidence_fingerprints")
            or prior.get("evidence_fingerprints")
            or []
        )
        new = [
            item
            for item in supported
            if item.evidence_id not in existing_ids
            and prior_fingerprints.isdisjoint(item.identities)
        ]
        if not new:
            return result(
                Action.REJECT,
                "DUPLICATE_EXPERIMENT",
                overlap=Overlap.OVERLAP,
                targets=targets,
                **verified,
            )
        if existing_ids and not prior_fingerprints:
            return result(
                Action.REQUEST_VERIFICATION,
                "PRIOR_INDEPENDENCE_UNVERIFIED",
                targets=targets,
                **verified,
            )
        return result(
            Action.MERGE_EVIDENCE,
            "INDEPENDENT_SAME_SCOPE_EVIDENCE",
            overlap=Overlap.OVERLAP,
            targets=targets,
            evidence_ids=tuple(item.evidence_id for item in new),
            evidence_fingerprints=tuple(
                identity for item in new for identity in item.identities
            ),
        )
    if operation != "propose_claim":
        return result(Action.REQUEST_VERIFICATION, "TARGET_REQUIRES_REVIEW", **verified)
    if matches:
        return result(
            Action.SPLIT_SCOPE,
            "DISJOINT_MEASURED_SCOPE",
            overlap=Overlap.DISJOINT,
            targets=_references(records),
            **verified,
        )
    return result(Action.CREATE_ENTRY, "VERIFIED_MEASURED_EVIDENCE", **verified)
