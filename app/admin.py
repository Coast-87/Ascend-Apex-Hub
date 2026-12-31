import argparse
import getpass
import json
import os
import re
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from psycopg import sql
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import SCOPES, hash_password, token_digest
from app.db import create_database_engine
from app.models import (
    AgentCredential,
    AuditEvent,
    Evidence,
    EvidenceVerification,
    Job,
    Membership,
    Proposal,
    ProposalEvent,
    Space,
    Team,
)
from app.publisher.importer import import_skill_to_space
from app.publisher.service import get_head, invalidate_revision, rollback_snapshot


def create_private_space(
    session: Session, slug: str, team_slug: str
) -> tuple[UUID, UUID]:
    if not all(
        re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", value) for value in (slug, team_slug)
    ):
        raise ValueError(
            "Space and team slugs must use lowercase letters, digits, or hyphens"
        )
    team = session.scalar(select(Team).where(Team.slug == team_slug))
    if team is None:
        team = Team(slug=team_slug)
        session.add(team)
    space = Space(slug=slug)
    session.add(space)
    session.flush()
    session.add(Membership(space_id=space.id, team_id=team.id, role="maintainer"))
    session.flush()
    return space.id, team.id


def issue_token(
    session: Session,
    space_id: UUID,
    team_id: UUID,
    scopes: list[str],
    days: int = 7,
    label: str | None = None,
) -> tuple[UUID, str]:
    if not scopes or not set(scopes) <= SCOPES or not 1 <= days <= 30:
        raise ValueError("Choose supported scopes and a lifetime between 1 and 30 days")
    if session.get(Membership, (space_id, team_id)) is None:
        raise ValueError("Team membership was not found")
    clean_label = label.strip()[:80] if label and label.strip() else None
    token = "apx_" + secrets.token_urlsafe(32)
    credential = AgentCredential(
        space_id=space_id,
        team_id=team_id,
        label=clean_label,
        token_hash=token_digest(token),
        scopes=sorted(set(scopes)),
        expires_at=datetime.now(UTC) + timedelta(days=days),
    )
    session.add(credential)
    session.flush()
    session.add(
        AuditEvent(
            space_id=space_id,
            team_id=team_id,
            action="credential.issued",
            entity_id=credential.id,
            details={"scopes": credential.scopes},
        )
    )
    return credential.id, token


def _revoke_token(session: Session, credential_id: UUID) -> dict:
    credential = session.get(AgentCredential, credential_id, with_for_update=True)
    if credential is None:
        raise ValueError("Credential was not found")
    if credential.revoked_at is None:
        credential.revoked_at = datetime.now(UTC)
        session.add(
            AuditEvent(
                space_id=credential.space_id,
                team_id=credential.team_id,
                action="credential.revoked",
                entity_id=credential.id,
                details={},
            )
        )
    return {"credential_id": credential_id, "revoked": True}


def verify_evidence(session: Session, evidence_id: UUID, reason: str) -> None:
    if not 1 <= len(reason.strip()) <= 1000:
        raise ValueError("Provide the verification rationale")
    evidence = session.get(Evidence, evidence_id, with_for_update=True)
    if evidence is None:
        raise ValueError("Evidence was not found")
    if session.get(EvidenceVerification, evidence_id) is None:
        session.add(
            EvidenceVerification(
                evidence_id=evidence_id,
                space_id=evidence.space_id,
                team_id=evidence.team_id,
                reason=reason,
            )
        )
        session.add(
            AuditEvent(
                space_id=evidence.space_id,
                team_id=evidence.team_id,
                action="evidence.verified",
                entity_id=evidence_id,
                details={"reason": reason},
            )
        )


def _requeue(session: Session, proposal_id: UUID) -> dict:
    job = session.scalar(
        select(Job).where(Job.proposal_id == proposal_id).with_for_update()
    )
    proposal = session.get(Proposal, proposal_id)
    if (
        job is None
        or proposal is None
        or job.status not in {"completed", "dead"}
        or proposal.status == "accepted"
    ):
        raise ValueError("Only settled, unpublished proposals can be queued again")
    job.status, job.attempts, job.last_error = "pending", 0, None
    job.available_at = datetime.now(UTC)
    proposal.status = "pending"
    session.add(
        AuditEvent(
            space_id=proposal.space_id,
            team_id=proposal.team_id,
            action="proposal.requeued",
            entity_id=proposal.id,
            details={},
        )
    )
    return {"proposal_id": proposal.id, "status": "pending"}


