"""One dispatch gate for CLI and Web. The Judge session never enters Hub."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    ValidationError,
    model_validator,
)
from sqlalchemy import String, UniqueConstraint, func, select, text
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.orm import Mapped, mapped_column

from app.auth import Principal, effective_scopes, token_digest
from app.errors import ApiError
from app.models import AgentCredential, Base
from app.platform import facts, ledger, material_policy
from app.platform.ledger_models import Submission, TeamRow, Versioned, team_fk
from clients import apex_submit as local

Operator = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")]
Track = Literal["main", "probe"]
SHA = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class SubmissionReference(Versioned, TeamRow, Base):
    """Team-approved prompt-independent baseline. Never store private Judge credentials."""

    __tablename__ = "v3_submission_references"
    __table_args__ = (
        team_fk(),
        UniqueConstraint(
            "space_id", "team_id", "batch_id", "problem_version_id", "op_slug"
        ),
    )
    op_slug: Mapped[str] = mapped_column(String(80))
    profile: Mapped[dict] = mapped_column(JSONB)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    @model_validator(mode="before")
    @classmethod
    def reject_session_material(cls, data):
        local.validate_material(data)
        return data


class TemplateEntry(Strict):
    path: str
    editable: StrictBool
    content: str


class Reference(Strict):
    problem_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    template: list[TemplateEntry] = Field(min_length=1, max_length=512)
    public: dict[str, str]
    probe_shell: dict[str, str]


class Attempt(Strict):
    op_slug: Operator
    track: Track
    kind: Literal["first", "retest", "retry", "restore"]
    lock_id: UUID | None = None
    expected_parent_rev: int | None = Field(default=None, ge=0, strict=True)
    golden_sha256: SHA | None = None
    reservation_id: UUID | None = None
    shell_sha256: str | None = Field(default=None, max_length=128)
    files: dict[str, str] = Field(min_length=1, max_length=512)
    git_parent: str = Field(pattern=r"^[a-fA-F0-9]{7,64}$")
    tests: dict = Field(min_length=1)
    cookie_expires_at: AwareDatetime
    user_id_bytes: int = Field(default=24, ge=1, le=256, strict=True)
    reference_sha256: SHA | None = None
    confirm_submit: StrictBool = False
    note: str = Field(default="", max_length=500)

    def ledger_args(self):
        return dict(
            op_slug=self.op_slug,
            track=self.track,
            kind=self.kind,
            lock_id=self.lock_id,
            expected_parent_rev=self.expected_parent_rev,
            golden_sha256=self.golden_sha256,
        )


class Confirmation(Attempt):
    request_id: UUID
    account_fingerprint: str = Field(pattern=r"^[0-9a-f]{16}$")
    user_id_bytes: int = Field(ge=1, le=256, strict=True)
    reference_sha256: SHA


class Report(Strict):
    id: UUID
    submission_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,160}$")
    result: Literal[
        "PENDING", "UNSCORED", "AC", "WA", "CE", "RE", "TLE", "MLE", "FAIL", "ERROR"
    ]
    score: float | None = Field(default=None, ge=0, strict=True)
    receipt: dict = Field(min_length=1)


class NotReceived(Strict):
    note: str = Field(min_length=1, max_length=500)
    confirmed_not_received: StrictBool


class Blocked(Strict):
    op_slug: Operator
    track: Track
    code: Literal[
        "TRACK_MISMATCH",
        "SIMILARITY_BLOCKED",
        "NO_FINGERPRINTS",
        "COOKIE_EXPIRING",
        "TEMPLATE_MISMATCH",
        "READONLY_TEMPLATE_MODIFIED",
        "INVALID_SOURCE",
        "INVALID_MATERIAL",
        "DEBUG_MARKER",
        "JSON_TOO_LARGE",
        "INVALID_TEMPLATE",
        "SHELL_LINEAGE",
    ]
    cookie_expires_at: AwareDatetime


def _validate(cls, body):
    try:
        return cls.model_validate(body)
    except ValidationError:
        raise ApiError(422, "INVALID_SUBMISSION", "提测字段无效") from None


def _error(exc):
    return ApiError(409, exc.code, exc.message)


def set_reference(session, principal, op_slug, reference):
    data = reference.model_dump()
    # Editable fields in a downloaded template may contain another author's work.
    # Only the paths and permissions are authoritative for those fields.
    for item in data["template"]:
        if item["editable"]:
            item["content"] = ""
    try:
        editable = local.validate_template(data["template"])
        for target in (reference.public, reference.probe_shell):
            if set(target) != editable:
                raise ApiError(
                    422, "REFERENCE_MISMATCH", "公开参考与探针壳应覆盖全部可编辑文件"
                )
            local.fingerprints(target, editable)
    except local.Rejected as exc:
        raise _error(exc) from None
    # Keep the team lock order used by dispatch. Two slugs must never create
    # independent locks and isolated history for the same platform problem.
    facts.workspace(session, principal, lock=True)
    current = session.execute(
        select(
            SubmissionReference.op_slug,
            SubmissionReference.profile["problem_id"].astext,
            SubmissionReference.problem_version_id,
        ).filter_by(
            space_id=principal.space_id,
            team_id=principal.team_id,
            batch_id=principal.batch_id,
        )
    )
    version = principal.problem_versions.get(op_slug, 1)
    for name, pid, revision in current:
        if revision != principal.problem_versions.get(name, 1):
            continue
        if (name == op_slug) != (pid.casefold() == reference.problem_id.casefold()):
            raise ApiError(409, "PROBLEM_BINDING", "题目与平台题号需要一一对应")
    problem = dict(
        space_id=principal.space_id,
        team_id=principal.team_id,
        batch_id=principal.batch_id,
        problem_version_id=version,
        op_slug=op_slug,
    )
    previous = session.scalar(
        select(SubmissionReference.profile).filter_by(**problem).with_for_update()
    )

    # Changing the immutable bytes would make exact restoration impossible.
    def template(profile):
        return {item["path"]: item for item in profile["template"]}

    if (
        previous
        and template(previous) != template(data)
        and session.scalar(select(Submission.id).filter_by(**problem).limit(1))
    ):
        raise ApiError(
            409, "NEW_VERSION_REQUIRED", "该题已有提测记录，模板变更前请创建新版题目"
        )
    stmt = insert(SubmissionReference).values(**problem, profile=data)
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=[
                "space_id",
                "team_id",
                "batch_id",
                "problem_version_id",
                "op_slug",
            ],
            set_={"profile": stmt.excluded.profile},
        )
    )
    sha = local.digest(reference.probe_shell)
    ledger.audit(session, principal, "reference_updated", op_slug, sha)
    return {"shell_sha256": sha}


def reference_for(session, principal, op_slug, track, *, lock=False):
    """Only send normalized fingerprints to the other track, never its files."""
    stmt = select(SubmissionReference.profile).filter_by(
        space_id=principal.space_id,
        team_id=principal.team_id,
        op_slug=op_slug,
        batch_id=principal.batch_id,
        problem_version_id=principal.problem_versions.get(op_slug, 1),
    )
    profile = session.scalar(stmt.with_for_update(read=True) if lock else stmt)
    if not profile:
        raise ApiError(
            409, "NO_REFERENCE", "请先由队长登记可信模板、公开参考与独立探针壳"
        )
    opposite = "probe" if track == "main" else "main"
    refs = [profile["public"]]
    if track == "main":
        refs.append(profile["probe_shell"])
    # The isolation gate spans batches and versions. A renamed problem with
    # the same platform ID must still match the former lane's fingerprints.
    related_slugs = (
        select(SubmissionReference.op_slug)
        .filter_by(space_id=principal.space_id, team_id=principal.team_id)
        .where(
            func.lower(SubmissionReference.profile["problem_id"].astext)
            == profile["problem_id"].lower()
        )
    )
    prior = session.execute(
        select(
            Submission.tests["_approval"]["fingerprints"],
            Submission.tests["_approval"]["windows"],
        )
        .filter_by(
            space_id=principal.space_id,
            team_id=principal.team_id,
            track=opposite,
        )
        .where(
            (Submission.op_slug == op_slug) | (Submission.op_slug.in_(related_slugs))
        )
        .distinct()
    )
    try:
        editable = local.validate_template(profile["template"])
        marks = {tuple(sorted(local.fingerprints(files, editable))) for files in refs}
        opposite_marks = set()
        windows = set().union(*(local.line_windows(files, editable) for files in refs))
        for item, blocks in prior:
            if not item or blocks is None:
                raise ApiError(409, "REFERENCE_MISMATCH", "历史指纹不完整，请复核")
            opposite_marks.add(tuple(item))
            windows.update(blocks)
    except local.Rejected as exc:
        raise _error(exc) from None
    return {
        "problem_id": profile["problem_id"],
        "reference_sha256": local.digest(
            dict(
                batch=principal.batch_id,
                version=principal.problem_versions.get(op_slug, 1),
                stage=principal.evaluation_round_id,
                profile=profile,
            )
        ),
        "batch_id": principal.batch_id,
        "problem_version_id": principal.problem_versions.get(op_slug, 1),
        "evaluation_round_id": principal.evaluation_round_id,
        "revision": principal.revision,
        "template": profile["template"],
        "references": sorted(marks),
        "opposite_references": sorted(opposite_marks),
        "windows": sorted(windows),
        "shell_sha256": local.digest(profile["probe_shell"]),
        "shell_lines": local.shell_lines(profile["probe_shell"])
        if track == "probe"
        else [],
    }


def _operator(session, principal, task, token):
    """Check the additional dedicated credential without replacing the writer's RLS scope."""
    if (
        not token
        or not token.startswith("apx_")
        or not 40 <= len(token) <= 128
        or not token.isascii()
    ):
        raise ApiError(403, "NO_JUDGE_TOKEN", "需要专用提测令牌")
    original = session.scalar(text("SELECT current_setting('apex.token_hash', true)"))
    session.execute(
        text("SELECT set_config('apex.token_hash', :digest, true)"),
        {"digest": token_digest(token)},
    )
    credential = session.scalar(
        select(AgentCredential).where(
            AgentCredential.space_id == principal.space_id,
            AgentCredential.team_id == principal.team_id,
            AgentCredential.token_hash == token_digest(token),
            AgentCredential.revoked_at.is_(None),
            AgentCredential.expires_at > func.clock_timestamp(),
        )
    )
    session.execute(
        text("SELECT set_config('apex.token_hash', :digest, true)"),
        {"digest": original or ""},
    )
    scopes = effective_scopes(session, credential) if credential else frozenset()
    if (
        not credential
        or credential.id == principal.agent_id
        or "proposals:write" not in scopes
        or (task.track == "main" and "maintainer:write" not in scopes)
    ):
        raise ApiError(403, "SUBMITTER_IDENTITY_MISMATCH", "专用提测令牌无效")
    rules = material_policy.policy(principal.space_id)
    grant = material_policy.binding(
        Principal(
            credential.id,
            principal.space_id,
            principal.team_id,
            scopes,
        ),
        rules,
    )
    if not material_policy.enabled(rules, task.track):
        raise ApiError(403, "EXTERNAL_GATE_DISABLED", "该轨提测通道未开放")
    if (
        not grant
        or not grant.submitter
        or grant.submitter.kind != task.track
        or grant.submitter.account_fingerprint != task.account_fingerprint
    ):
        raise ApiError(403, "SUBMITTER_IDENTITY_MISMATCH", "提测身份与本机账号不匹配")
    return {
        "submitter": str(credential.id),
        "approval_id": str(grant.approval_id),
        "policy_revision": str(rules.revision),
        "note": task.note.strip(),
    }


