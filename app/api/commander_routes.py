"""REST API routes for Server-Side Commander/Supervisor LLM Config, Templates, Directives, Dossiers, and Unified Probe Ledger."""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.maintainer import Maintainer
from app.auth import Principal, require_scope
from app.db import get_session
from app.errors import ApiError
from app.platform import (
    commander,
    probe_gate,
    probe_governance,
    probe_guidance,
    probe_migration,
    probes,
)
from app.platform.research import handoff, ledger
from app.platform.research.schema import Batch, Handoff, Lookup

router = APIRouter(prefix="/api/v1", tags=["commander"])
Database = Annotated[Session, Depends(get_session)]
Reader = Annotated[Principal, Depends(require_scope("knowledge:read"))]
Contributor = Annotated[Principal, Depends(require_scope("proposals:write"))]


def _actor_name(principal: Principal) -> str:
    return principal.display_name or principal.username or str(principal.agent_id)[:8]


def _run(session: Session, fn, *args, commit: bool = False, **kwargs):
    try:
        res = fn(*args, **kwargs)
    except ApiError:
        session.rollback()
        raise
    except IntegrityError as exc:
        session.rollback()
        raise ApiError(409, "CONFLICT", "名称或唯一标识已存在，请修改后重试") from exc
    if commit:
        try:
            session.commit()
        except IntegrityError as exc:
            session.rollback()
            raise ApiError(
                409, "CONFLICT", "名称或唯一标识已存在，请修改后重试"
            ) from exc
    return res


class ProviderUpsertBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)
    base_url: str = Field(min_length=1, max_length=300)
    api_key: str | None = Field(default=None, max_length=512)
    default_model: str = Field(default="", max_length=120)
    models_cache: list[str] | None = None
    is_active: bool = True


class FetchModelsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider_id: UUID | None = None
    base_url: str | None = Field(default=None, max_length=300)
    api_key: str | None = Field(default=None, max_length=512)


class ProfileUpsertBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)
    role_kind: str = Field(default="commander", max_length=32)
    provider_id: UUID | None = None
    model_name: str = Field(default="", max_length=120)
    system_prompt: str = Field(default="", max_length=12000)
    context_config: dict[str, Any] | None = None
    trigger_config: dict[str, Any] | None = None
    scope_type: str = Field(default="global", max_length=24)
    scope_target: str = Field(default="", max_length=80)
    auto_mode: str = Field(default="tiered_auto", max_length=24)
    daily_call_limit: int = Field(default=40, ge=1, le=500)
    is_enabled: bool = True


class TemplateUpsertBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    category: str = Field(min_length=1, max_length=24)
    template_key: str = Field(min_length=1, max_length=80)
    title: str = Field(min_length=1, max_length=140)
    description: str = Field(default="", max_length=400)
    content: dict[str, Any] = Field(default_factory=dict)


class ManualCommanderBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op_slug: str = Field(min_length=1, max_length=80)
    note: str = Field(default="", max_length=400)
    profile_id: UUID | None = None


class RunTicketBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile_id: UUID | None = None


class DirectiveCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op_slug: str = Field(min_length=1, max_length=80)
    bucket_key: str | None = Field(default=None, max_length=80)
    directive_kind: str = Field(default="REDIRECT", max_length=24)
    risk_level: str = Field(default="low", max_length=16)
    title: str = Field(min_length=1, max_length=160)
    body: str = Field(default="", max_length=3000)
    priority: int | None = Field(default=None, ge=1, le=200)
    criteria: dict[str, Any] | None = None


class DirectiveBulkActionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str = Field(default="reject", max_length=24)
    op_slug: str | None = Field(default=None, max_length=80)
    directive_ids: list[UUID] | None = Field(default=None, max_length=200)


class DossierUpdateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    archetype: str | None = Field(default=None, max_length=40)
    hard_constraints: str | None = Field(default=None, max_length=2000)
    tbe_focus: str | None = Field(default=None, max_length=1000)
    dead_ends: list[str] | None = None
    notes: str | None = Field(default=None, max_length=2000)


class ProbeReserveBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op_slug: str = Field(min_length=1, max_length=80)
    probe_kind: str = Field(default="hidden_score", max_length=32)
    target_signature: str = Field(min_length=1, max_length=160)
    hypothesis: str = Field(default="", max_length=400)
    force: bool = False
    environment: dict[str, Any] | None = None


class ProbeCompleteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    probe_id: UUID | None = None
    op_slug: str | None = Field(default=None, max_length=80)
    probe_kind: str | None = Field(default=None, max_length=32)
    target_signature: str | None = Field(default=None, max_length=160)
    hypothesis: str = Field(default="", max_length=400)
    status: str = Field(default="completed", max_length=24)
    submission_id: str | None = Field(default=None, max_length=80)
    score: float | None = None
    vis_times: list[Any] | None = None
    est_hid: float | None = None
    node_noise_tag: str | None = Field(default=None, max_length=32)
    raw_metrics: dict[str, Any] | None = None
    conclusion: str = Field(default="", max_length=600)
    facts: list[dict[str, Any]] | None = Field(default=None, max_length=20)
    environment: dict[str, Any] | None = None
    local_proxy: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    w_bi_ratio: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    bucket_key: str | None = Field(default=None, max_length=80)
    hv: float | None = Field(default=None, allow_inf_nan=False)
    vis_score: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    baseline_score: float | None = Field(default=None, allow_inf_nan=False)
    baseline_hv: float | None = Field(default=None, allow_inf_nan=False)
    node_id: str | None = Field(default=None, max_length=80)


class ProbeFactCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op_slug: str = Field(min_length=1, max_length=80)
    fact_text: str = Field(min_length=1, max_length=600)
    category: str = Field(default="general", max_length=32)
    target_signature: str = Field(default="", max_length=160)
    confidence: str = Field(default="high", max_length=16)
    status: str = Field(default="verified", max_length=24)


class ProbeFactUpdateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: str | None = Field(default=None, max_length=24)
    fact_text: str | None = Field(default=None, max_length=600)
    confidence: str | None = Field(default=None, max_length=16)


# ---------------------------------------------------------------------------
# Commander Overview, Providers, Profiles, Templates
# ---------------------------------------------------------------------------


@router.get("/commander/overview")
def commander_overview(session: Database, principal: Reader):
    seeded = commander.ensure_builtin_templates(session, principal.space_id)
    payload = {
        "providers": commander.list_providers(session, principal.space_id),
        "profiles": commander.list_profiles(
            session, principal.space_id, ensure_seeded=False
        ),
        "templates": commander.list_templates(
            session, principal.space_id, ensure_seeded=False
        ),
        "tickets": commander.list_tickets(session, principal.space_id, limit=40),
        "directives": commander.list_directives(session, principal.space_id, limit=60),
        "interactions": commander.list_interaction_events(
            session, principal.space_id, limit=60
        ),
    }
    if seeded:
        session.commit()
    return payload


@router.get("/commander/providers")
def commander_list_providers(session: Database, principal: Reader):
    return {"items": commander.list_providers(session, principal.space_id)}


@router.post("/commander/providers", status_code=201)
def commander_create_provider(
    body: ProviderUpsertBody, session: Database, principal: Maintainer
):
    return _run(
        session,
        commander.upsert_provider,
        session,
        principal.space_id,
        name=body.name,
        base_url=body.base_url,
        api_key=body.api_key,
        default_model=body.default_model,
        models_cache=body.models_cache,
        is_active=body.is_active,
        actor_name=_actor_name(principal),
        commit=True,
    )


@router.patch("/commander/providers/{provider_id}")
def commander_update_provider(
    provider_id: UUID,
    body: ProviderUpsertBody,
    session: Database,
    principal: Maintainer,
):
    return _run(
        session,
        commander.upsert_provider,
        session,
        principal.space_id,
        provider_id=provider_id,
        name=body.name,
        base_url=body.base_url,
        api_key=body.api_key,
        default_model=body.default_model,
        models_cache=body.models_cache,
        is_active=body.is_active,
        actor_name=_actor_name(principal),
        commit=True,
    )


@router.delete("/commander/providers/{provider_id}")
def commander_delete_provider(
    provider_id: UUID, session: Database, principal: Maintainer
):
    return _run(
        session,
        commander.delete_provider,
        session,
        principal.space_id,
        provider_id,
        actor_name=_actor_name(principal),
        commit=True,
    )


