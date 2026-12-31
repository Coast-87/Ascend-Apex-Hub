import base64
from collections.abc import Sequence
from os import getenv
from pathlib import Path
from uuid import UUID, uuid5

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import AuditEvent, Evidence, Membership, Space
from app.publisher.applicability import PROTECTED_ENFORCEMENT, legacy_operators
from app.publisher.families import (
    describe_family,
    family_revisions,
    read_family_revisions,
)
from app.publisher.models import (
    FamilyRevision,
    Invalidation,
    KnowledgeRevision,
    PublicationOutbox,
    Release,
    ReleaseFamily,
    ReleaseFile,
    ReleaseHead,
    ReleaseKnowledge,
    RevisionEvidence,
)
from app.publisher.render import (
    SnapshotFile,
    canonical_json,
    content_digest,
    render_entry,
    render_family_template,
    render_index,
    render_quickref,
)
from app.publisher.schemas import (
    FAMILY_FILE_PREFIX,
    FamilyInput,
    FamilyRegistry,
    HeadStatus,
    InvalidationPage,
    ManifestEntry,
    ManifestSignature,
    ReleaseEntry,
    ReleaseManifest,
    RevisionInvalidation,
    family_keyword_key,
)

MAX_RELEASE_ENTRIES = 1000
MAX_ENTRY_BYTES = 64 * 1024
MAX_SNAPSHOT_BYTES = 64 * 1024 * 1024
MAX_FAMILIES = 64
MAX_UNSIGNED_MANIFEST_BYTES = 1024 * 1024 - 1024


class PublisherError(ApiError):
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(status_code, code, message, retryable=status_code == 503)


def _not_found(subject: str) -> PublisherError:
    return PublisherError(404, "NOT_FOUND", f"{subject} was not found")


def _entry_data(row: KnowledgeRevision) -> ReleaseEntry:
    return ReleaseEntry.model_validate(
        {
            "entry_id": row.entry_id,
            "revision": row.revision,
            "payload": row.payload,
            "grade": row.grade,
            "enforcement": row.enforcement,
            "evidence_ids": [link.evidence_id for link in row.evidence_links],
        }
    )


def _invalidated(space_id, entry_id, revision):
    return (
        select(Invalidation.epoch)
        .where(
            Invalidation.space_id == space_id,
            Invalidation.entry_id == entry_id,
            Invalidation.revision == revision,
        )
        .exists()
    )


def get_head(session: Session, space_id: UUID) -> HeadStatus:
    head = session.get(ReleaseHead, space_id, populate_existing=True)
    if head is None:
        return HeadStatus()
    return HeadStatus(
        head_seq=head.head_seq or 0, invalidation_epoch=head.invalidation_epoch
    )


def get_release(
    session: Session, space_id: UUID, release_seq: int | None = None
) -> ReleaseManifest:
    seq = get_head(session, space_id).head_seq if release_seq is None else release_seq
    release = session.get(Release, (space_id, seq))
    if release is None:
        raise _not_found("Release")
    return ReleaseManifest.model_validate(release.manifest)


def list_families(
    session: Session, space_id: UUID, *, release_seq: int
) -> FamilyRegistry:
    get_release(session, space_id, release_seq)
    rows = read_family_revisions(session, space_id, release_seq)
    return FamilyRegistry(
        release=release_seq, items=[describe_family(row) for row in rows.values()]
    )


def _release_revisions(space_id: UUID, release_seq: int):
    return (
        select(KnowledgeRevision)
        .join(
            ReleaseKnowledge,
            and_(
                ReleaseKnowledge.space_id == KnowledgeRevision.space_id,
                ReleaseKnowledge.entry_id == KnowledgeRevision.entry_id,
                ReleaseKnowledge.revision == KnowledgeRevision.revision,
            ),
        )
        .where(
            ReleaseKnowledge.space_id == space_id,
            ReleaseKnowledge.release_seq == release_seq,
        )
    )


def _active_revisions(space_id: UUID, release_seq: int):
    return _release_revisions(space_id, release_seq).where(
        ~_invalidated(
            KnowledgeRevision.space_id,
            KnowledgeRevision.entry_id,
            KnowledgeRevision.revision,
        )
    )


