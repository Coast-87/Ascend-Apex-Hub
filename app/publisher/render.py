import html
import json
import re
from dataclasses import dataclass
from hashlib import sha256
from typing import Any
from uuid import UUID

from app.publisher.schemas import (
    FAMILY_FILE_PREFIX,
    ManifestEntry,
    ManifestFamily,
    ManifestFile,
    ReleaseEntry,
)

BASE_PATH = "knowledge-base/evolved"
FAMILY_TEMPLATE_ROOT = "resources/op-kb-templates"
MARKDOWN_PUNCTUATION = re.compile(r"([\\`*_{}\[\]()#+.!|>~\-])")


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def content_digest(content: bytes) -> str:
    return sha256(content).hexdigest()


@dataclass(frozen=True)
class SnapshotFile:
    file_id: str
    path: str
    content_type: str
    content: bytes
    entry_id: UUID | None = None
    revision: int | None = None

    @property
    def sha256(self) -> str:
        return content_digest(self.content)

    def manifest_record(self) -> ManifestFile:
        return ManifestFile(
            id=self.file_id,
            path=self.path,
            sha256=self.sha256,
            size=len(self.content),
        )


def markdown_text(value: str) -> str:
    single_line = " ".join(value.split())
    escaped = html.escape(single_line, quote=False)
    return MARKDOWN_PUNCTUATION.sub(r"\\\1", escaped)


def render_entry(entry: ReleaseEntry) -> SnapshotFile:
    file_id = str(entry.entry_id)
    claim = entry.payload.get("claim")
    statement = claim.get("statement") if isinstance(claim, dict) else None
    boundary = entry.payload.get("boundary")
    scope = entry.payload.get("scope")
    heading = entry.payload.get("legacy_id", file_id)
    title = markdown_text(heading) if isinstance(heading, str) else file_id
    lines = [
        f"# {title}",
        "",
        f"Revision {entry.revision} · {entry.grade} · {entry.enforcement}",
    ]
    if isinstance(statement, str):
        lines.extend(["", markdown_text(statement)])
    if isinstance(scope, dict):
        lines.extend(
            [
                "",
                "## 适用条件",
                "",
                markdown_text(canonical_json(scope).decode("utf-8")),
            ]
        )
    if isinstance(boundary, str):
        lines.extend(["", "## 适用边界", "", markdown_text(boundary)])
    return SnapshotFile(
        file_id=file_id,
        path=f"{BASE_PATH}/entries/{file_id}.md",
        content_type="text/markdown",
        content=("\n".join(lines) + "\n").encode("utf-8"),
        entry_id=entry.entry_id,
        revision=entry.revision,
    )


def render_quickref(entries: list[ReleaseEntry], release_seq: int) -> SnapshotFile:
    enf_order = {"protected_rule": 0, "hard_ban": 1, "conditional_warn": 2, "advice": 3}
    grade_order = {"L2": 0, "L1": 1, "UNVERIFIED": 2}
    ordered = sorted(
        entries,
        key=lambda e: (
            enf_order.get(e.enforcement, 9),
            grade_order.get(e.grade, 9),
            str(e.payload.get("legacy_id") or e.entry_id),
        ),
    )
    lines = [
        f"# Ascend Apex Hub Quickref (Release #{release_seq})",
        "",
        "| ID | Grade | Enforcement | Rule & Scope |",
        "| --- | --- | --- | --- |",
    ]
    for entry in ordered:
        eid = str(entry.payload.get("legacy_id") or entry.entry_id)
        claim = entry.payload.get("claim")
        statement = claim.get("statement") if isinstance(claim, dict) else ""
        boundary = entry.payload.get("boundary")
        parts = [str(statement)] if statement else []
        if isinstance(boundary, str) and boundary.strip():
            parts.append(f"Boundary: {boundary}")
        summary = markdown_text(" | ".join(parts)[:240] if parts else eid)
        lines.append(
            f"| {markdown_text(eid)} | {entry.grade} | {entry.enforcement} | {summary} |"
        )
    return SnapshotFile(
        file_id="quickref",
        path=f"{BASE_PATH}/QUICKREF.md",
        content_type="text/markdown",
        content=("\n".join(lines) + "\n").encode("utf-8"),
    )


def render_family_template(slug: str, template: str) -> SnapshotFile:
    return SnapshotFile(
        file_id=f"{FAMILY_FILE_PREFIX}{slug}",
        path=f"{FAMILY_TEMPLATE_ROOT}/ext-{slug}.md",
        content_type="text/markdown",
        content=template.encode("utf-8"),
    )


def render_index(
    entries: list[ManifestEntry], release_seq: int, families: list[ManifestFamily]
) -> SnapshotFile:
    index = {
        "schema_version": 1,
        "release_seq": release_seq,
        "entries": [
            {
                **entry.model_dump(mode="json"),
                "path": f"entries/{entry.entry_id}.md",
            }
            for entry in entries
        ],
    }
    if families:
        index["families"] = {
            family.slug: {
                "display_name": family.display_name,
                "revision": family.revision,
                "keywords": family.keywords,
                "examples": family.examples,
                "ext_template": f"ext-{family.slug}.md",
            }
            for family in families
        }
    return SnapshotFile(
        file_id="index",
        path=f"{BASE_PATH}/INDEX.json",
        content_type="application/json",
        content=canonical_json(index),
    )