def _gate(session, principal, task):
    # Lock the quota row first. A simultaneous dispatch on the other track
    # must see this reservation when it builds its reference set.
    ledger.check_submission(session, principal, **task.ledger_args())
    if task.track == "probe":
        if (
            not task.reservation_id
            or task.golden_sha256
            or task.lock_id
            or task.expected_parent_rev is not None
        ):
            raise ApiError(
                409, "TRACK_MISMATCH", "探针必须独立预约，禁止继承主线父版本"
            )
        facts.check_reservation(session, principal, task.op_slug, task.reservation_id)
        existing = session.scalar(
            select(Submission.id)
            .filter_by(**facts.probe_scope(principal, task.op_slug), track="probe")
            .where(
                Submission.tests["_reservation"].astext == str(task.reservation_id),
                (Submission.status == "pending") | (task.kind == "first"),
            )
            .limit(1)
        )
        if existing:
            raise ApiError(409, "PROBE_ALREADY_SUBMITTED", "该预约已经提测，请先核账")
    elif task.reservation_id:
        raise ApiError(409, "TRACK_MISMATCH", "主线不得走探针预约")
    if task.kind == "restore" and task.files != ledger.golden_files(
        session, principal, task.op_slug
    ):
        raise ApiError(409, "GOLDEN_CHANGED", "恢复所用文件必须与当前黄金版逐字节一致")
    profile = reference_for(session, principal, task.op_slug, task.track, lock=True)
    if task.reference_sha256 and task.reference_sha256 != profile["reference_sha256"]:
        raise ApiError(409, "REFERENCE_CHANGED", "题号或可信模板已改变，请重新预检")
    marks = {}
    try:
        local.preflight(
            files=task.files,
            profile=profile,
            track=task.track,
            shell_sha256=task.shell_sha256,
            expires=task.cookie_expires_at,
            user_id="x" * task.user_id_bytes,
            marks_out=marks,
        )
    except local.Rejected as exc:
        raise _error(exc) from None
    return marks