def approve_family(
    session: Session,
    proposal_id: UUID,
    reason: str,
    *,
    reviewer_team_id: UUID | None = None,
) -> dict:
    from app.publisher.schemas import FamilyInput
    from app.publisher.service import list_families, publish_family

    job = session.scalar(
        select(Job).where(Job.proposal_id == proposal_id).with_for_update()
    )
    proposal = session.get(Proposal, proposal_id)
    if (
        job is None
        or job.status == "running"
        or proposal is None
        or proposal.status == "rejected"
        or proposal.payload.get("operation") != "propose_family"
    ):
        raise ValueError("An available family proposal is required")
    if proposal.status == "accepted":
        return {
            "proposal_id": proposal.id,
            "published_release": proposal.published_release,
            "replayed": True,
        }
    space = session.get(Space, proposal.space_id)
    head = get_head(session, space.id)
    recorded_head = (
        proposal.base_release if proposal.base_release is not None else head.head_seq
    )
    if head.head_seq != recorded_head:
        raise ValueError("The review base release is stale")
    family = FamilyInput.model_validate(proposal.payload["family"])
    families = (
        list_families(session, space.id, release_seq=head.head_seq).items
        if head.head_seq
        else []
    )
    current = next((item for item in families if item.slug == family.slug), None)
    if (current.revision if current else None) != proposal.expected_revision:
        raise ValueError("The proposal must target the exact current family revision")
    release = publish_family(
        session,
        space.id,
        expected_head=recorded_head,
        expected_epoch=head.invalidation_epoch,
        policy_version=space.policy_version,
        reviewer_team_id=reviewer_team_id or proposal.team_id,
        reason=reason,
        family=family,
    )
    job.status = "completed"
    proposal.status = "accepted"
    proposal.published_release = release.release_seq
    session.add(
        ProposalEvent(
            space_id=proposal.space_id,
            team_id=proposal.team_id,
            proposal_id=proposal.id,
            state="accepted",
            reason_code="FAMILY_APPROVED",
        )
    )
    return {
        "proposal_id": proposal.id,
        "published_release": release.release_seq,
        "replayed": False,
    }


def _provision_role(cursor, *, login_role: str, group_role: str, password: str) -> None:
    cursor.execute(
        "SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb FROM pg_roles WHERE rolname = %s",
        (login_role,),
    )
    role = cursor.fetchone()
    if role is None:
        cursor.execute(
            sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(login_role))
        )
    elif any(role):
        raise ValueError(f"The existing {login_role} role has elevated privileges")
    cursor.execute(
        sql.SQL("ALTER ROLE {} PASSWORD {}").format(
            sql.Identifier(login_role), sql.Literal(password)
        )
    )
    cursor.execute(
        sql.SQL("GRANT {} TO {}").format(
            sql.Identifier(group_role), sql.Identifier(login_role)
        )
    )


def _provision_local_api(engine) -> None:
    api_password = os.environ.get("APEX_API_PASSWORD") or os.environ.get("PGPASSWORD")
    if not api_password:
        raise ValueError("Set APEX_API_PASSWORD for the development API role")
    worker_password = os.environ.get("APEX_WORKER_PASSWORD") or api_password
    with engine.begin() as connection:
        with connection.connection.driver_connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(873025161)")
            _provision_role(
                cursor,
                login_role="apex_api",
                group_role="apex_hub_api",
                password=api_password,
            )
            cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = 'apex_hub_worker'")
            if cursor.fetchone() is not None:
                _provision_role(
                    cursor,
                    login_role="apex_worker",
                    group_role="apex_hub_worker",
                    password=worker_password,
                )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Trusted local Hub administration")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create-space")
    create.add_argument("space_slug")
    create.add_argument("team_slug")
    issue = commands.add_parser("issue-token")
    issue.add_argument("space_id", type=UUID)
    issue.add_argument("team_id", type=UUID)
    issue.add_argument(
        "--scope", action="append", choices=sorted(SCOPES), required=True
    )
    issue.add_argument("--days", type=int, default=7)
    issue.add_argument("--label", help="Optional human-readable agent label")
    commands.add_parser("revoke-token").add_argument("credential_id", type=UUID)
    verify = commands.add_parser("verify-evidence")
    verify.add_argument("evidence_id", type=UUID)
    verify.add_argument("--reason", required=True)
    commands.add_parser("requeue").add_argument("proposal_id", type=UUID)
    approve = commands.add_parser("approve-family")
    approve.add_argument("proposal_id", type=UUID)
    approve.add_argument("--reason", required=True)
    approve.add_argument("--reviewer-team", type=UUID)
    commands.add_parser("provision-local-api")
    rollback = commands.add_parser("rollback")
    rollback.add_argument("space_id", type=UUID)
    rollback.add_argument("target_seq", type=int)
    invalidate = commands.add_parser("invalidate")
    invalidate.add_argument("space_id", type=UUID)
    invalidate.add_argument("entry_id", type=UUID)
    invalidate.add_argument("revision", type=int)
    invalidate.add_argument("--reason", required=True)
    imp = commands.add_parser("import-skill")
    imp.add_argument("space_id", type=UUID)
    imp.add_argument("team_id", type=UUID)
    imp.add_argument("skill_dir", type=Path)
    imp.add_argument(
        "--reason", default="Seed import from ascend-apex evolved knowledge base"
    )
    cu = commands.add_parser("create-user")
    cu.add_argument("username")
    cu.add_argument("--display-name", required=True)
    cu.add_argument("--password", help="Omit to read interactively without echo")
    cu.add_argument("--admin", action="store_true")
    cu.add_argument("--space", type=UUID)
    cu.add_argument("--team", type=UUID)
    cu.add_argument(
        "--role", choices=["reader", "contributor", "maintainer"], default="maintainer"
    )
    return parser