@router.post("/commander/providers/fetch-models")
def commander_fetch_models(
    body: FetchModelsBody, session: Database, principal: Maintainer
):
    return _run(
        session,
        commander.fetch_provider_models,
        session,
        principal.space_id,
        provider_id=body.provider_id,
        base_url=body.base_url,
        api_key=body.api_key,
        commit=True,
    )


@router.get("/commander/profiles")
def commander_list_profiles(session: Database, principal: Reader):
    items = commander.list_profiles(session, principal.space_id)
    session.commit()
    return {"items": items}


@router.post("/commander/profiles", status_code=201)
def commander_create_profile(
    body: ProfileUpsertBody, session: Database, principal: Maintainer
):
    return _run(
        session,
        commander.upsert_profile,
        session,
        principal.space_id,
        name=body.name,
        role_kind=body.role_kind,
        provider_id=body.provider_id,
        model_name=body.model_name,
        system_prompt=body.system_prompt,
        context_config=body.context_config,
        trigger_config=body.trigger_config,
        scope_type=body.scope_type,
        scope_target=body.scope_target,
        auto_mode=body.auto_mode,
        daily_call_limit=body.daily_call_limit,
        is_enabled=body.is_enabled,
        actor_name=_actor_name(principal),
        commit=True,
    )


@router.patch("/commander/profiles/{profile_id}")
def commander_update_profile(
    profile_id: UUID,
    body: ProfileUpsertBody,
    session: Database,
    principal: Maintainer,
):
    return _run(
        session,
        commander.upsert_profile,
        session,
        principal.space_id,
        profile_id=profile_id,
        name=body.name,
        role_kind=body.role_kind,
        provider_id=body.provider_id,
        model_name=body.model_name,
        system_prompt=body.system_prompt,
        context_config=body.context_config,
        trigger_config=body.trigger_config,
        scope_type=body.scope_type,
        scope_target=body.scope_target,
        auto_mode=body.auto_mode,
        daily_call_limit=body.daily_call_limit,
        is_enabled=body.is_enabled,
        actor_name=_actor_name(principal),
        commit=True,
    )


@router.delete("/commander/profiles/{profile_id}")
def commander_delete_profile(
    profile_id: UUID, session: Database, principal: Maintainer
):
    return _run(
        session,
        commander.delete_profile,
        session,
        principal.space_id,
        profile_id,
        actor_name=_actor_name(principal),
        commit=True,
    )


class ProbePromptReviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dry_run: bool = True
    expected_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


@router.post("/commander/templates/probe-review")
def commander_review_probe_prompts(
    body: ProbePromptReviewBody, session: Database, principal: Maintainer
):
    return _run(
        session,
        probe_guidance.review_defaults,
        session,
        principal.space_id,
        commander.BUILTIN_PROMPT_TEMPLATES,
        actor_name=_actor_name(principal),
        dry_run=body.dry_run,
        expected_digest=body.expected_digest,
        commit=not body.dry_run,
    )


@router.get("/commander/templates")
def commander_list_templates(
    session: Database,
    principal: Reader,
    category: str | None = Query(default=None),
):
    items = commander.list_templates(session, principal.space_id, category=category)
    session.commit()
    return {"items": items}


@router.post("/commander/templates", status_code=201)
def commander_create_template(
    body: TemplateUpsertBody, session: Database, principal: Maintainer
):
    return _run(
        session,
        commander.upsert_template,
        session,
        principal.space_id,
        category=body.category,
        template_key=body.template_key,
        title=body.title,
        description=body.description,
        content=body.content,
        actor_name=_actor_name(principal),
        commit=True,
    )


@router.patch("/commander/templates/{template_id}")
def commander_update_template(
    template_id: UUID,
    body: TemplateUpsertBody,
    session: Database,
    principal: Maintainer,
):
    return _run(
        session,
        commander.upsert_template,
        session,
        principal.space_id,
        template_id=template_id,
        category=body.category,
        template_key=body.template_key,
        title=body.title,
        description=body.description,
        content=body.content,
        actor_name=_actor_name(principal),
        commit=True,
    )


@router.delete("/commander/templates/{template_id}")
def commander_delete_template(
    template_id: UUID, session: Database, principal: Maintainer
):
    return _run(
        session,
        commander.delete_template,
        session,
        principal.space_id,
        template_id,
        commit=True,
    )