def blocked(session, principal, reason):
    facts.update_cookie(session, principal, reason.track, reason.cookie_expires_at)
    _audit_block(session, principal, reason.op_slug, reason.code, "cli")
    return {"blocked": True}


def _audit_block(session, principal, op, code, source):
    action = (
        "isolation_blocked"
        if code
        in {"SIMILARITY_BLOCKED", "TRACK_MISMATCH", "NO_FINGERPRINTS", "SHELL_LINEAGE"}
        else "submission_blocked"
    )
    ledger.audit(session, principal, action, op, f"{source}: {code}")


def _dispatch(session, principal, task, token=None):
    facts.update_cookie(session, principal, task.track, task.cookie_expires_at)
    try:
        with session.begin_nested():
            marks = _gate(session, principal, task)
            if not isinstance(task, Confirmation):
                return {
                    "allowed": True,
                    "dry_run": True,
                    "sha256": local.digest(task.files),
                }
            if not task.confirm_submit or not task.note.strip():
                raise ApiError(403, "APPROVAL_REQUIRED", "实提需要明确确认与说明")
            approval = _operator(session, principal, task, token)
            approval.update(marks)
            return ledger.reserve(
                session,
                principal,
                **task.ledger_args(),
                request_id=task.request_id,
                files=task.files,
                git_parent=task.git_parent,
                tests={
                    **task.tests,
                    "_approval": approval,
                    "_reservation": str(task.reservation_id)
                    if task.reservation_id
                    else None,
                },
            )
    except ApiError as exc:
        _audit_block(session, principal, task.op_slug, exc.code, "hub")
        session.commit()
        raise


