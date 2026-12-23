"""Independent immutable source snapshot storage (zero GitLab coupling)."""

from __future__ import annotations

import gzip
import hashlib
import io
import os
import re
import tarfile
import uuid
from pathlib import Path

DEFAULT_SNAPSHOT_DIR = "./data/snapshots"
MAX_PATCH_BYTES = 2 * 1024 * 1024  # 2 MiB

_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def compute_sha256(data: bytes) -> str:
    """Compute lowercase hexadecimal SHA-256 digest of bytes."""
    return hashlib.sha256(data).hexdigest()


def validate_unified_diff(patch_text: str) -> tuple[bool, str]:
    """Perform structural sanity checks on a unified diff string."""
    if not isinstance(patch_text, str):
        return (False, "patch_text must be a string")
    if "\x00" in patch_text:
        return (False, "patch contains null bytes")

    encoded = patch_text.encode("utf-8")
    if len(encoded) > MAX_PATCH_BYTES:
        return (False, f"patch exceeds maximum size of {MAX_PATCH_BYTES} bytes (2 MiB)")

    if not patch_text.strip():
        return (False, "patch is empty")

    lines = patch_text.splitlines()
    has_minus = any(line.startswith("--- ") for line in lines)
    has_plus = any(line.startswith("+++ ") for line in lines)
    has_hunk = any(line.startswith("@@ ") and " @@" in line for line in lines)
    has_git_header = any(line.startswith("diff --git ") for line in lines)

    if not ((has_minus and has_plus) or has_hunk or has_git_header):
        return (
            False,
            "patch is missing unified diff markers (---/+++, @@, or diff --git)",
        )

    return (True, "ok")


def _validate_archive_member_path(name: str) -> str:
    """Validate and normalize a relative POSIX member path for tarball creation."""
    if not name or "\x00" in name:
        raise ValueError(f"Invalid archive member path: {name!r}")
    normalized = name.replace("\\", "/").lstrip("/")
    if name.startswith("/") or name.startswith("\\"):
        raise ValueError(f"Absolute archive member path is forbidden: {name!r}")
    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise ValueError(f"Path traversal in archive member path: {name!r}")
    return "/".join(parts)


def make_tarball_from_files(files: dict[str, bytes]) -> bytes:
    """Build a deterministic gzip-compressed tarball (sorted entries, mtime=0)."""
    normalized_entries: list[tuple[str, bytes]] = []
    seen: set[str] = set()
    for raw_path, content in files.items():
        clean_path = _validate_archive_member_path(raw_path)
        if clean_path in seen:
            raise ValueError(
                f"Duplicate archive member path after normalization: {clean_path!r}"
            )
        seen.add(clean_path)
        normalized_entries.append((clean_path, bytes(content)))

    normalized_entries.sort(key=lambda item: item[0])

    raw_buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=raw_buf, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT) as tf:
            for member_path, payload in normalized_entries:
                info = tarfile.TarInfo(name=member_path)
                info.size = len(payload)
                info.mtime = 0
                info.mode = 0o644
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                tf.addfile(info, io.BytesIO(payload))
    return raw_buf.getvalue()