def load_snapshot(
    session: Session, space_id: UUID, *, release_seq: int
) -> list[ReleaseEntry]:
    """Read a release with current invalidations applied."""
    get_release(session, space_id, release_seq)
    # Fetch just the wire fields. The evidence PK starts with this revision's
    # three keys, so no ORM link objects or batches of composite INs are needed.
    revision = KnowledgeRevision
    evidence = (
        select(func.array_agg(RevisionEvidence.evidence_id))
        .where(
            RevisionEvidence.space_id == revision.space_id,
            RevisionEvidence.entry_id == revision.entry_id,
            RevisionEvidence.revision == revision.revision,
        )
        .scalar_subquery()
    )
    stmt = (
        _active_revisions(space_id, release_seq)
        .with_only_columns(
            revision.entry_id,
            revision.revision,
            revision.payload,
            revision.grade,
            revision.enforcement,
            func.coalesce(evidence, []).label("evidence_ids"),
        )
        .order_by(revision.entry_id)
    )
    return [ReleaseEntry(**row) for row in session.execute(stmt).mappings()]


def get_entry(
    session: Session, space_id: UUID, entry_id: UUID, *, release_seq: int
) -> ReleaseEntry:
    row = session.scalar(
        _active_revisions(space_id, release_seq).where(
            KnowledgeRevision.entry_id == entry_id
        )
    )
    if row is None:
        raise _not_found("Knowledge entry")
    return _entry_data(row)


def get_file(
    session: Session, space_id: UUID, *, release_seq: int, file_id: str
) -> ReleaseFile | SnapshotFile:
    if file_id.startswith(FAMILY_FILE_PREFIX):
        return _get_family_file(
            session, space_id, release_seq=release_seq, file_id=file_id
        )
    row = session.scalar(
        select(ReleaseFile).where(
            ReleaseFile.space_id == space_id,
            ReleaseFile.release_seq == release_seq,
            ReleaseFile.file_id == file_id,
            ~_invalidated(
                ReleaseFile.space_id, ReleaseFile.entry_id, ReleaseFile.revision
            ),
        )
    )
    if row is None:
        raise _not_found("Release file")
    if row.sha256 != content_digest(row.content):
        raise PublisherError(
            503, "CONTENT_UNAVAILABLE", "Release file failed integrity verification"
        )
    return row


def _get_family_file(
    session: Session, space_id: UUID, *, release_seq: int, file_id: str
) -> SnapshotFile:
    slug = file_id.removeprefix(FAMILY_FILE_PREFIX)
    row = session.scalar(
        family_revisions(space_id, release_seq).where(FamilyRevision.slug == slug)
    )
    if row is None:
        raise _not_found("Release file")
    file = render_family_template(row.slug, row.template)
    manifest = get_release(session, space_id, release_seq)
    matching_record = next(
        (record for record in manifest.files if record.id == file_id), None
    )
    if matching_record != file.manifest_record():
        raise PublisherError(
            503, "CONTENT_UNAVAILABLE", "Family template failed integrity verification"
        )
    return file


def list_invalidations(
    session: Session, space_id: UUID, *, after_epoch: int = 0, limit: int = 100
) -> InvalidationPage:
    # A cursor may only advance as far as rows returned, even if an epoch changes mid-read.
    head_epoch = get_head(session, space_id).invalidation_epoch
    rows = session.scalars(
        select(Invalidation)
        .where(
            Invalidation.space_id == space_id,
            Invalidation.epoch > after_epoch,
            Invalidation.epoch <= head_epoch,
        )
        .order_by(Invalidation.epoch)
        .limit(limit + 1)
    ).all()
    items = [RevisionInvalidation.model_validate(row) for row in rows[:limit]]
    return InvalidationPage(
        invalidation_epoch=head_epoch,
        items=items,
        next_after_epoch=items[-1].epoch if len(rows) > limit else None,
    )


def _locked_head(
    session: Session,
    space_id: UUID,
    expected_head: int,
    *,
    policy_version: int | None = None,
    expected_epoch: int | None = None,
) -> ReleaseHead:
    space = session.scalar(
        select(Space.policy_version).where(Space.id == space_id).with_for_update()
    )
    if space is None:
        raise _not_found("Space")
    if policy_version is not None and space != policy_version:
        raise PublisherError(
            409, "STALE_DECISION", "Space policy changed. Analyze the latest policy."
        )
    head = session.get(ReleaseHead, space_id, populate_existing=True)
    actual = head.head_seq if head is not None else None
    if (actual or 0) != expected_head:
        raise PublisherError(
            409, "STALE_DECISION", "Release head advanced. Analyze the latest release."
        )
    epoch = head.invalidation_epoch if head is not None else 0
    if expected_epoch is not None and epoch != expected_epoch:
        raise PublisherError(
            409, "STALE_DECISION", "Invalidations changed. Analyze the latest release."
        )
    if head is None:
        head = ReleaseHead(space_id=space_id, invalidation_epoch=0)
        session.add(head)
    return head