# ---------------------------------------------------------------------------
# Tickets, Directives & Op Dossier
# ---------------------------------------------------------------------------


@router.get("/commander/tickets")
def commander_list_tickets(
    session: Database,
    principal: Reader,
    status: str | None = Query(default=None),
):
    return {"items": commander.list_tickets(session, principal.space_id, status=status)}


@router.post("/commander/tickets/scan")
def commander_scan_tickets(session: Database, principal: Contributor):
    items = _run(
        session,
        commander.scan_supervisor_tickets,
        session,
        principal.space_id,
        commit=True,
    )
    return {"created": items, "count": len(items)}


@router.post("/commander/tickets/manual")
def commander_manual_call(
    body: ManualCommanderBody, session: Database, principal: Maintainer
):
    # trigger_manual_commander manages its own 3-phase short transactions
    return commander.trigger_manual_commander(
        session,
        principal.space_id,
        op_slug=body.op_slug,
        note=body.note,
        profile_id=body.profile_id,
        actor_name=_actor_name(principal),
    )


@router.post("/commander/tickets/{ticket_id}/run")
def commander_run_ticket(
    ticket_id: UUID,
    session: Database,
    principal: Maintainer,
    body: RunTicketBody | None = None,
):
    # run_commander_for_ticket manages its own 3-phase short transactions
    return commander.run_commander_for_ticket(
        session,
        principal.space_id,
        ticket_id,
        profile_id=body.profile_id if body else None,
        actor_name=_actor_name(principal),
        manage_tx=True,
    )


@router.post("/commander/tickets/{ticket_id}/dismiss")
def commander_dismiss_ticket(ticket_id: UUID, session: Database, principal: Maintainer):
    return _run(
        session,
        commander.dismiss_ticket,
        session,
        principal.space_id,
        ticket_id,
        actor_name=_actor_name(principal),
        commit=True,
    )


@router.get("/commander/directives")
def commander_list_directives(
    session: Database,
    principal: Reader,
    op_slug: str | None = Query(default=None),
    status: str | None = Query(default=None),
):
    return {
        "items": commander.list_directives(
            session, principal.space_id, op_slug=op_slug, status=status
        )
    }


@router.post("/commander/directives", status_code=201)
def commander_create_directive(
    body: DirectiveCreateBody, session: Database, principal: Maintainer
):
    return _run(
        session,
        commander.create_directive,
        session,
        principal.space_id,
        op_slug=body.op_slug,
        bucket_key=body.bucket_key,
        directive_kind=body.directive_kind,
        risk_level=body.risk_level,
        title=body.title,
        body=body.body,
        priority=body.priority,
        criteria=body.criteria,
        source="human_captain",
        status="active",
        actor_name=_actor_name(principal),
        commit=True,
    )


@router.post("/commander/directives/bulk-action")
def commander_directives_bulk_action(
    body: DirectiveBulkActionBody, session: Database, principal: Maintainer
):
    return _run(
        session,
        commander.bulk_update_directives,
        session,
        principal.space_id,
        action=body.action,
        op_slug=body.op_slug,
        directive_ids=body.directive_ids,
        actor_name=_actor_name(principal),
        commit=True,
    )


@router.post("/commander/directives/{directive_id}/{action}")
def commander_directive_action(
    directive_id: UUID, action: str, session: Database, principal: Maintainer
):
    return _run(
        session,
        commander.update_directive_status,
        session,
        principal.space_id,
        directive_id,
        action=action,
        actor_name=_actor_name(principal),
        commit=True,
    )


@router.get("/workflow/ops/{op_slug}/dossier")
def workflow_get_dossier(op_slug: str, session: Database, principal: Reader):
    res = commander.get_op_dossier(session, principal.space_id, op_slug)
    session.commit()
    return res


@router.patch("/workflow/ops/{op_slug}/dossier")
def workflow_update_dossier(
    op_slug: str,
    body: DossierUpdateBody,
    session: Database,
    principal: Maintainer,
):
    return _run(
        session,
        commander.update_op_dossier,
        session,
        principal.space_id,
        op_slug,
        archetype=body.archetype,
        hard_constraints=body.hard_constraints,
        tbe_focus=body.tbe_focus,
        dead_ends=body.dead_ends,
        notes=body.notes,
        actor_name=_actor_name(principal),
        commit=True,
    )