def _validate_segment(label: str, value: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be a non-empty string")
    if "/" in value or "\\" in value or ".." in value or "\x00" in value:
        raise ValueError(f"{label} contains forbidden path characters: {value!r}")
    if not _SAFE_SEGMENT_RE.match(value):
        raise ValueError(f"{label} contains invalid characters: {value!r}")
    return value


class SnapshotStore:
    """Path-traversal-safe immutable local filesystem store for source snapshots."""

    compute_sha256 = staticmethod(compute_sha256)
    validate_unified_diff = staticmethod(validate_unified_diff)
    make_tarball_from_files = staticmethod(make_tarball_from_files)

    def __init__(self, root_dir: str | Path | None = None) -> None:
        raw_root = (
            root_dir
            if root_dir is not None
            else os.getenv("APEX_SNAPSHOT_DIR", DEFAULT_SNAPSHOT_DIR)
        )
        self.root = Path(raw_root).resolve()

    def _resolve_within_root(self, relative_path: str | Path) -> Path:
        raw = str(relative_path)
        if not raw or "\x00" in raw:
            raise ValueError("Invalid snapshot relative path")
        if raw.startswith("/") or "\\" in raw:
            raise ValueError(f"Snapshot path must be relative POSIX path: {raw!r}")
        rel = Path(raw)
        if rel.is_absolute() or ".." in rel.parts:
            raise ValueError(f"Path traversal detected in snapshot path: {raw!r}")

        root_str = os.path.normpath(str(self.root))
        root_prefix = root_str if root_str.endswith(os.sep) else root_str + os.sep
        normalized = os.path.normpath(os.path.join(root_str, raw))
        if not normalized.startswith(root_prefix):
            raise ValueError(f"Snapshot path escapes root directory: {raw!r}")

        resolved = os.path.realpath(normalized)
        if not resolved.startswith(root_prefix):
            raise ValueError(f"Snapshot path escapes root directory: {raw!r}")
        return Path(resolved)

    def save_snapshot(
        self,
        space_id: str,
        op_slug: str,
        rev: int,
        *,
        tarball_bytes: bytes | None = None,
        patch_text: str = "",
    ) -> tuple[str, str]:
        """Persist an immutable revision tarball or patch and return ``(relative_path, sha256_hex)``."""
        safe_space = _validate_segment("space_id", space_id)
        safe_op = _validate_segment("op_slug", op_slug)
        if isinstance(rev, bool) or not isinstance(rev, int) or rev < 0:
            raise ValueError(f"rev must be a non-negative integer, got {rev!r}")

        if tarball_bytes is not None:
            if (
                not isinstance(tarball_bytes, (bytes, bytearray))
                or len(tarball_bytes) == 0
            ):
                raise ValueError("tarball_bytes must be non-empty bytes")
            payload = bytes(tarball_bytes)
            filename = f"rev_{rev}.tar.gz"
        elif patch_text:
            ok, reason = validate_unified_diff(patch_text)
            if not ok:
                raise ValueError(f"Invalid unified diff: {reason}")
            payload = patch_text.encode("utf-8")
            filename = f"rev_{rev}.patch"
        else:
            raise ValueError(
                "Either tarball_bytes or non-empty patch_text must be provided"
            )

        relative_path = f"{safe_space}/{safe_op}/{filename}"
        target = self._resolve_within_root(relative_path)
        sha256_hex = compute_sha256(payload)

        if target.exists():
            existing_sha = compute_sha256(target.read_bytes())
            if existing_sha == sha256_hex:
                return (relative_path, sha256_hex)
            raise FileExistsError(
                f"Immutable snapshot already exists with different digest: {relative_path}"
            )

        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._resolve_within_root(
            f"{safe_space}/{safe_op}/.tmp_{uuid.uuid4().hex}"
        )
        try:
            with open(tmp_path, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(tmp_path, target)
            except FileExistsError:
                existing_sha = compute_sha256(target.read_bytes())
                if existing_sha == sha256_hex:
                    return (relative_path, sha256_hex)
                raise FileExistsError(
                    f"Immutable snapshot already exists with different digest: {relative_path}"
                ) from None
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

        return (relative_path, sha256_hex)

    def read_snapshot(
        self,
        relative_path: str,
        expected_sha256: str | None = None,
    ) -> bytes:
        """Read a snapshot artifact safely inside root and verify optional SHA-256."""
        target = self._resolve_within_root(relative_path)
        if not target.is_file():
            raise FileNotFoundError(f"Snapshot artifact not found: {relative_path}")

        data = target.read_bytes()
        if expected_sha256 is not None:
            actual = compute_sha256(data)
            if actual != expected_sha256.strip().lower():
                raise ValueError(
                    f"Snapshot SHA-256 mismatch for {relative_path}: "
                    f"expected {expected_sha256}, got {actual}"
                )
        return data