def next_revision(session: Session, space_id: UUID, entry_id: UUID) -> int:
    greatest = session.scalar(
        select(func.max(KnowledgeRevision.revision)).where(
            KnowledgeRevision.space_id == space_id,
            KnowledgeRevision.entry_id == entry_id,
        )
    )
    return (greatest or 0) + 1


def _entry_hash(entry: ReleaseEntry) -> str:
    try:
        body = canonical_json(entry.model_dump(mode="json"))
    except (ValueError, RecursionError) as exc:
        raise PublisherError(422, "SCHEMA_INVALID", "Entry is not valid JSON") from exc
    if len(body) > MAX_ENTRY_BYTES:
        raise PublisherError(
            422, "SCHEMA_INVALID", "Entry exceeds the publication size limit"
        )
    return content_digest(body)


def _signature(manifest_bytes: bytes) -> ManifestSignature | None:
    key_file = getenv("APEX_SNAPSHOT_SIGNING_KEY")
    if key_file is None:
        return None
    key_id = getenv("APEX_SNAPSHOT_SIGNING_KEY_ID")
    if not key_id or len(key_id) > 80:
        raise PublisherError(
            503, "SIGNING_UNAVAILABLE", "A snapshot signing key identity is required"
        )
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import load_pem_private_key

        key = load_pem_private_key(Path(key_file).read_bytes(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError("Expected an Ed25519 key")
    except (ImportError, OSError, TypeError, ValueError) as exc:
        raise PublisherError(
            503, "SIGNING_UNAVAILABLE", "Snapshot signing key is unavailable"
        ) from exc
    signature = base64.b64encode(key.sign(manifest_bytes)).decode("ascii")
    return ManifestSignature(algorithm="Ed25519", key_id=key_id, value=signature)


def _validate_revisions(
    session: Session,
    head: ReleaseHead,
    entries: dict[UUID, ReleaseEntry],
    *,
    allow_protected_seed: bool,
) -> list[ManifestEntry]:
    current_rows = session.scalars(
        _release_revisions(head.space_id, head.head_seq or 0)
    )
    current = {row.entry_id: row for row in current_rows}
    protected = {
        row.entry_id
        for row in current.values()
        if row.enforcement in PROTECTED_ENFORCEMENT
    }
    if protected - entries.keys():
        raise PublisherError(
            409, "PROTECTED_RULE", "Publication must retain protected rules"
        )

    invalidated = {
        (entry_id, revision)
        for entry_id, revision in session.execute(
            select(Invalidation.entry_id, Invalidation.revision).where(
                Invalidation.space_id == head.space_id,
                Invalidation.entry_id.in_(entries.keys()),
            )
        )
    }
    newest = {
        entry_id: revision
        for entry_id, revision in session.execute(
            select(KnowledgeRevision.entry_id, func.max(KnowledgeRevision.revision))
            .where(
                KnowledgeRevision.space_id == head.space_id,
                KnowledgeRevision.entry_id.in_(entries.keys()),
            )
            .group_by(KnowledgeRevision.entry_id)
        )
    }
    manifest_entries = []
    new_entries = []
    for entry_id, entry in entries.items():
        digest = _entry_hash(entry)
        existing = current.get(entry_id)
        unchanged = existing is not None and existing.content_hash == digest
        if (entry_id, entry.revision) in invalidated:
            raise PublisherError(
                409,
                "REVISION_INVALIDATED",
                "An invalidated revision cannot be published",
            )
        if not unchanged:
            if entry_id in protected or (
                entry.enforcement in PROTECTED_ENFORCEMENT
                and not (allow_protected_seed and head.head_seq is None)
            ):
                raise PublisherError(
                    409, "PROTECTED_RULE", "Protected rules require maintainer review"
                )
            if entry.revision != newest.get(entry_id, 0) + 1:
                raise PublisherError(
                    409, "STALE_REVISION", "Entry revision must advance its history"
                )
            session.add(
                KnowledgeRevision(
                    space_id=head.space_id,
                    entry_id=entry_id,
                    revision=entry.revision,
                    payload=entry.payload,
                    grade=entry.grade,
                    enforcement=entry.enforcement,
                    content_hash=digest,
                )
            )
            new_entries.append(entry)
        manifest_entries.append(
            ManifestEntry(
                entry_id=entry_id, revision=entry.revision, content_hash=digest
            )
        )
    session.flush()
    _link_evidence(session, head.space_id, new_entries)
    return manifest_entries


def _link_evidence(
    session: Session, space_id: UUID, entries: list[ReleaseEntry]
) -> None:
    requested_ids = {value for entry in entries for value in entry.evidence_ids}
    if not requested_ids:
        return
    team_ids = {
        evidence_id: team_id
        for evidence_id, team_id in session.execute(
            select(Evidence.id, Evidence.team_id).where(
                Evidence.space_id == space_id, Evidence.id.in_(requested_ids)
            )
        )
    }
    if requested_ids - team_ids.keys():
        raise PublisherError(
            409, "EVIDENCE_REQUIRED", "Referenced evidence is unavailable in this space"
        )
    session.add_all(
        RevisionEvidence(
            space_id=space_id,
            entry_id=entry.entry_id,
            revision=entry.revision,
            evidence_id=evidence_id,
            team_id=team_ids[evidence_id],
        )
        for entry in entries
        for evidence_id in entry.evidence_ids
    )


def _write_release(
    session: Session,
    head: ReleaseHead,
    entries: dict[UUID, ReleaseEntry],
    manifest_entries: list[ManifestEntry],
    families: dict[str, FamilyRevision],
    *,
    policy_version: int,
    event_type: str,
) -> ReleaseManifest:
    if policy_version < 1:
        raise PublisherError(422, "SCHEMA_INVALID", "Policy version must be positive")
    if len(families) > MAX_FAMILIES:
        raise PublisherError(
            422, "SCHEMA_INVALID", "Release exceeds the family registry size limit"
        )
    seq = (head.head_seq or 0) + 1
    ordered_families = [families[slug] for slug in sorted(families)]
    manifest_families = [describe_family(family) for family in ordered_families]
    # The immutable registry includes prior b1/v1 evidence for historic reads
    # and rollback. Offline consumers share a single bundle across batches.
    shared = {
        key: entry for key, entry in entries.items() if not legacy_operators(entry)
    }
    offline = [record for record in manifest_entries if record.entry_id in shared]
    entry_files = [
        render_index(offline, seq, manifest_families),
        render_quickref(list(shared.values()), seq),
    ]
    entry_files.extend(render_entry(entry) for entry in shared.values())
    family_files = [
        render_family_template(row.slug, row.template) for row in ordered_families
    ]
    if (
        sum(len(file.content) for file in [*entry_files, *family_files])
        > MAX_SNAPSHOT_BYTES
    ):
        raise PublisherError(422, "SCHEMA_INVALID", "Rendered snapshot exceeds 64 MiB")
    entry_records = [file.manifest_record() for file in entry_files]
    records = [*entry_records, *(file.manifest_record() for file in family_files)]
    manifest_body = {
        "schema_version": 1,
        "renderer_version": 1,
        "offline_scope": "general",
        "space_id": str(head.space_id),
        "release_seq": seq,
        "parent_seq": head.head_seq,
        "policy_version": policy_version,
        "invalidation_epoch": head.invalidation_epoch,
        "entries": [entry.model_dump(mode="json") for entry in manifest_entries],
        "files": [file.model_dump(mode="json") for file in records],
    }
    if manifest_families:
        manifest_body["families"] = [
            family.model_dump(mode="json") for family in manifest_families
        ]
    body = canonical_json(manifest_body)
    if len(body) > MAX_UNSIGNED_MANIFEST_BYTES:
        raise PublisherError(
            422, "SCHEMA_INVALID", "Release manifest exceeds the byte limit"
        )
    manifest = ReleaseManifest.model_validate(
        {
            **manifest_body,
            "manifest_hash": content_digest(body),
            "signature": _signature(body),
        }
    )

    session.add(
        Release(
            space_id=head.space_id,
            seq=seq,
            parent_seq=head.head_seq,
            policy_version=policy_version,
            manifest=manifest.model_dump(mode="json", exclude_unset=True),
            manifest_hash=manifest.manifest_hash,
        )
    )
    session.flush()
    session.add_all(
        ReleaseKnowledge(
            space_id=head.space_id,
            release_seq=seq,
            entry_id=entry.entry_id,
            revision=entry.revision,
        )
        for entry in entries.values()
    )
    session.add_all(
        ReleaseFamily(
            space_id=head.space_id,
            release_seq=seq,
            slug=family.slug,
            revision=family.revision,
        )
        for family in ordered_families
    )
    session.flush()
    session.add_all(
        ReleaseFile(
            space_id=head.space_id,
            release_seq=seq,
            file_id=file.file_id,
            entry_id=file.entry_id,
            revision=file.revision,
            path=file.path,
            content_type=file.content_type,
            sha256=record.sha256,
            content=file.content,
        )
        for file, record in zip(entry_files, entry_records, strict=True)
    )
    session.add(
        PublicationOutbox(
            space_id=head.space_id, event_type=event_type, release_seq=seq
        )
    )
    head.head_seq = seq
    session.flush()
    return manifest


def _publish(
    session: Session,
    head: ReleaseHead,
    entries: Sequence[ReleaseEntry],
    policy_version: int,
    *,
    allow_protected_seed: bool = False,
    families: dict[str, FamilyRevision] | None = None,
) -> ReleaseManifest:
    if len(entries) > MAX_RELEASE_ENTRIES:
        raise PublisherError(
            422, "SCHEMA_INVALID", "Release exceeds the snapshot entry limit"
        )
    ordered = {
        entry.entry_id: entry
        for entry in sorted(entries, key=lambda item: item.entry_id)
    }
    if len(ordered) != len(entries):
        raise PublisherError(
            422, "SCHEMA_INVALID", "Release includes duplicate entry IDs"
        )
    manifest_entries = _validate_revisions(
        session, head, ordered, allow_protected_seed=allow_protected_seed
    )
    session.flush()
    if families is None:
        families = read_family_revisions(session, head.space_id, head.head_seq or 0)
    return _write_release(
        session,
        head,
        ordered,
        manifest_entries,
        families,
        policy_version=policy_version,
        event_type="release",
    )


def publish_snapshot(
    session: Session,
    space_id: UUID,
    *,
    expected_head: int,
    entries: Sequence[ReleaseEntry],
    policy_version: int = 1,
    allow_protected_seed: bool = False,
    expected_epoch: int | None = None,
) -> ReleaseManifest:
    """Write a validated full snapshot. The caller owns the transaction and lease fencing."""
    head = _locked_head(
        session,
        space_id,
        expected_head,
        policy_version=policy_version,
        expected_epoch=expected_epoch,
    )
    return _publish(
        session,
        head,
        entries,
        policy_version,
        allow_protected_seed=allow_protected_seed,
    )


def publish_entry(
    session: Session,
    space_id: UUID,
    *,
    expected_head: int,
    entry: ReleaseEntry,
    policy_version: int = 1,
    expected_epoch: int | None = None,
) -> ReleaseManifest:
    head = _locked_head(
        session,
        space_id,
        expected_head,
        policy_version=policy_version,
        expected_epoch=expected_epoch,
    )
    active = session.scalars(_active_revisions(space_id, head.head_seq or 0))
    entries = {row.entry_id: _entry_data(row) for row in active}
    entries[entry.entry_id] = entry
    return _publish(session, head, list(entries.values()), policy_version)


def publish_family(
    session: Session,
    space_id: UUID,
    *,
    expected_head: int,
    reviewer_team_id: UUID,
    reason: str,
    family: FamilyInput,
    policy_version: int = 1,
    expected_epoch: int | None = None,
) -> ReleaseManifest:
    """Approve a family in a trusted operator transaction and publish the complete registry."""
    reason = reason.strip()
    if not 1 <= len(reason) <= 1024 or "\x00" in reason:
        raise PublisherError(
            422,
            "SCHEMA_INVALID",
            "A family review reason of 1–1024 characters is required",
        )
    head = _locked_head(
        session,
        space_id,
        expected_head,
        policy_version=policy_version,
        expected_epoch=expected_epoch,
    )
    reviewer_role = session.scalar(
        select(Membership.role)
        .where(Membership.space_id == space_id, Membership.team_id == reviewer_team_id)
        .with_for_update(read=True)
    )
    if reviewer_role != "maintainer":
        raise PublisherError(
            403, "FORBIDDEN", "Family publication requires an authorized maintainer"
        )
    family = FamilyInput.model_validate(family.model_dump())
    families = read_family_revisions(session, space_id, expected_head)
    digest = content_digest(canonical_json(family.model_dump(mode="json")))
    current = families.get(family.slug)
    if current is not None and current.content_hash == digest:
        return get_release(session, space_id, expected_head)
    _validate_family_keywords(family, families)
    previous_revision = session.scalar(
        select(func.max(FamilyRevision.revision)).where(
            FamilyRevision.space_id == space_id, FamilyRevision.slug == family.slug
        )
    )
    row = FamilyRevision(
        space_id=space_id,
        revision=(previous_revision or 0) + 1,
        content_hash=digest,
        **family.model_dump(),
    )
    session.add(row)
    families[row.slug] = row
    active = session.scalars(_active_revisions(space_id, expected_head))
    manifest = _publish(
        session,
        head,
        [_entry_data(entry) for entry in active],
        policy_version,
        families=families,
    )
    session.add(
        AuditEvent(
            space_id=space_id,
            team_id=reviewer_team_id,
            action="family.published",
            entity_id=uuid5(space_id, f"family:{family.slug}"),
            details={
                "slug": family.slug,
                "revision": row.revision,
                "release_seq": manifest.release_seq,
                "reason": reason,
            },
        )
    )
    session.flush()
    return manifest


def _validate_family_keywords(
    family: FamilyInput, families: dict[str, FamilyRevision]
) -> None:
    new_keywords = {family_keyword_key(keyword) for keyword in family.keywords}
    for other in families.values():
        if other.slug != family.slug and new_keywords.intersection(
            map(family_keyword_key, other.keywords)
        ):
            raise PublisherError(
                409,
                "FAMILY_KEYWORD_CONFLICT",
                "Family keywords overlap another registered family",
            )


def rollback_snapshot(
    session: Session,
    space_id: UUID,
    *,
    expected_head: int,
    target_seq: int,
    policy_version: int = 1,
) -> ReleaseManifest:
    head = _locked_head(session, space_id, expected_head, policy_version=policy_version)
    get_release(session, space_id, target_seq)
    targets = session.scalars(_active_revisions(space_id, target_seq))
    rows = {row.entry_id: row for row in targets}
    current_protected = session.scalars(
        _release_revisions(space_id, head.head_seq or 0).where(
            KnowledgeRevision.enforcement.in_(PROTECTED_ENFORCEMENT)
        )
    )
    rows.update({row.entry_id: row for row in current_protected})
    ordered = {key: rows[key] for key in sorted(rows)}
    manifest_entries = [
        ManifestEntry(
            entry_id=row.entry_id, revision=row.revision, content_hash=row.content_hash
        )
        for row in ordered.values()
    ]
    families = read_family_revisions(session, space_id, target_seq)
    return _write_release(
        session,
        head,
        {key: _entry_data(row) for key, row in ordered.items()},
        manifest_entries,
        families,
        policy_version=policy_version,
        event_type="rollback",
    )


def invalidate_revision(
    session: Session,
    space_id: UUID,
    *,
    expected_head: int,
    entry_id: UUID,
    revision: int,
    reason: str,
) -> RevisionInvalidation:
    reason = reason.strip()
    if not 1 <= len(reason) <= 1024:
        raise PublisherError(
            422,
            "SCHEMA_INVALID",
            "An invalidation reason of 1–1024 characters is required",
        )
    head = _locked_head(session, space_id, expected_head)
    target = session.get(KnowledgeRevision, (space_id, entry_id, revision))
    if target is None:
        raise _not_found("Knowledge revision")
    if target.enforcement in PROTECTED_ENFORCEMENT:
        raise PublisherError(
            409, "PROTECTED_RULE", "Protected rules require maintainer review"
        )
    existing = session.scalar(
        select(Invalidation).where(
            Invalidation.space_id == space_id,
            Invalidation.entry_id == entry_id,
            Invalidation.revision == revision,
        )
    )
    if existing is not None:
        if existing.reason != reason:
            raise PublisherError(
                409,
                "REVISION_INVALIDATED",
                "Revision was invalidated with another reason",
            )
        return RevisionInvalidation.model_validate(existing)
    epoch = head.invalidation_epoch + 1
    event = Invalidation(
        space_id=space_id,
        epoch=epoch,
        entry_id=entry_id,
        revision=revision,
        reason=reason,
    )
    session.add(event)
    session.flush()
    session.add(
        PublicationOutbox(
            space_id=space_id, event_type="invalidation", invalidation_epoch=epoch
        )
    )
    head.invalidation_epoch = epoch
    session.flush()
    return RevisionInvalidation.model_validate(event)
