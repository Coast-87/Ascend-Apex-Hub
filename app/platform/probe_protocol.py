"""Versioned probe envelopes. No execution or authority follows from parsing one."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    model_validator,
)

from app.platform.research.schema import Key, Scope, Strict

Count = Annotated[StrictInt, Field(ge=0, le=1000000)]
Rev = Annotated[StrictInt, Field(ge=1)]
Refs = Annotated[list[Key], Field(max_length=64)]
RequiredRefs = Annotated[list[Key], Field(min_length=1, max_length=64)]
Mode = Literal[
    "review_only",
    "plan_only",
    "local_analysis",
    "historical_import",
    "device_measurement",
    "external_measurement",
    "implementation",
    "verification",
]
Role = Literal["analyst", "runner", "submitter", "coder", "verifier"]
ROLES = {
    "review_only": "analyst",
    "plan_only": "analyst",
    "local_analysis": "analyst",
    "historical_import": "analyst",
    "device_measurement": "runner",
    "external_measurement": "submitter",
    "implementation": "coder",
    "verification": "verifier",
}
MEASUREMENT = {"device_measurement", "external_measurement"}
LEGACY_PROBES = frozenset(
    {
        "request_probe",
        "probe",
        "shape_bisect",
        "node_noise",
        "ab_verify",
        "hidden_score",
        "cold_scalar",
        "custom",
    }
)
REVIEW = frozenset(
    {
        "review_only",
        "plan_only",
        "collect_evidence",
        "local_analysis",
        "historical_import",
        "verification",
        "verify",
    }
)


def kind(value: str) -> str:
    return value.strip().lower().replace("-", "_").replace(" ", "_")


def legacy_mode(task_kind: str) -> str:
    label = kind(task_kind)
    if label in LEGACY_PROBES:
        return "device_measurement"
    if label in REVIEW:
        return {"collect_evidence": "review_only", "verify": "verification"}.get(
            label, label
        )
    if label in {
        "run_experiment",
        "experiment",
        "candidate",
        "submit_candidate",
        "redirect",
        "implementation",
        "force_handoff",
        "ban_hypothesis",
    }:
        return "implementation"
    return "manual"


class Question(Strict):
    question_id: Key
    problem_type: Literal["P1", "P2", "P3", "P4", "P5", "P6"]
    subject: Key
    attribute: Key
    condition: Key
    decision: Key


class Plan(Strict):
    plan_id: Key
    revision: Rev
    parent_revision: Rev | None = None
    skill_version: Annotated[str, Field(pattern=r"^\d+\.\d+\.\d+$")]
    execution_mode: Mode
    hypothesis: Key
    observable: Key
    control: Key
    error_requirement: Key
    expected_cost: Count
    required_capabilities: Refs = []
    environment: Key | None = None
    window: Key | None = None
    material_ref: Key | None = None
    route_ref: Key | None = None
    authorization_ref: Key | None = None
    # Drafts and historical plans remain readable. Measurement permits require both bindings.
    account_purpose: (
        Literal[
            "probe_read_only", "probe_b_candidate", "main_diagnostic", "main_promote"
        ]
        | None
    ) = None
    overwrite_impact: (
        Literal["no_overwrite", "overwrites_latest_with_recovery", "unknown"] | None
    ) = None
    human_confirmed: StrictBool = False
    diagnostic_budget: Count = 0
    recovery_budget: Count = 0
    recovery_target_rev: Annotated[StrictInt, Field(ge=0)] | None = None
    gate_snapshot_id: UUID | None = None

    @model_validator(mode="after")
    def check_parent(self):
        if self.parent_revision != (self.revision - 1 or None):
            raise ValueError("plan requires the immediate parent")
        if self.execution_mode not in MEASUREMENT and self.expected_cost:
            raise ValueError("review cannot consume measurements")
        if len(set(self.required_capabilities)) != len(self.required_capabilities):
            raise ValueError("duplicate capability")
        return self


class Brief(Strict):
    scope: Scope
    task_kind: Annotated[str, Field(min_length=1, max_length=40)]
    probe_kind: Literal[
        "shape_bisect",
        "cold_scalar",
        "hidden_score",
        "node_noise",
        "ab_verify",
        "custom",
    ]
    target_signature: Annotated[str, Field(min_length=1, max_length=150)]
    goal: Key
    baseline: Key
    abort_rule: Key
    acceptance_rule: Key
    deadline: AwareDatetime
    questions: list[Question] = Field(min_length=1, max_length=64)
    task_limit: Count

    @model_validator(mode="after")
    def unique(self):
        if (
            len({q.question_id for q in self.questions}) != len(self.questions)
            or not self.target_signature.strip()
            or not self.task_kind.strip()
        ):
            raise ValueError("duplicate question or blank task key")
        return self


class Limits(Strict):
    space: Count
    account: Count
    operator: Count
    plan: Count
    unit: Literal["attempt"] = "attempt"


class Command(Strict):
    protocol_version: Literal["2"]
    task_id: UUID
    revision: Rev


class Save(Command):
    action: Literal["save"]
    brief: Brief
    plan: Plan


class Permit(Command):
    action: Literal["permit"]
    authorization_ref: Key
    actor_id: UUID
    role: Role
    capabilities: Refs
    account_ref: Key
    variants: RequiredRefs
    allow_soft_override: StrictBool = False
    expires_at: AwareDatetime
    limits: Limits
    purposes: list[Literal["primary", "baseline", "grey", "retry", "restore"]] = Field(
        default=["primary"], min_length=1, max_length=5
    )


class Request(Command):
    action: Literal["request"]
    request_id: Key
    question_ids: RequiredRefs
    purpose: Literal["primary", "baseline", "grey", "retry", "restore"] = "primary"
    variant: Key
    force: StrictBool = False


class Move(Command):
    action: Literal["claim", "renew", "uncertain", "consumed", "released"]
    attempt_id: UUID
    receipt: Key | None = None
    reason: Key | None = None

    @model_validator(mode="after")
    def settlement(self):
        if (self.action == "consumed") != bool(self.receipt):
            raise ValueError("only confirmed consumption requires a receipt")
        if self.action in ("released", "uncertain") and not self.reason:
            raise ValueError("explain settlement")
        return self


class Observation(Command):
    action: Literal["observation"]
    observation_id: Key
    question_ids: RequiredRefs
    request_id: Key | None = None
    attempt_id: UUID | None = None
    source: Key
    measured_at: AwareDatetime
    value: Key | StrictInt | StrictFloat | None = None
    unit: Key
    window: Key
    version: Key
    hit: Literal["yes", "no", "unknown"]
    missing_reason: Key | None = None

    @model_validator(mode="after")
    def complete(self):
        if (self.request_id is None) != (self.attempt_id is None) or (
            self.value is None
        ) != bool(self.missing_reason):
            raise ValueError(
                "provide a request/attempt pair and value or missing reason"
            )
        return self


class Claim(Command):
    action: Literal["claim_record"]
    claim_id: Key
    claim_revision: Rev
    question_id: Key
    observation_ids: Refs
    dependencies: Refs = []
    counterevidence: Refs = []
    conditions: Key
    value: Key | None = None
    unknown: Key | None = None
    acceptance: Literal["pending"] = "pending"

    @model_validator(mode="after")
    def one(self):
        refs = self.observation_ids + self.counterevidence
        if len(set(refs)) != len(refs) or len(set(self.dependencies)) != len(
            self.dependencies
        ):
            raise ValueError("duplicate or contradictory evidence")
        if bool(self.value) == bool(self.unknown) or (
            self.value and not self.observation_ids
        ):
            raise ValueError("one supported value or an explicit unknown required")
        return self


class Reuse(Command):
    action: Literal["allow_reuse", "withdraw_reuse"]
    claim_id: Key
    claim_revision: Rev
    reason: Key
    valid_until: AwareDatetime | None = None


class Stop(Command):
    action: Literal["stop"]
    reason: Literal["revoked", "achieved", "indistinguishable", "cancelled"]


class Preview(Command):
    action: Literal["preview"]
    brief: Brief
    plan: Plan


class Review(Command):
    """One immutable maintenance decision per atomic claim revision."""

    action: Literal["review_claim"]
    claim_id: Key
    claim_revision: Rev
    question_id: Key
    acceptance: Literal["accepted", "partial", "returned", "unverifiable", "withdrawn"]
    verdict: Literal["confirmed", "range", "conditional", "unknown", "conflict"]
    grade: Literal["A", "B", "C", "D", "UNKNOWN"]
    value_state: Literal["VALUE", "FALSE", "UNTESTED", "UNKNOWN", "NA", "CONFLICT"]
    reason: Key
    # Typed explanations are retained alongside the deterministic checks.
    details: dict[Key, Key] = Field(default_factory=dict, max_length=16)
    solutions: list[dict[Key, Key]] | None = Field(default=None, max_length=128)
    relaxed_solutions: list[dict[Key, Key]] | None = Field(default=None, max_length=128)
    interval: tuple[StrictFloat, StrictFloat] | None = None
    failure_attempt: UUID | None = None
    dry_run: StrictBool = False


Envelope = Annotated[
    Save
    | Permit
    | Request
    | Move
    | Observation
    | Claim
    | Reuse
    | Stop
    | Preview
    | Review,
    Field(discriminator="action"),
]
