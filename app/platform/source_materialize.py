"""Materialize operator source text at base_rev for static KB auditing (L3 P0-1).

Metadata lookup runs inside a short DB session; tarball unpacking, unified diff
application, and disk caching run strictly outside database locks.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import tarfile
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.platform.compute import _is_tarball_path, resolve_base_tarball_and_patches
from app.platform.models import OpSnapshot
from app.platform.snapshots import SnapshotStore

MAX_SOURCE_FILES = 600
MAX_SINGLE_FILE_BYTES = 256 * 1024
MAX_TOTAL_SOURCE_BYTES = 1024 * 1024
_SOURCE_EXTS = (
    ".h",
    ".hpp",
    ".cpp",
    ".cc",
    ".cxx",
    ".c",
    ".inl",
    ".inc",
    ".tpp",
    ".py",
)
_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9._-]+$")


@dataclass
class MaterializedSource:
    """In-memory materialized operator source snapshot."""

    materialized: bool = False
    base_rev: int = 0
    sha256: str = ""
    file_sources: dict[str, str] = field(default_factory=dict)
    source_text: str = ""
    error: str = ""


def _normalize_member_path(name: str) -> str:
    cleaned = name.replace("\\", "/").strip()
    if cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    parts = [p for p in cleaned.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return ""
    return "/".join(parts)


def _is_relevant_source(rel_path: str) -> bool:
    low = rel_path.lower()
    if any(
        skip in low
        for skip in (
            "/build/",
            "/build_out/",
            "/.git/",
            "/__pycache__/",
            "/cmakefiles/",
            "/node_modules/",
        )
    ):
        return False
    if low.endswith(_SOURCE_EXTS):
        return True
    return False


def _strip_diff_prefix(raw: str) -> str:
    path = raw.strip().split("\t", 1)[0].strip()
    if path in ("", "/dev/null"):
        return ""
    if path.startswith(("a/", "b/")):
        path = path[2:]
    return _normalize_member_path(path)


def apply_unified_diff_to_files(
    files: dict[str, str],
    patch_text: str,
    *,
    allowed_paths: set[str] | None = None,
    max_file_bytes: int = MAX_SINGLE_FILE_BYTES,
) -> dict[str, str]:
    """Apply a unified diff strictly in-memory with path-traversal protection."""
    if not patch_text or not patch_text.strip():
        return files
    updated = dict(files)
    lines = patch_text.splitlines()
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if line.startswith("--- "):
            old_path = _strip_diff_prefix(line[4:])
            i += 1
            if i >= n or not lines[i].startswith("+++ "):
                continue
            new_path = _strip_diff_prefix(lines[i][4:])
            i += 1
            target_path = new_path or old_path
            path_allowed = (
                target_path in allowed_paths
                if allowed_paths is not None
                else _is_relevant_source(target_path)
            )
            if not target_path or not path_allowed:
                while i < n and not lines[i].startswith(("--- ", "diff --git ")):
                    i += 1
                continue
            cur_content = updated.get(target_path)
            if cur_content is None and old_path and old_path in updated:
                cur_content = updated[old_path]
            orig_lines = (cur_content or "").splitlines()
            out_lines: list[str] = []
            cursor = 0
            applied_hunk = False
            while i < n and not lines[i].startswith(("--- ", "diff --git ")):
                hdr = _HUNK_HEADER_RE.match(lines[i])
                if not hdr:
                    i += 1
                    continue
                old_start = max(0, int(hdr.group(1)) - 1)
                i += 1
                hunk_old: list[str] = []
                hunk_new: list[str] = []
                while i < n and not lines[i].startswith(("@@ ", "--- ", "diff --git ")):
                    hl = lines[i]
                    if hl.startswith("\\"):
                        i += 1
                        continue
                    prefix = hl[:1]
                    body = hl[1:]
                    if prefix == " ":
                        hunk_old.append(body)
                        hunk_new.append(body)
                    elif prefix == "-":
                        hunk_old.append(body)
                    elif prefix == "+":
                        hunk_new.append(body)
                    i += 1
                # Attempt exact position first, then bounded fuzzy window search
                match_pos: int | None = None
                if (
                    old_start + len(hunk_old) <= len(orig_lines)
                    and orig_lines[old_start : old_start + len(hunk_old)] == hunk_old
                ):
                    match_pos = old_start
                elif hunk_old:
                    lo = max(cursor, old_start - 40)
                    hi = min(len(orig_lines) - len(hunk_old), old_start + 40)
                    for pos in range(lo, hi + 1):
                        if orig_lines[pos : pos + len(hunk_old)] == hunk_old:
                            match_pos = pos
                            break
                elif old_start <= len(orig_lines):
                    match_pos = old_start
                if match_pos is not None and match_pos >= cursor:
                    out_lines.extend(orig_lines[cursor:match_pos])
                    out_lines.extend(hunk_new)
                    cursor = match_pos + len(hunk_old)
                    applied_hunk = True
            if applied_hunk:
                out_lines.extend(orig_lines[cursor:])
                joined = "\n".join(out_lines)
                if len(joined.encode("utf-8", errors="ignore")) <= max_file_bytes:
                    updated[target_path] = joined
            continue
        i += 1
    return updated


def _extract_tar_sources(tar_bytes: bytes) -> dict[str, str]:
    extracted: dict[str, str] = {}
    total = 0
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:*") as tf:
        for idx, member in enumerate(tf.getmembers()):
            if (
                idx >= MAX_SOURCE_FILES * 8
                or len(extracted) >= MAX_SOURCE_FILES
                or total >= MAX_TOTAL_SOURCE_BYTES
            ):
                break
            if not member.isfile() or member.size <= 0:
                continue
            if member.size > MAX_SINGLE_FILE_BYTES:
                continue
            rel = _normalize_member_path(member.name)
            if not rel or not _is_relevant_source(rel):
                continue
            fobj = tf.extractfile(member)
            if fobj is None:
                continue
            raw = fobj.read(MAX_SINGLE_FILE_BYTES + 1)
            if len(raw) > MAX_SINGLE_FILE_BYTES or b"\x00" in raw:
                continue
            text_val = raw.decode("utf-8", errors="replace")
            if total + len(raw) > MAX_TOTAL_SOURCE_BYTES:
                break
            extracted[rel] = text_val
            total += len(raw)
    return extracted


def _compute_digest(files: dict[str, str]) -> str:
    h = hashlib.sha256()
    for path in sorted(files):
        h.update(path.encode("utf-8"))
        h.update(b"\0")
        h.update(files[path].encode("utf-8", errors="ignore"))
        h.update(b"\0")
    return h.hexdigest()


def _compose_source_text(files: dict[str, str]) -> str:
    parts: list[str] = []
    total = 0
    for path in sorted(files):
        chunk = f"// FILE: {path}\n{files[path]}\n"
        c_bytes = len(chunk.encode("utf-8", errors="ignore"))
        if total + c_bytes > MAX_TOTAL_SOURCE_BYTES:
            break
        parts.append(chunk)
        total += c_bytes
    return "\n".join(parts)


def fetch_materialization_meta(
    session: Session,
    space_id: UUID,
    op_slug: str,
    snap: OpSnapshot | None,
    *,
    strict: bool = False,
) -> dict[str, Any]:
    """Read ONLY Postgres metadata needed to materialize ``snap`` outside DB locks."""
    if snap is None or not op_slug:
        return {}
    if _is_tarball_path(snap.archive_path):
        return {
            "space_id": str(space_id),
            "op_slug": op_slug,
            "target_rev": int(snap.rev),
            "target_sha256": str(snap.archive_sha256 or ""),
            "base_archive_path": str(snap.archive_path),
            "base_sha256": str(snap.archive_sha256 or ""),
            "patch_chain": [],
        }
    chain_info = resolve_base_tarball_and_patches(
        session, space_id, op_slug, snap, strict_lineage=strict
    )
    base_id_str = chain_info.get("base_snapshot_id")
    if not base_id_str:
        return {}
    base_snap = session.scalar(
        select(OpSnapshot).where(
            OpSnapshot.space_id == space_id,
            OpSnapshot.id == UUID(base_id_str),
        )
    )
    if base_snap is None or not _is_tarball_path(base_snap.archive_path):
        return {}
    return {
        "space_id": str(space_id),
        "op_slug": op_slug,
        "target_rev": int(snap.rev),
        "target_sha256": str(snap.archive_sha256 or ""),
        "base_archive_path": str(base_snap.archive_path),
        "base_sha256": str(base_snap.archive_sha256 or ""),
        "patch_chain": list(chain_info.get("patch_chain") or []),
        **({"patch_archives": chain_info["patch_archives"]} if strict else {}),
    }


def _cache_file_path(
    store: SnapshotStore, space_id: str, op_slug: str, rev: int, key_hash: str
) -> Path | None:
    if not (_SAFE_KEY_RE.match(space_id) and _SAFE_KEY_RE.match(op_slug)):
        return None
    cache_dir = store.root / "_cache" / "materialized" / space_id
    return cache_dir / f"{op_slug}_r{rev}_{key_hash[:16]}.json"


def materialize_source_from_meta(
    meta: dict[str, Any],
    *,
    snapshot_root: str | Path | None = None,
    use_cache: bool = True,
    verify_base: bool = False,
) -> MaterializedSource:
    """Materialize source files from metadata returned by ``fetch_materialization_meta``."""
    if not meta or not meta.get("base_archive_path"):
        return MaterializedSource(materialized=False, error="missing_base_tarball")
    if verify_base:
        # Material gates need the same bytes checked and parsed in this call.
        use_cache = False
        if not meta.get("base_sha256"):
            return MaterializedSource(materialized=False, error="missing_base_digest")
    store = SnapshotStore(root_dir=snapshot_root)
    space_id = str(meta.get("space_id") or "")
    op_slug = str(meta.get("op_slug") or "")
    target_rev = int(meta.get("target_rev") or 0)
    patch_chain = list(meta.get("patch_chain") or [])
    key_material = json.dumps(
        {
            "base": meta.get("base_sha256") or "",
            "target": meta.get("target_sha256") or "",
            "patches": [
                hashlib.sha256(p.encode("utf-8")).hexdigest() for p in patch_chain
            ],
        },
        sort_keys=True,
    )
    key_hash = hashlib.sha256(key_material.encode("utf-8")).hexdigest()
    cache_path = (
        _cache_file_path(store, space_id, op_slug, target_rev, key_hash)
        if use_cache
        else None
    )
    if cache_path is not None and cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            files = cached.get("files")
            if isinstance(files, dict) and files:
                return MaterializedSource(
                    materialized=True,
                    base_rev=target_rev,
                    sha256=str(cached.get("sha256") or key_hash),
                    file_sources={str(k): str(v) for k, v in files.items()},
                    source_text=_compose_source_text(
                        {str(k): str(v) for k, v in files.items()}
                    ),
                )
        except Exception:
            pass

    try:
        if verify_base:
            archives = meta.get("patch_archives", [])
            if len(archives) != len(patch_chain):
                return MaterializedSource(
                    materialized=False, error="incomplete_patch_chain"
                )
            for (path, digest), patch in zip(archives, patch_chain, strict=True):
                if (
                    not digest
                    or not patch.strip()
                    or store.read_snapshot(path, expected_sha256=digest)
                    != patch.encode("utf-8")
                ):
                    return MaterializedSource(
                        materialized=False, error="invalid_patch_archive"
                    )
        tar_bytes = store.read_snapshot(
            meta["base_archive_path"],
            expected_sha256=meta["base_sha256"] if verify_base else None,
        )
        files = _extract_tar_sources(tar_bytes)
        for patch in patch_chain:
            if isinstance(patch, str) and patch.strip():
                files = apply_unified_diff_to_files(files, patch)
        if not files:
            return MaterializedSource(
                materialized=False, base_rev=target_rev, error="no_source_files"
            )
        digest = _compute_digest(files)
        if cache_path is not None:
            tmp_path: Path | None = None
            try:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=cache_path.parent,
                    prefix=f"{cache_path.stem}_",
                    suffix=".tmp",
                    delete=False,
                ) as tmp_f:
                    tmp_path = Path(tmp_f.name)
                    json.dump(
                        {"sha256": digest, "rev": target_rev, "files": files},
                        tmp_f,
                        ensure_ascii=False,
                    )
                os.replace(tmp_path, cache_path)
            except OSError:
                if tmp_path is not None:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
        return MaterializedSource(
            materialized=True,
            base_rev=target_rev,
            sha256=digest,
            file_sources=files,
            source_text=_compose_source_text(files),
        )
    except Exception as exc:
        return MaterializedSource(
            materialized=False,
            base_rev=target_rev,
            error=type(exc).__name__
            if verify_base
            else f"{type(exc).__name__}: {str(exc)[:140]}",
        )


def materialize_op_source(
    session: Session,
    space_id: UUID,
    op_slug: str,
    snap: OpSnapshot | None,
    *,
    snapshot_root: str | Path | None = None,
) -> MaterializedSource:
    """Convenience helper for tests and direct callers."""
    meta = fetch_materialization_meta(session, space_id, op_slug, snap)
    return materialize_source_from_meta(meta, snapshot_root=snapshot_root)


__all__ = [
    "MaterializedSource",
    "apply_unified_diff_to_files",
    "fetch_materialization_meta",
    "materialize_op_source",
    "materialize_source_from_meta",
]
