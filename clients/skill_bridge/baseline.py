import hashlib
import hmac
import json
import os
import posixpath
import re
import stat
from collections import Counter
from pathlib import Path
from zipfile import ZipFile, ZipInfo

BASELINE_SHA256 = "c5f3bf834ca377850cbf859bee72b9e4e6e5a864364f1260636e604f0b755fc1"
ROOT = "ascend-apex/"
EVOLVED = f"{ROOT}knowledge-base/evolved/"
TEMPLATES = f"{ROOT}resources/op-kb-templates/"
LEGACY_HEADING = re.compile(r"^### \[([A-Z0-9-]+)\]\s+(.+?)\s*\(([^)]*)\)\s*$", re.M)
ENTRY_HEADING = re.compile(r"^### \[([A-Z0-9-]+)\][ \t]+", re.M)
MAX_FILES = 5000
MAX_MEMBER_BYTES = 24 * 1024 * 1024
MAX_ARCHIVE_BYTES = 256 * 1024 * 1024


def _members(archive: ZipFile) -> dict[str, ZipInfo]:
    entries = archive.infolist()
    if (
        len(entries) > MAX_FILES
        or sum(info.file_size for info in entries) > MAX_ARCHIVE_BYTES
    ):
        raise ValueError("Archive exceeds the baseline preview limits")
    names = set()
    members = {}
    for info in entries:
        name = info.filename.rstrip("/")
        parts = name.split("/")
        kind = stat.S_IFMT(info.external_attr >> 16)
        if (
            parts[0] != ROOT.rstrip("/")
            or any(part in {"", ".", ".."} for part in parts)
            or "\\" in name
            or name in names
            or kind not in {0, stat.S_IFREG, stat.S_IFDIR}
            or info.file_size > MAX_MEMBER_BYTES
        ):
            raise ValueError("Archive contains an unsupported member")
        names.add(name)
        if not info.is_dir():
            members[name] = info
    return members


def _references(index: dict):
    for target in index["core_files"].values():
        yield EVOLVED, target
    for target in index["cases"]:
        yield EVOLVED, target
    for routes in index["error_code_routes"].values():
        for target in routes:
            yield EVOLVED, target
    for family in index["families"].values():
        yield EVOLVED, family["file"]
        yield TEMPLATES, family["ext_template"]


def _broken_references(
    archive: ZipFile, members: dict[str, ZipInfo], index: dict
) -> list[str]:
    broken = set()
    for base, target in _references(index):
        name, _, anchor = target.partition("#")
        resolved = posixpath.normpath(posixpath.join(base, name))
        if resolved not in members:
            broken.add(target)
            continue
        if anchor and anchor not in ENTRY_HEADING.findall(
            archive.read(members[resolved]).decode()
        ):
            broken.add(target)
    return sorted(broken)


def _trusted_digests(expected_sha256: str) -> set[str]:
    digests = {
        part.strip().lower() for part in expected_sha256.split(",") if part.strip()
    }
    extra = os.getenv("APEX_EXTRA_BASELINE_SHA256", "")
    for part in extra.split(","):
        if part.strip():
            digests.add(part.strip().lower())
    return digests


def inspect_baseline(
    path: Path,
    *,
    expected_sha256: str = BASELINE_SHA256,
    include_file_hashes: bool = False,
) -> dict:
    trusted = _trusted_digests(expected_sha256)
    with path.open("rb") as source:
        source_sha256 = hashlib.file_digest(source, "sha256").hexdigest()
        if not any(hmac.compare_digest(source_sha256, item) for item in trusted):
            raise ValueError(
                "Archive SHA-256 does not match the expected Skill baseline"
            )
        source.seek(0)
        with ZipFile(source) as archive:
            return _inspect_archive(archive, source_sha256, include_file_hashes)


def _inspect_archive(
    archive: ZipFile, source_sha256: str, include_file_hashes: bool
) -> dict:
    members = _members(archive)
    index = json.loads(archive.read(members[f"{EVOLVED}INDEX.json"]))
    ids = Counter()
    levels = Counter()
    unclassified = set()
    sources = [
        *index["core_files"].values(),
        *(family["file"] for family in index["families"].values()),
    ]
    for name in dict.fromkeys(sources):
        member = members.get(f"{EVOLVED}{name}")
        if member is None:
            continue
        text = archive.read(member).decode("utf-8")
        entries = LEGACY_HEADING.findall(text)
        ids.update(entry_id for entry_id, _, _ in entries)
        levels.update(
            "L2" if "L2" in meta else "L1" if "L1" in meta else "unknown"
            for _, _, meta in entries
        )
        unclassified.update(
            set(ENTRY_HEADING.findall(text)) - {item[0] for item in entries}
        )
    layer0 = [
        name for name in members if name.startswith(f"{ROOT}knowledge-base/base/")
    ]
    report = {
        "archive_sha256": source_sha256,
        "kb_version": index["kb_version"],
        "files": len(members),
        "layer0_files": len(layer0),
        "layer0_markdown": sum(name.endswith(".md") for name in layer0),
        "legacy_entry_count": ids.total(),
        "declared_levels": dict(sorted(levels.items())),
        "research_headings": sorted(unclassified & {"PAT-RED-003"}),
        "unclassified_headings": sorted(unclassified - {"PAT-RED-003"}),
        "duplicate_entry_ids": sorted(
            entry_id for entry_id, count in ids.items() if count > 1
        ),
        "family_count": len(index["families"]),
        "case_count": len(index["cases"]),
        "broken_index_references": _broken_references(archive, members, index),
    }
    if include_file_hashes:
        hashes = {}
        for name, member in members.items():
            with archive.open(member) as stream:
                hashes[name] = hashlib.file_digest(stream, "sha256").hexdigest()
        report["file_sha256"] = dict(sorted(hashes.items()))
    return report