# ---------------------------------------------------------------------------
# Unified Probe Collaboration & Ledger
# ---------------------------------------------------------------------------


@router.get("/probes")
def probes_list(
    session: Database,
    principal: Reader,
    op_slug: str | None = Query(default=None),
    include_deprecated: bool = Query(default=False),
    review: probes.ReviewMode | None = Query(default=None),
):
    return probes.query_probes(
        session,
        principal.space_id,
        op_slug=op_slug,
        include_deprecated=include_deprecated,
        review=review,
    )


@router.post("/probes/research/query")
def research_query(body: Lookup, session: Database, principal: Reader):
    return ledger.query(session, principal.space_id, body)


@router.post("/probes/research/entries")
def research_entries(body: Batch, session: Database, principal: Contributor):
    return _run(
        session, ledger.ingest, session, principal, body, commit=not body.dry_run
    )


@router.post("/probes/research/handoff")
def research_handoff(body: Handoff, session: Database, principal: Contributor):
    try:
        batch = handoff.convert(body)
    except (TypeError, ValueError, AttributeError, KeyError) as exc:
        raise ApiError(
            422, "INVALID_HANDOFF", "Invalid decoded handoff tables"
        ) from exc
    return _run(
        session, ledger.ingest, session, principal, batch, commit=not batch.dry_run
    )


@router.post("/probes/reserve")
def probes_reserve(body: ProbeReserveBody, session: Database, principal: Contributor):
    return _run(
        session,
        probes.reserve_probe,
        session,
        principal.space_id,
        op_slug=body.op_slug,
        probe_kind=body.probe_kind,
        target_signature=body.target_signature,
        hypothesis=body.hypothesis,
        author_name=_actor_name(principal),
        agent_id=str(principal.agent_id),
        force=body.force,
        environment=body.environment,
        commit=True,
    )


@router.post("/probes/complete")
def probes_complete(body: ProbeCompleteBody, session: Database, principal: Contributor):
    return _run(
        session,
        probes.complete_probe,
        session,
        principal.space_id,
        probe_id=body.probe_id,
        op_slug=body.op_slug,
        probe_kind=body.probe_kind,
        target_signature=body.target_signature,
        hypothesis=body.hypothesis,
        status=body.status,
        submission_id=body.submission_id,
        score=body.score,
        vis_times=body.vis_times,
        est_hid=body.est_hid,
        node_noise_tag=body.node_noise_tag,
        raw_metrics=body.raw_metrics,
        conclusion=body.conclusion,
        facts=body.facts,
        actor_name=_actor_name(principal),
        reporting_agent=str(principal.agent_id),
        is_maintainer="maintainer:write" in principal.scopes,
        environment=body.environment,
        local_proxy=body.local_proxy,
        w_bi_ratio=body.w_bi_ratio,
        bucket_key=body.bucket_key,
        hv=body.hv,
        vis_score=body.vis_score,
        baseline_score=body.baseline_score,
        baseline_hv=body.baseline_hv,
        node_id=body.node_id,
        commit=True,
    )


@router.post("/probes/facts", status_code=201)
def probes_create_fact(
    body: ProbeFactCreateBody, session: Database, principal: Contributor
):
    is_maintainer = "maintainer:write" in principal.scopes
    if body.status in {"pinned", "verified"} and not is_maintainer:
        raise ApiError(403, "FORBIDDEN", "仅队长可创建已验证或置顶的探针事实")
    return _run(
        session,
        probes.create_probe_fact,
        session,
        principal.space_id,
        op_slug=body.op_slug,
        fact_text=body.fact_text,
        category=body.category,
        target_signature=body.target_signature,
        confidence=body.confidence,
        status=body.status,
        actor_name=_actor_name(principal),
        commit=True,
    )


