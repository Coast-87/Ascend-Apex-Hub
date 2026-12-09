"""Import evolved Skill knowledge and operator families into an Ascend Apex Hub space."""

import json
import re
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy.orm import Session

from app.models import Space
from app.publisher.schemas import Enforcement, FamilyInput, Grade, ReleaseEntry
from app.publisher.service import (
    get_head,
    list_families,
    load_snapshot,
    publish_family,
    publish_snapshot,
)

ENTRY_HEADER_RE = re.compile(r"^### \[([A-Z0-9-]+)\]\s+(.+?)\s*\(([^)]*)\)\s*$", re.M)
PROTECTED_HW_IDS = {
    "HW-001",
    "HW-002",
    "HW-003",
    "HW-004",
    "HW-005",
    "HW-006",
    "HW-009",
}
KNOWN_PARAM_SCOPES: dict[str, dict] = {
    "HW-014": {"C": {"min": 2048, "min_inclusive": True}},
    "HW-016": {"W_out": {"max": 32, "max_inclusive": True}},
    "HW-021": {"W_out": {"max": 64, "max_inclusive": True}},
}


def deterministic_entry_id(legacy_id: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"ascend-apex:entry:{legacy_id}")


def _extract_error_code_map(index: dict) -> dict[str, list[str]]:
    mapping: dict[str, list[str]] = {}
    for code, targets in index.get("error_code_routes", {}).items():
        for target in targets:
            _, _, anchor = str(target).partition("#")
            if anchor:
                mapping.setdefault(anchor, [])
                if code not in mapping[anchor]:
                    mapping[anchor].append(code)
    return mapping


def _infer_grade(meta: str) -> Grade:
    if "L2" in meta:
        return "L2"
    if "L1" in meta:
        return "L1"
    return "UNVERIFIED"


def _infer_enforcement(category: str, legacy_id: str, meta: str) -> Enforcement:
    if category == "negative_blacklist":
        if "HARD_BAN" in meta:
            return "hard_ban"
        return "conditional_warn"
    if category == "overrides" and "L2" in meta:
        return "protected_rule"
    if legacy_id in PROTECTED_HW_IDS:
        return "protected_rule"
    if legacy_id.endswith("-NEG"):
        return "conditional_warn"
    return "advice"


def _summarize_body(body: str) -> tuple[str, str]:
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    boundary_parts = []
    stmt_parts = []
    for line in lines:
        clean = re.sub(r"^-\s*\*\*([^*]+)\*\*[：:]\s*", r"\1: ", line)
        if any(k in line for k in ("边界", "红线", "反转条件", "禁", "前提")):
            boundary_parts.append(clean)
        else:
            stmt_parts.append(clean)
    statement = " ".join(stmt_parts[:3]) if stmt_parts else " ".join(lines[:2])
    boundary = " ".join(boundary_parts[:2])
    return statement[:1200], boundary[:1000]


