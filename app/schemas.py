from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StringConstraints,
    model_validator,
)

from app.publisher.schemas import FamilyInput


def valid_text(value: str) -> str:
    if "\x00" in value:
        raise ValueError("Text cannot contain a null character")
    value.encode("utf-8")
    return value


Key = Annotated[
    str, StringConstraints(min_length=1, max_length=160, pattern=r"^[A-Za-z0-9._:/-]+$")
]
Tag = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=96),
    AfterValidator(valid_text),
]
Summary = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=4096),
    AfterValidator(valid_text),
]
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Positive = Annotated[int, Field(strict=True, gt=0, le=2**31 - 1)]
Metric = Annotated[float, Field(allow_inf_nan=False)]
Measurement = Metric | Annotated[list[Metric], Field(min_length=1, max_length=32)]


class ProtocolModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class TextScope(ProtocolModel):
    exact: Tag | None = None
    in_: Annotated[list[Tag], Field(min_length=1, max_length=32)] | None = Field(
        default=None, alias="in"
    )
    unknown: Literal[True] | None = None

    @model_validator(mode="after")
    def validate_selector(self):
        if (
            sum(value is not None for value in (self.exact, self.in_, self.unknown))
            != 1
        ):
            raise ValueError("Select exactly one of exact, in, or unknown")
        if self.in_ is not None:
            self.in_ = sorted(set(self.in_))
        return self


class ByteRange(ProtocolModel):
    min: Annotated[StrictInt, Field(ge=0, le=2**53)] | None = None
    max: Annotated[StrictInt, Field(ge=0, le=2**53)] | None = None
    min_inclusive: StrictBool = True
    max_inclusive: StrictBool = True

    @model_validator(mode="after")
    def validate_interval(self):
        if self.min is None and self.max is None:
            raise ValueError("Provide at least one bound")
        if self.min is not None and self.max is not None:
            if self.min > self.max or (
                self.min == self.max and not (self.min_inclusive and self.max_inclusive)
            ):
                raise ValueError("Provide a non-empty interval")
        return self


class Scope(ProtocolModel):
    soc: Tag | TextScope | None = None
    arch: Tag | TextScope | None = None
    cann: Tag | TextScope | None = None
    operator: Tag | TextScope | None = None
    family: Tag | TextScope | None = None
    dtype: Tag | TextScope | None = None
    layout: Tag | TextScope | None = None
    format: Tag | TextScope | None = None
    shape: (
        Annotated[list[Positive], Field(min_length=1, max_length=12)] | TextScope | None
    ) = None
    total_bytes: ByteRange | None = None
    all_of: Annotated[list["Scope"], Field(min_length=1, max_length=8)] | None = Field(
        default=None, alias="and"
    )
    any_of: Annotated[list["Scope"], Field(min_length=1, max_length=8)] | None = Field(
        default=None, alias="or"
    )

    @model_validator(mode="after")
    def bound_expression(self):
        pending = [(self, 1)]
        seen = 0
        while pending:
            branch, depth = pending.pop()
            seen += 1
            if depth > 5 or seen > 32:
                raise ValueError("The scope expression is too complex")
            pending.extend(
                (child, depth + 1)
                for child in (branch.all_of or []) + (branch.any_of or [])
            )
        return self


class Claim(ProtocolModel):
    subject: Tag
    predicate: Tag
    effect: Literal[
        "improvement", "regression", "neutral", "unsupported", "required", "compatible"
    ]
    metric: Tag
    direction: Literal["lower_is_better", "higher_is_better", "not_applicable"]
    statement: Summary


class ProposalInput(ProtocolModel):
    schema_version: Literal[2]
    idempotency_key: Key
    workspace_id: UUID
    round_id: Tag
    operation: Literal[
        "propose_claim", "revise_claim", "request_promotion", "report_conflict"
    ]
    category: Tag
    claim: Claim
    scope: Scope
    boundary: Summary
    evidence_ids: Annotated[list[UUID], Field(max_length=32)] = Field(
        default_factory=list
    )
    requested_grade: Literal["L1", "L2", "UNVERIFIED"] = "UNVERIFIED"
    visibility_request: Literal["private"] = "private"
    base_release: Positive | None = None
    target_id: UUID | None = None
    expected_revision: Positive | None = None

    @model_validator(mode="after")
    def validate_target(self):
        if self.operation != "propose_claim" and (
            self.target_id is None
            or self.expected_revision is None
            or self.base_release is None
        ):
            raise ValueError(
                "The operation requires a target, revision and base release"
            )
        self.evidence_ids = sorted(set(self.evidence_ids))
        return self


