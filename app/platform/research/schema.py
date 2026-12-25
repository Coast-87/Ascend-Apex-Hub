"""Versioned wire types. A client's role is a view preference, never an ACL."""

from typing import Annotated, Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

Key = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=200, pattern=r"^[^\x00-\x1f]+$"
    ),
]
Operation = Literal[
    "score_point",
    "score_snapshot",
    "public_hidden_split",
    "group_contribution",
    "score_sensitivity",
    "compare_versions",
    "forecast",
    "calibrate",
    "backtest",
    "feedback",
    "explain_error",
]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Scope(Strict):
    platform: Key
    competition_id: Key
    problem_id: Key
    op_slug: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)
    ]


class Entry(Strict):
    id: Key
    kind: Literal[
        "question",
        "batch",
        "request",
        "evidence",
        "observation",
        "claim",
        "relation",
        "acceptance",
        "experiment",
        "decision",
        "revision",
        "rule",
        "snapshot",
        "calculation",
        "prediction",
        "feedback",
        "quarantine",
    ]
    question_id: Key | None = None
    batch_id: Key | None = None
    subject: Key | None = None
    attribute: Key | None = None
    observed_at: AwareDatetime | None = None
    available_at: AwareDatetime
    execution: Literal[
        "pending", "running", "success", "failed", "interrupted", "unknown"
    ] = "unknown"
    validity: Literal["valid", "partial", "invalid", "unknown"] = "unknown"
    verdict: Literal["confirmed", "range", "conditional", "unknown", "conflict"] = (
        "unknown"
    )
    acceptance: Literal[
        "pending", "accepted", "partial", "returned", "withdrawn", "unverifiable"
    ] = "pending"
    grade: Literal["A", "B", "C", "D", "UNKNOWN"] = "UNKNOWN"
    value_state: Literal["VALUE", "UNTESTED", "UNKNOWN", "FALSE", "NA", "CONFLICT"] = (
        "UNKNOWN"
    )
    context: dict[Key, Key] = Field(default_factory=dict)
    supports: list[Key] = Field(default_factory=list)
    refutes: list[Key] = Field(default_factory=list)
    depends_on: list[Key] = Field(default_factory=list)
    supersedes: Key | None = None
    reason: str = Field(default="", max_length=2000)
    restricted: bool = False
    operation: Operation | None = None
    inputs: dict[Key, Key] = Field(default_factory=dict)
    data: dict[str, Any] = Field(default_factory=dict)

    @property
    def parents(self):
        return set(self.supports + self.depends_on + list(self.inputs.values()))

    @property
    def links(self):
        return (
            self.parents
            | set(self.refutes)
            | ({self.supersedes} if self.supersedes else set())
        )

    @model_validator(mode="after")
    def check(self):
        if self.observed_at and self.observed_at > self.available_at:
            raise ValueError("observation after availability")
        if self.id in self.links or set(self.refutes) & self.parents:
            raise ValueError("invalid evidence relationship")
        if self.supersedes and (
            not self.reason.strip() or self.supersedes in self.parents
        ):
            raise ValueError("replacement requires a reason and independent inputs")
        if self.kind == "revision" and (
            not self.supersedes or self.data.get("action") not in ("withdraw", "review")
        ):
            raise ValueError("revision requires target and action")
        if self.kind == "claim":
            if not self.subject or not self.attribute:
                raise ValueError("atomic claim requires subject and attribute")
            if self.value_state == "VALUE" and self.data.get("value") is None:
                raise ValueError("missing claim value")
            if self.verdict in ("confirmed", "range") and (
                not self.supports
                or self.grade in ("UNKNOWN", "D")
                or self.value_state not in ("VALUE", "FALSE")
            ):
                raise ValueError("unsubstantiated assertion")
        if self.kind == "acceptance" and not self.depends_on:
            raise ValueError("missing acceptance target")
        if self.kind in ("calculation", "prediction", "feedback"):
            required = {"prediction": "forecast", "feedback": "feedback"}.get(self.kind)
            if (
                not self.operation
                or (required and self.operation != required)
                or (not required and self.operation in ("forecast", "feedback"))
            ):
                raise ValueError("operation and record type disagree")
        elif self.operation or self.inputs:
            raise ValueError("unexpected operation")
        return self


class Batch(Strict):
    scope: Scope
    entries: list[Entry] = Field(min_length=1, max_length=500)
    dry_run: bool = False
    producer: Key = "hub"
    protocol_version: Key = "1"
    skill_version: Key | None = None


class Lookup(Strict):
    scope: Scope
    view: Literal[
        "operator_overview",
        "case_profile",
        "group_profile",
        "knowledge_gaps",
        "evidence_trace",
        "experiment_history",
        "counterexamples",
        "compare_versions",
        "prediction_review",
        "handoff",
    ] = "operator_overview"
    role: Literal["probe", "optimization", "planning"] = "planning"
    level: Literal[1, 2, 3] = 1
    as_of: AwareDatetime | None = None
    recorded_before: AwareDatetime | None = None
    context: dict[Key, Key] = Field(default_factory=dict)
    question_id: Key | None = None
    subject: Key | None = None
    version_hash: Key | None = None
    entry_id: Key | None = None
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=50, ge=1, le=200)


class Handoff(Strict):
    scope: Scope
    summary: dict[str, Any]
    available_at: AwareDatetime
    tables: dict[str, list[dict[str, Any]]]
    dry_run: bool = True