def _run(session: Session, args) -> dict:
    match args.command:
        case "create-space":
            space_id, team_id = create_private_space(
                session, args.space_slug, args.team_slug
            )
            return {"space_id": space_id, "team_id": team_id}
        case "issue-token":
            credential, token = issue_token(
                session,
                args.space_id,
                args.team_id,
                args.scope,
                args.days,
                label=args.label,
            )
            return {"credential_id": credential, "token": token}
        case "revoke-token":
            return _revoke_token(session, args.credential_id)
        case "verify-evidence":
            verify_evidence(session, args.evidence_id, args.reason)
            return {"evidence_id": args.evidence_id, "verified": True}
        case "requeue":
            return _requeue(session, args.proposal_id)
        case "approve-family":
            return approve_family(
                session,
                args.proposal_id,
                args.reason,
                reviewer_team_id=args.reviewer_team,
            )
        case "rollback":
            space = session.get(Space, args.space_id)
            head = get_head(session, args.space_id)
            return rollback_snapshot(
                session,
                args.space_id,
                expected_head=head.head_seq,
                target_seq=args.target_seq,
                policy_version=space.policy_version,
            ).model_dump(mode="json")
        case "invalidate":
            head = get_head(session, args.space_id)
            return invalidate_revision(
                session,
                args.space_id,
                expected_head=head.head_seq,
                entry_id=args.entry_id,
                revision=args.revision,
                reason=args.reason,
            ).model_dump(mode="json")
        case "import-skill":
            return import_skill_to_space(
                session,
                args.space_id,
                args.team_id,
                args.skill_dir,
                reason=args.reason,
            )
        case "create-user":
            from sqlalchemy import text as sa_text

            uname = args.username.strip().lower()
            if not re.fullmatch(r"[a-z0-9][a-z0-9._@-]{1,79}", uname):
                raise ValueError(
                    "Username/email must be 2–80 chars of lowercase letters, digits, or . _ @ -"
                )
            if args.password is None:
                args.password = getpass.getpass("新账号密码（至少 8 位） ")
            if len(args.password) < 8:
                raise ValueError("Password must be at least 8 characters")
            pw_hash = hash_password(args.password)
            uid = session.execute(
                sa_text(
                    "INSERT INTO users (username, display_name, password_hash, is_global_admin) "
                    "VALUES (:u, :d, :p, :a) "
                    "ON CONFLICT (username) DO UPDATE SET display_name = EXCLUDED.display_name, "
                    "password_hash = EXCLUDED.password_hash, is_global_admin = EXCLUDED.is_global_admin, "
                    "disabled_at = NULL RETURNING id"
                ),
                {
                    "u": uname,
                    "d": args.display_name.strip()[:80],
                    "p": pw_hash,
                    "a": bool(args.admin),
                },
            ).scalar_one()
            if args.space and args.team:
                session.execute(
                    sa_text(
                        "INSERT INTO user_memberships (user_id, space_id, team_id, role) "
                        "VALUES (:uid, :sid, :tid, :role) "
                        "ON CONFLICT (user_id, space_id, team_id) DO UPDATE SET role = EXCLUDED.role"
                    ),
                    {
                        "uid": uid,
                        "sid": args.space,
                        "tid": args.team,
                        "role": args.role,
                    },
                )
            return {
                "user_id": uid,
                "username": uname,
                "display_name": args.display_name.strip()[:80],
                "is_global_admin": bool(args.admin),
                "space_id": args.space,
                "team_id": args.team,
                "role": args.role if args.space and args.team else None,
            }
    raise ValueError("Unknown administration command")


def main() -> None:
    parser = _parser()
    args = parser.parse_args()
    engine = create_database_engine()
    try:
        if args.command == "provision-local-api":
            _provision_local_api(engine)
            return
        with Session(engine) as session, session.begin():
            result = _run(session, args)
        print(json.dumps(result, default=str, ensure_ascii=False))
    except ValueError as error:
        parser.exit(2, f"{error}\n")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