class FamilyProposalInput(ProtocolModel):
    schema_version: Literal[2]
    idempotency_key: Key
    workspace_id: UUID
    round_id: Tag
    operation: Literal["propose_family"]
    family: FamilyInput
    evidence_ids: Annotated[list[UUID], Field(max_length=32)] = Field(
        default_factory=list
    )
    base_release: Positive | None = None
    expected_revision: Positive | None = None

    @model_validator(mode="after")
    def normalize_evidence(self):
        self.evidence_ids = sorted(set(self.evidence_ids))
        return self


CandidateInput = Annotated[
    ProposalInput | FamilyProposalInput, Field(discriminator="operation")
]


class Question(ProtocolModel):
    status: Literal["found", "no_new", "not_applicable"]
    reason: Summary


class FourQuestions(ProtocolModel):
    Q1: Question
    Q2: Question
    Q3: Question
    Q4: Question


class BatchInput(ProtocolModel):
    schema_version: Literal[2]
    idempotency_key: Key
    workspace_id: UUID
    round_id: Tag
    four_questions: FourQuestions
    proposals: Annotated[list[CandidateInput], Field(max_length=25)]
    evidence_refs: Annotated[list[UUID], Field(max_length=64)] = Field(
        default_factory=list
    )

    @model_validator(mode="after")
    def validate_proposals(self):
        if len({proposal.idempotency_key for proposal in self.proposals}) != len(
            self.proposals
        ):
            raise ValueError("Proposal keys in a batch must be distinct")
        if any(
            (item.workspace_id, item.round_id) != (self.workspace_id, self.round_id)
            for item in self.proposals
        ):
            raise ValueError("Proposals must belong to the batch workspace and round")
        self.evidence_refs = sorted(set(self.evidence_refs))
        return self


class EvidenceInput(ProtocolModel):
    schema_version: Literal[2]
    idempotency_key: Key
    workspace_id: UUID
    round_id: Tag
    experiment_id: Tag
    run_id: Tag | None = None
    problem_id: Tag
    operator: Tag
    source_type: Literal[
        "direct_measurement",
        "official_reference",
        "derived",
        "inferred",
        "legacy_import",
    ]
    artifact_sha256: Digest
    soc: Tag | None = None
    arch: Tag | None = None
    cann: Tag | None = None
    device_fingerprint: Tag | None = None
    compiler: Tag | None = None
    build_flags: Annotated[list[Tag], Field(max_length=32)] = Field(
        default_factory=list
    )
    baseline_code_hash: Digest | None = None
    candidate_code_hash: Digest | None = None
    case_signature: Tag | None = None
    dataset: Tag | None = None
    seed: StrictInt | None = None
    dtype: Tag | None = None
    format: Tag | None = None
    family: Tag | None = None
    layout: Tag | None = None
    total_bytes: Annotated[StrictInt, Field(ge=0, le=2**53)] | None = None
    shape: Annotated[list[Positive], Field(max_length=12)] | None = None
    correctness_result: Literal["passed", "failed", "unknown"] = "unknown"
    build_vendor: Tag | None = None
    opp_path_verified: StrictBool = False
    profiling_protocol: Tag | None = None
    warm: StrictBool = False
    first3: StrictBool = False
    repetition_count: Positive | None = None
    measurement_unit: Tag | None = None
    baseline_metrics: Annotated[dict[Tag, Measurement], Field(max_length=32)] = Field(
        default_factory=dict
    )
    candidate_metrics: Annotated[dict[Tag, Measurement], Field(max_length=32)] = Field(
        default_factory=dict
    )
    collected_at: datetime | None = None
    evidence_visibility: Literal["private"] = "private"
    collector_version: Tag | None = None
