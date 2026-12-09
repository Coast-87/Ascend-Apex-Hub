from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.publisher.models import FamilyRevision, ReleaseFamily
from app.publisher.schemas import FAMILY_FILE_PREFIX, ManifestFamily


def family_revisions(space_id: UUID, release_seq: int):
    return (
        select(FamilyRevision)
        .join(
            ReleaseFamily,
            and_(
                ReleaseFamily.space_id == FamilyRevision.space_id,
                ReleaseFamily.slug == FamilyRevision.slug,
                ReleaseFamily.revision == FamilyRevision.revision,
            ),
        )
        .where(
            ReleaseFamily.space_id == space_id, ReleaseFamily.release_seq == release_seq
        )
    )


def read_family_revisions(
    session: Session, space_id: UUID, release_seq: int
) -> dict[str, FamilyRevision]:
    rows = session.scalars(
        family_revisions(space_id, release_seq).order_by(FamilyRevision.slug)
    )
    return {row.slug: row for row in rows}


def describe_family(family: FamilyRevision) -> ManifestFamily:
    return ManifestFamily(
        slug=family.slug,
        display_name=family.display_name,
        revision=family.revision,
        keywords=family.keywords,
        examples=family.examples,
        content_hash=family.content_hash,
        template_file_id=f"{FAMILY_FILE_PREFIX}{family.slug}",
    )