def parse_skill_evolved(
    skill_dir: Path,
) -> tuple[list[ReleaseEntry], list[FamilyInput]]:
    """Parse Layer 1 evolved Markdown files & family templates from an ascend-apex skill directory."""
    root = skill_dir.resolve()
    evolved = root / "knowledge-base" / "evolved"
    templates = root / "resources" / "op-kb-templates"
    index_path = evolved / "INDEX.json"
    if not index_path.is_file():
        raise ValueError(f"Missing INDEX.json under {evolved}")

    index = json.loads(index_path.read_text(encoding="utf-8"))
    error_map = _extract_error_code_map(index)

    sources: list[tuple[str, str | None, Path]] = []
    for key in ("overrides", "hardware_laws", "judge_forensics", "negative_blacklist"):
        rel = index.get("core_files", {}).get(key)
        if rel:
            sources.append((key, None, evolved / rel))
    for slug, fmeta in index.get("families", {}).items():
        sources.append((f"family:{slug}", slug, evolved / fmeta["file"]))

    entries: list[ReleaseEntry] = []
    seen_ids: set[str] = set()
    for category, family_slug, path in sources:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        matches = list(ENTRY_HEADER_RE.finditer(text))
        for idx, match in enumerate(matches):
            legacy_id = match.group(1).strip()
            if legacy_id in seen_ids:
                continue
            seen_ids.add(legacy_id)
            title = match.group(2).strip()
            meta = match.group(3).strip()
            body_start = match.end()
            body_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
            body = text[body_start:body_end].strip()

            stmt_body, boundary = _summarize_body(body)
            statement = f"{title} — {stmt_body}" if stmt_body else title
            scope: dict = {"soc": "910b", "arch": "dav_c220", "cann": "9.1.0"}
            if family_slug:
                scope["family"] = family_slug
            if legacy_id in KNOWN_PARAM_SCOPES:
                scope["params"] = KNOWN_PARAM_SCOPES[legacy_id]

            payload: dict = {
                "legacy_id": legacy_id,
                "category": category,
                "claim": {
                    "subject": legacy_id.lower(),
                    "predicate": category,
                    "statement": statement[:1500],
                },
                "scope": scope,
                "aliases": [legacy_id, title[:96]],
            }
            if boundary:
                payload["boundary"] = boundary
            if legacy_id in error_map:
                payload["error_codes"] = error_map[legacy_id]

            entries.append(
                ReleaseEntry(
                    entry_id=deterministic_entry_id(legacy_id),
                    revision=1,
                    payload=payload,
                    grade=_infer_grade(meta),
                    enforcement=_infer_enforcement(category, legacy_id, meta),
                )
            )

    families: list[FamilyInput] = []
    used_keywords: set[str] = set()
    for slug, fmeta in index.get("families", {}).items():
        tpl_path = templates / fmeta["ext_template"]
        tpl_text = (
            tpl_path.read_text(encoding="utf-8")
            if tpl_path.is_file()
            else f"# {fmeta['display_name']} ({slug})\n"
        )
        dedup_kw = []
        for kw in fmeta.get("keywords", [slug]):
            norm = kw.strip().casefold()
            if norm and norm not in used_keywords:
                used_keywords.add(norm)
                dedup_kw.append(kw.strip())
        families.append(
            FamilyInput(
                slug=slug,
                display_name=fmeta["display_name"],
                keywords=(dedup_kw or [slug])[:32],
                examples=list(fmeta.get("examples", []))[:16],
                template=tpl_text,
            )
        )
    return entries, families


def import_skill_to_space(
    session: Session,
    space_id: UUID,
    team_id: UUID,
    skill_dir: Path,
    *,
    reason: str = "Seed import from ascend-apex evolved knowledge base",
) -> dict:
    """Idempotently import all evolved entries & operator families into a Hub space."""
    space = session.get(Space, space_id)
    if space is None:
        raise ValueError("Target space was not found")

    entries, families = parse_skill_evolved(skill_dir)
    if not entries:
        raise ValueError("No Layer 1 entries found to import")

    head = get_head(session, space_id)
    imported_entries = 0
    if head.head_seq == 0:
        manifest = publish_snapshot(
            session,
            space_id,
            expected_head=0,
            entries=entries,
            policy_version=space.policy_version,
            allow_protected_seed=True,
        )
        head = get_head(session, space_id)
        imported_entries = len(entries)
    else:
        existing = {
            e.entry_id: e
            for e in load_snapshot(session, space_id, release_seq=head.head_seq)
        }
        merged = dict(existing)
        for entry in entries:
            if entry.entry_id not in merged:
                merged[entry.entry_id] = entry
                imported_entries += 1
        if imported_entries > 0:
            manifest = publish_snapshot(
                session,
                space_id,
                expected_head=head.head_seq,
                entries=list(merged.values()),
                policy_version=space.policy_version,
                allow_protected_seed=False,
            )
            head = get_head(session, space_id)
        else:
            manifest = None

    existing_families = (
        {
            f.slug
            for f in list_families(session, space_id, release_seq=head.head_seq).items
        }
        if head.head_seq > 0
        else set()
    )
    imported_families = 0
    for fam in families:
        if fam.slug in existing_families:
            continue
        manifest = publish_family(
            session,
            space_id,
            expected_head=head.head_seq,
            expected_epoch=head.invalidation_epoch,
            policy_version=space.policy_version,
            reviewer_team_id=team_id,
            reason=reason,
            family=fam,
        )
        head = get_head(session, space_id)
        imported_families += 1

    return {
        "space_id": space_id,
        "release_seq": head.head_seq,
        "imported_entries": imported_entries,
        "total_parsed_entries": len(entries),
        "imported_families": imported_families,
        "total_parsed_families": len(families),
        "manifest_hash": manifest.manifest_hash if manifest else None,
    }