def check(session, principal, body):
    return _dispatch(session, principal, _validate(Attempt, body))


def confirm(session, principal, body, token):
    return _dispatch(session, principal, _validate(Confirmation, body), token)


def report(session, principal, body):
    task = _validate(Report, body)
    if (
        task.receipt.get("submissionId") != task.submission_id
        or task.receipt.get("score") != task.score
        or isinstance(task.receipt.get("score"), bool)
        or (
            task.result == "PENDING"
            and (task.score is not None or task.receipt.get("status"))
        )
        or (
            task.result != "PENDING"
            and local.judge_result(str(task.receipt.get("status")), task.score)
            != task.result
        )
    ):
        raise ApiError(409, "RECEIPT_MISMATCH", "平台回执与提交状态不一致")
    # CLI and MCP may encode a missing score as JSON null or omit it.
    # Normalize both forms, plus integer vs float scores, for idempotent replay.
    if task.result in {"UNSCORED", "AC"}:
        task.receipt["score"] = task.score
    reserved = ledger.get_reserved(session, principal, task.id)
    if not reserved["tests"].get("_approval"):
        raise ApiError(403, "UNCONFIRMED_DISPATCH", "该笔提测未授权")
    return ledger.report(session, principal, **task.model_dump())


def request_status(session, principal, request_id):
    """Locate an interrupted confirmation even when the HTTP response was lost."""
    row = session.scalar(
        select(Submission).filter_by(
            request_id=request_id,
            batch_id=principal.batch_id,
            space_id=principal.space_id,
            team_id=principal.team_id,
            actor_id=principal.agent_id,
        )
    )
    if not row:
        raise ApiError(404, "RESERVATION_NOT_FOUND", "未查到该笔本人预扣记录")
    return {"id": str(row.id), "submission_id": row.submission_id, "status": row.status}


def not_received(session, principal, request_id, body):
    """Explicit manual reconciliation. Never release a slot once a receipt exists."""
    if not body.confirmed_not_received or not body.note.strip():
        raise ApiError(
            409, "NEED_RECONCILIATION", "请先人工核实平台未收单并填写核查记录"
        )
    row = request_status(session, principal, request_id)
    return ledger.report(
        session,
        principal,
        id=UUID(row["id"]),
        submission_id=None,
        result="SUBMIT_ERROR",
        score=None,
        receipt={"status": "SUBMIT_ERROR", "note": body.note.strip()},
    )
