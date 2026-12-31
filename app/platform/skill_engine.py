"""Distribute deterministic static skill bundles."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import zipfile
from functools import lru_cache
from os import getenv
from pathlib import Path
from stat import S_ISREG
from typing import Any

from app.errors import ApiError

CORE_SKILL_VERSION = "3.1.0"
MIN_SUPPORTED_CORE_VER = "1.0.0"
CONTEST_KIT_NAME = "ascendc-op-contest-kit"
CONTEST_KIT_VERSION = "2.7.2"
CORE_SKILL_PATH = (
    Path(__file__).resolve().parents[2] / "skills" / "ascend-apex-thin" / "SKILL.md"
)
CONTEST_KIT_DIR = (
    Path(__file__).resolve().parents[2] / "skills" / "ascendc-op-contest-kit"
)


def _load_ed25519_private_key(key_spec: str):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    raw_bytes: bytes | None = None
    stripped = key_spec.strip()
    if stripped.startswith("-----BEGIN"):
        raw_bytes = stripped.encode("utf-8")
    else:
        candidate = Path(stripped)
        if candidate.is_file():
            raw_bytes = candidate.read_bytes()

    if raw_bytes is not None:
        try:
            loaded = load_pem_private_key(raw_bytes, password=None)
            if isinstance(loaded, Ed25519PrivateKey):
                return loaded
        except (TypeError, ValueError):
            pass
        if len(raw_bytes) == 32:
            return Ed25519PrivateKey.from_private_bytes(raw_bytes)
        try:
            decoded = base64.b64decode(raw_bytes.strip(), validate=True)
            if len(decoded) == 32:
                return Ed25519PrivateKey.from_private_bytes(decoded)
        except Exception:
            pass
        raise ValueError("Unsupported Ed25519 private key format")

    # Inline raw base64 or hex 32-byte key
    try:
        decoded_b64 = base64.b64decode(stripped, validate=True)
        if len(decoded_b64) == 32:
            return Ed25519PrivateKey.from_private_bytes(decoded_b64)
    except Exception:
        pass
    try:
        decoded_hex = bytes.fromhex(stripped)
        if len(decoded_hex) == 32:
            return Ed25519PrivateKey.from_private_bytes(decoded_hex)
    except ValueError:
        pass
    raise ValueError("Unable to load Ed25519 signing key")


def sign_content(content: bytes) -> tuple[str | None, str | None]:
    """Sign bytes with Ed25519 if ``APEX_SNAPSHOT_SIGNING_KEY`` is configured."""
    key_spec = getenv("APEX_SNAPSHOT_SIGNING_KEY")
    if not key_spec or not key_spec.strip():
        return (None, None)
    raw_key_id = (getenv("APEX_SNAPSHOT_SIGNING_KEY_ID") or "").strip()
    key_id = raw_key_id[:80] if raw_key_id else None
    try:
        key = _load_ed25519_private_key(key_spec)
        signature = base64.b64encode(key.sign(content)).decode("ascii")
        return (signature, key_id)
    except (ImportError, OSError, TypeError, ValueError):
        return (None, None)


def read_core_skill() -> tuple[str, str, str | None, str | None]:
    """Read static thin core SKILL.md and sign it when an Ed25519 key is available."""
    markdown = CORE_SKILL_PATH.read_text(encoding="utf-8")
    sig_b64, key_id = sign_content(markdown.encode("utf-8"))
    return (markdown, CORE_SKILL_VERSION, sig_b64, key_id)


PROBE_NAME = "ascend-apex-probe"
PROBE_VERSION = "1.0.2"
PROBE_DIR = CORE_SKILL_PATH.parents[1] / PROBE_NAME

# Explicit distribution list. Never pack scratch data or archived submissions.
_PROBE_FILES = (
    "SKILL.md",
    *(
        f"references/{name}.md"
        for name in (
            "attribute_review",
            "batch_bisection",
            "gate_policy",
            "handoff",
            "hub",
            "math_and_pitfalls",
            "method_review",
        )
    ),
    *(
        f"references/example/{name}"
        for name in (
            "report.md",
            "summary.json",
            "conclusions.csv",
            "observations.csv",
            "relations.csv",
            "costs.csv",
            "reproduce.md",
        )
    ),
    *(
        f"scripts/{name}.py"
        for name in ("attribute_review", "check_score", "handoff", "probe_math")
    ),
    *(
        f"tests/test_{name}.py"
        for name in ("attribute_review", "handoff", "method_review", "probe_math")
    ),
)


def _probe_asset(name: str) -> bytes:
    path = PROBE_DIR / name
    if not path.is_file() or path.resolve() != PROBE_DIR.resolve() / name:
        raise ApiError(404, "PROBE_SKILL_INCOMPLETE", "探针包缺件或路径不合法")
    return path.read_bytes()


def read_probe_markdown() -> tuple[str, str]:
    return (
        _probe_asset("SKILL.md").decode("utf-8").replace("\r\n", "\n"),
        PROBE_VERSION,
    )


def build_probe_bundle() -> tuple[bytes, dict[str, Any]]:
    """Build archive and signed manifest from the same bytes, without shared cache state."""
    stream = io.BytesIO()
    digest = hashlib.sha256()
    hashes = {}
    with zipfile.ZipFile(stream, "w") as archive:
        for rel in sorted(_PROBE_FILES):
            data = _probe_asset(rel)
            hashes[rel] = hashlib.sha256(data).hexdigest()
            digest.update(rel.encode() + b"\0" + data + b"\0")
            info = zipfile.ZipInfo(f"{PROBE_NAME}/{rel}")
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, data)
    payload = stream.getvalue()
    manifest = {
        "name": PROBE_NAME,
        "version": PROBE_VERSION,
        "sha256": digest.hexdigest(),
        "zip_sha256": hashlib.sha256(payload).hexdigest(),
        "files": list(hashes),
        "file_sha256": hashes,
        "file_count": len(hashes),
        "download_path": "/api/v1/skills/probe.zip",
        "manifest_path": "/api/v1/skills/probe/manifest",
        "min_protocol": 1,
        "required_capabilities": ["probe-bundle-v1"],
        "handoff_protocol": "1",
        "min_python": "3.10",
        "companion_min_versions": {
            "ascend-apex-thin": CORE_SKILL_VERSION,
            CONTEST_KIT_NAME: CONTEST_KIT_VERSION,
        },
    }
    signature, key_id = sign_content(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    )
    if (getenv("APEX_SNAPSHOT_SIGNING_KEY") or "").strip() and not signature:
        raise ApiError(503, "PROBE_SIGNING_FAILED", "探针包签名不可用")
    return payload, dict(manifest, signature_ed25519=signature, key_id=key_id)


_KitFiles = tuple[tuple[Path, int, int, int, int], ...]


def _contest_kit_files(root: Path) -> _KitFiles:
    """Scan once per request, including edits within nested directories."""
    files = []
    for directory, dirs, names in root.walk(follow_symlinks=False):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != "__pycache__"]
        relative_dir = Path(*directory.parts[len(root.parts) :])
        for name in names:
            if name.startswith(".") or name == "__pycache__":
                continue
            path = directory / name
            if path.suffix.lower() in {".pyc", ".pyo"}:
                continue
            try:
                st = path.lstat()
            except FileNotFoundError:
                continue
            if S_ISREG(st.st_mode):
                files.append(
                    (
                        relative_dir / name,
                        st.st_size,
                        st.st_mtime_ns,
                        st.st_ctime_ns,
                        st.st_ino,
                    )
                )
    # Path component order (also used by apex-edge) differs from string order.
    return tuple(sorted(files))


def _read_contest_kit_file(root: Path, rel: Path) -> bytes:
    path = root / rel
    # A file or ancestor may have become a symlink since the directory scan.
    if path.resolve() != path:
        raise ApiError(404, "CONTEST_KIT_NOT_FOUND", "主战竞赛技能包路径不合法")
    return path.read_bytes()


def list_contest_kit_files() -> list[str]:
    """Return sorted relative POSIX file paths inside the hosted primary contest skill kit."""
    return [p.as_posix() for p, *_ in _contest_kit_files(CONTEST_KIT_DIR.resolve())]


def compute_contest_kit_content_sha256(
    root_dir: Path | None = None,
) -> tuple[str, list[str]]:
    """Compute a deterministic content SHA256 over sorted relative paths and file bytes."""
    root = (root_dir if root_dir is not None else CONTEST_KIT_DIR).resolve()
    rels = []
    hasher = hashlib.sha256()
    for path, *_ in _contest_kit_files(root):
        rel = path.as_posix()
        rels.append(rel)
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(_read_contest_kit_file(root, path))
        hasher.update(b"\x00")
    return (hasher.hexdigest() if rels else "", rels)


def read_contest_kit_markdown() -> tuple[str, str]:
    """Read the primary contest skill kit SKILL.md and return (markdown, version)."""
    skill_md = CONTEST_KIT_DIR / "SKILL.md"
    if skill_md.is_symlink() or not skill_md.is_file():
        from app.errors import ApiError

        raise ApiError(
            404,
            "CONTEST_KIT_NOT_FOUND",
            "主战竞赛技能包未部署或缺失 SKILL.md",
        )
    return skill_md.read_text(encoding="utf-8"), CONTEST_KIT_VERSION


@lru_cache(maxsize=1)
def _contest_kit_archive(
    root: Path, version: str, files: _KitFiles
) -> tuple[bytes, str, str]:
    """Cache one immutable ZIP and both of its digests together."""
    buf = io.BytesIO()
    content_hasher = hashlib.sha256()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path, *_ in files:
            rel = path.as_posix()
            data = _read_contest_kit_file(root, path)
            content_hasher.update(rel.encode("utf-8"))
            content_hasher.update(b"\x00")
            content_hasher.update(data)
            content_hasher.update(b"\x00")
            info = zipfile.ZipInfo(
                filename=f"{CONTEST_KIT_NAME}/{rel}",
                date_time=(2026, 12, 18, 18, 0, 0),
            )
            info.compress_type = zipfile.ZIP_DEFLATED
            is_exec_script = rel.startswith("scripts/") and rel.endswith((".py", ".sh"))
            info.external_attr = (0o755 if is_exec_script else 0o644) << 16
            zf.writestr(info, data)
    payload = buf.getvalue()
    return payload, content_hasher.hexdigest(), hashlib.sha256(payload).hexdigest()


def build_contest_kit_bundle() -> tuple[bytes, dict[str, Any]]:
    """Use one inventory for the archive, manifest and download headers."""
    root = CONTEST_KIT_DIR.resolve()
    files = _contest_kit_files(root)
    if not files:
        raise ApiError(
            404,
            "CONTEST_KIT_NOT_FOUND",
            "主战竞赛技能包目录为空或不可用",
        )
    version = CONTEST_KIT_VERSION
    payload, content_sha256, zip_sha256 = _contest_kit_archive(root, version, files)
    return payload, {
        "name": CONTEST_KIT_NAME,
        "version": version,
        "sha256": content_sha256,
        "zip_sha256": zip_sha256,
        "file_count": len(files),
        "files": [p.as_posix() for p, *_ in files],
        "download_path": "/api/v1/skills/contest-kit.zip",
        "manifest_path": "/api/v1/skills/contest-kit/manifest",
    }


def build_contest_kit_zip() -> tuple[bytes, str]:
    """Package the full primary contest skill kit as a cached ZIP."""
    payload, manifest = build_contest_kit_bundle()
    return payload, manifest["version"]


def get_contest_kit_manifest() -> dict[str, Any]:
    """Return deterministic content/zip SHA256 manifest for auto-install/update."""
    return build_contest_kit_bundle()[1]


def evaluate_contest_kit_status(
    client_version: str = "",
    client_sha256: str = "",
) -> dict[str, Any]:
    """Decide whether a client must install, upgrade, check, or skip syncing contest-kit."""
    manifest = get_contest_kit_manifest()
    cv = (client_version or "").strip()
    cs = (client_sha256 or "").strip().lower()

    if cv.lower() in {"none", "missing", "uninstalled", "absent", "0", "0.0.0"}:
        action = "INSTALL_REQUIRED"
    elif cs:
        action = (
            "UP_TO_DATE"
            if cs in {manifest["sha256"], manifest["zip_sha256"]}
            else "UPGRADE_REQUIRED"
        )
    elif cv:
        action = (
            "UP_TO_DATE"
            if cv.lstrip("vV") == manifest["version"]
            else "UPGRADE_REQUIRED"
        )
    else:
        action = "AUTO_SYNC_IF_NEEDED"

    return {
        **manifest,
        "action": action,
        "target_dir": f"~/.gemini/config/skills/{CONTEST_KIT_NAME}",
    }