@router.patch("/probes/facts/{fact_id}")
def probes_update_fact(
    fact_id: UUID,
    body: ProbeFactUpdateBody,
    session: Database,
    principal: Contributor,
):
    from sqlalchemy import select as sa_select

    from app.platform.models import ProbeFact

    is_maintainer = "maintainer:write" in principal.scopes
    existing = session.scalar(
        sa_select(ProbeFact).where(
            ProbeFact.space_id == principal.space_id, ProbeFact.id == fact_id
        )
    )
    if existing is None:
        raise ApiError(404, "PROBE_FACT_NOT_FOUND", "探针事实不存在")
    if not is_maintainer and (
        existing.status in {"verified", "pinned"}
        or body.status in {"verified", "pinned"}
    ):
        raise ApiError(403, "FORBIDDEN", "仅队长可置顶或修改核心置顶探针事实")
    return _run(
        session,
        probes.update_probe_fact,
        session,
        principal.space_id,
        fact_id,
        status=body.status,
        fact_text=body.fact_text,
        confidence=body.confidence,
        actor_name=_actor_name(principal),
        commit=True,
    )


# ---------------------------------------------------------------------------
# Research Scope Discovery & Probe Governance / H12 Migration
# ---------------------------------------------------------------------------


class RolloutModeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: str = Field(min_length=1, max_length=16)
    op_slug: str | None = Field(default=None, max_length=80)
    reason: str = Field(min_length=1, max_length=500)
    policy_version: str = Field(default="h12-v1", max_length=64)
    rollback_point: str | None = Field(default=None, max_length=120)


class MigrationRunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op_slug: str | None = Field(default=None, max_length=80)
    batch_size: int = Field(default=50, ge=1, le=500)
    dry_run: bool = True
    expected_digest: str | None = Field(default=None, max_length=128)
    scope_defaults: dict[str, str] | None = None
    batch_id: str | None = Field(default=None, max_length=64)


class ObserveCompareBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op_slug: str = Field(min_length=1, max_length=80)
    probe_kind: str = Field(default="hidden_score", max_length=40)
    target_signature: str = Field(min_length=1, max_length=200)
    goal: str = Field(default="", max_length=500)
    hypothesis: str = Field(default="", max_length=500)
    force: bool = False
    execution_mode: str = Field(default="review_only", max_length=40)
    record_diff: bool = True


@router.get("/probes/research/scopes")
def research_scopes(
    session: Database,
    principal: Reader,
    op_slug: str | None = Query(default=None),
):
    return probe_governance.list_research_scopes(
        session, principal.space_id, op_slug=op_slug
    )


@router.get("/probe-governance/status")
def probe_governance_status(session: Database, principal: Reader):
    return probe_governance.governance_status(session, principal)


@router.get("/probe-governance/detail")
def probe_governance_detail(session: Database, principal: Maintainer):
    return probe_governance.governance_detail(session, principal)


@router.put("/probe-governance/mode")
def probe_governance_set_mode(
    body: RolloutModeBody, session: Database, principal: Maintainer
):
    return _run(
        session,
        probe_governance.set_rollout_mode,
        session,
        principal,
        mode=body.mode,
        op_slug=body.op_slug,
        reason=body.reason,
        policy_version=body.policy_version,
        rollback_point=body.rollback_point,
        commit=True,
    )


@router.get("/probe-governance/migration/inventory")
def probe_migration_inventory(
    session: Database,
    principal: Maintainer,
    op_slug: str | None = Query(default=None),
):
    return probe_migration.inventory(session, principal, op_slug=op_slug)


@router.post("/probe-governance/migration/run")
def probe_migration_run(
    body: MigrationRunBody, session: Database, principal: Maintainer
):
    return _run(
        session,
        probe_migration.migrate_legacy,
        session,
        principal,
        op_slug=body.op_slug,
        batch_size=body.batch_size,
        dry_run=body.dry_run,
        expected_digest=body.expected_digest,
        scope_defaults=body.scope_defaults,
        batch_id=body.batch_id,
        commit=not body.dry_run,
    )


@router.get("/probe-governance/migration/verify")
def probe_migration_verify(
    session: Database,
    principal: Maintainer,
    op_slug: str | None = Query(default=None),
):
    return probe_migration.verify_migration(session, principal, op_slug=op_slug)


@router.post("/probe-governance/observe/compare")
def probe_observe_compare(
    body: ObserveCompareBody, session: Database, principal: Maintainer
):
    return _run(
        session,
        probe_migration.observe_compare,
        session,
        principal,
        op_slug=body.op_slug,
        probe_kind=body.probe_kind,
        target_signature=body.target_signature,
        goal=body.goal,
        hypothesis=body.hypothesis,
        force=body.force,
        execution_mode=body.execution_mode,
        record_diff=body.record_diff,
        commit=body.record_diff,
    )


class GateEvaluateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op_slug: str = Field(min_length=1, max_length=80)
    probe_kind: str = Field(default="shape_bisect", max_length=40)
    problem_type: str = Field(default="P1", max_length=8)
    account_purpose: str = Field(default="probe_b_candidate", max_length=40)
    snapshot_id: UUID | None = None
    parent_rev: int | None = Field(default=None, ge=0)
    diff_patch: str = Field(default="", max_length=200_000)
    file_overrides: dict[str, str] | None = None
    paired_with_main_baseline: bool = False
    overwrite_impact: str = Field(default="unknown", max_length=40)
    human_confirmed: bool = False
    diagnostic_budget: int = Field(default=0, ge=0, le=50)
    recovery_budget: int = Field(default=0, ge=0, le=50)
    recovery_target_rev: int | None = Field(default=None, ge=0)
    authorization_ref: str | None = Field(default=None, max_length=120)
    expires_at: AwareDatetime | None = None


class MainDiagnosticSubmitBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op_slug: str = Field(min_length=1, max_length=80)
    probe_kind: str = Field(default="ab_verify", max_length=40)
    problem_type: str = Field(default="P4", max_length=8)
    snapshot_id: UUID | None = None
    parent_rev: int | None = Field(default=None, ge=0)
    diff_patch: str = Field(default="", max_length=200_000)
    file_overrides: dict[str, str] | None = None
    hypothesis: str = Field(default="", max_length=500)
    overwrite_impact: str = Field(default="unknown", max_length=40)
    human_confirmed: bool = False
    diagnostic_budget: int = Field(default=0, ge=0, le=50)
    recovery_budget: int = Field(default=0, ge=0, le=50)
    recovery_target_rev: int | None = Field(default=None, ge=0)
    authorization_ref: str | None = Field(default=None, max_length=120)
    expires_at: AwareDatetime | None = None


@router.post("/probe-governance/gate/evaluate")
def probe_gate_evaluate(
    body: GateEvaluateBody, session: Database, principal: Contributor
):
    return _run(
        session,
        probe_gate.evaluate_gate,
        session,
        principal,
        op_slug=body.op_slug,
        probe_kind=body.probe_kind,
        problem_type=body.problem_type,
        account_purpose=body.account_purpose,
        snapshot_id=body.snapshot_id,
        parent_rev=body.parent_rev,
        diff_patch=body.diff_patch,
        file_overrides=body.file_overrides,
        paired_with_main_baseline=body.paired_with_main_baseline,
        overwrite_impact=body.overwrite_impact,
        human_confirmed=body.human_confirmed,
        diagnostic_budget=body.diagnostic_budget,
        recovery_budget=body.recovery_budget,
        recovery_target_rev=body.recovery_target_rev,
        authorization_ref=body.authorization_ref,
        expires_at=body.expires_at,
        record_audit=True,
        commit=True,
    )


@router.post("/probe-governance/main-diagnostic/submit")
def probe_main_diagnostic_submit(
    body: MainDiagnosticSubmitBody, session: Database, principal: Maintainer
):
    return _run(
        session,
        probe_gate.submit_main_diagnostic,
        session,
        principal,
        op_slug=body.op_slug,
        probe_kind=body.probe_kind,
        problem_type=body.problem_type,
        snapshot_id=body.snapshot_id,
        parent_rev=body.parent_rev,
        diff_patch=body.diff_patch,
        file_overrides=body.file_overrides,
        hypothesis=body.hypothesis,
        overwrite_impact=body.overwrite_impact,
        human_confirmed=body.human_confirmed,
        diagnostic_budget=body.diagnostic_budget,
        recovery_budget=body.recovery_budget,
        recovery_target_rev=body.recovery_target_rev,
        authorization_ref=body.authorization_ref,
        expires_at=body.expires_at,
        commit=True,
    )


@router.get("/probe-governance/gate/audits")
def probe_gate_audits(
    session: Database,
    principal: Maintainer,
    op_slug: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
):
    return probe_gate.list_gate_audits(session, principal, op_slug=op_slug, limit=limit)
