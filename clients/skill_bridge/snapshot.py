import base64
import hashlib
import json
import os
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from .hub import MAX_RESPONSE_BYTES, HubClient, profile_identity
from .protocol import canonical_json, release_file_path

SHA256_HEX = re.compile(r"[a-f0-9]{64}")
MAX_SNAPSHOT_BYTES = 64 * 1024 * 1024
MAX_FILES = 2048
DEFAULT_BATCH = "b2"


@dataclass(frozen=True)
class Snapshot:
    space_id: str
    release_seq: int
    manifest_hash: str
    invalidation_epoch: int

    @property
    def directory(self) -> str:
        return f"{self.release_seq}-{self.manifest_hash}"


@dataclass(frozen=True)
class TrustKey:
    pem_path: Path
    key_id: str

    def verify(self, unsigned: bytes, signature: dict) -> None:
        try:
            from cryptography.exceptions import InvalidSignature
            from cryptography.hazmat.primitives.asymmetric.ed25519 import (
                Ed25519PublicKey,
            )
            from cryptography.hazmat.primitives.serialization import load_pem_public_key
        except ImportError as exc:
            raise ValueError(
                "Signed snapshot verification requires cryptography"
            ) from exc
        if (
            signature.get("algorithm") != "Ed25519"
            or signature.get("key_id") != self.key_id
        ):
            raise ValueError("Snapshot signature does not use the configured trust key")
        key = load_pem_public_key(self.pem_path.read_bytes())
        if not isinstance(key, Ed25519PublicKey):
            raise ValueError("Snapshot public key must be Ed25519")
        try:
            key.verify(base64.b64decode(signature["value"], validate=True), unsigned)
        except (InvalidSignature, KeyError, TypeError, ValueError) as exc:
            raise ValueError("Snapshot signature verification failed") from exc


def _read_verified_file(directory: Path, record: dict) -> None:
    path = directory
    for part in record["path"].split("/"):
        path /= part
        if path.is_symlink():
            raise ValueError("Snapshot cache contains a symbolic link")
    if not path.is_file() or path.stat().st_size != record["size"]:
        raise ValueError("Cached snapshot file is missing or has the wrong size")
    with path.open("rb") as stored:
        if hashlib.file_digest(stored, "sha256").hexdigest() != record["sha256"]:
            raise ValueError("Cached snapshot file hash is invalid")


def _integer(value: object, *, minimum: int = 0) -> bool:
    return type(value) is int and minimum <= value <= 2**63 - 1


def _validate_files(files: object) -> None:
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_FILES:
        raise ValueError("Snapshot has an invalid file list")
    ids = set()
    total_size = 0
    for record in files:
        if not isinstance(record, dict):
            raise ValueError("Invalid snapshot file record")
        file_id, size, digest = (
            record.get("id"),
            record.get("size"),
            record.get("sha256"),
        )
        if not isinstance(file_id, str) or file_id in ids:
            raise ValueError("Snapshot file identifiers must be unique strings")
        expected_path = release_file_path(file_id)
        if (
            record.get("path") != expected_path
            or not _integer(size)
            or size > MAX_RESPONSE_BYTES
            or not isinstance(digest, str)
            or not SHA256_HEX.fullmatch(digest)
        ):
            raise ValueError("Snapshot file name, size or hash is invalid")
        ids.add(file_id)
        total_size += size
    if "index" not in ids or total_size > MAX_SNAPSHOT_BYTES:
        raise ValueError("Snapshot needs a bounded file set with an INDEX.json entry")


def _verify_manifest(manifest: object, trust: TrustKey) -> Snapshot:
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise ValueError("Unsupported snapshot manifest schema")
    signature, manifest_hash = manifest.get("signature"), manifest.get("manifest_hash")
    if not isinstance(signature, dict) or not isinstance(manifest_hash, str):
        raise ValueError("Snapshot requires a signed content manifest")
    unsigned = canonical_json(
        {
            name: value
            for name, value in manifest.items()
            if name not in {"signature", "manifest_hash"}
        }
    )
    if hashlib.sha256(unsigned).hexdigest() != manifest_hash:
        raise ValueError("Snapshot manifest hash is invalid")
    trust.verify(unsigned, signature)
    seq, epoch = manifest.get("release_seq"), manifest.get("invalidation_epoch")
    if not _integer(seq, minimum=1) or not _integer(epoch):
        raise ValueError("Snapshot release sequence or invalidation epoch is invalid")
    space_id = str(UUID(manifest["space_id"]))
    _validate_files(manifest.get("files"))
    return Snapshot(space_id, seq, manifest_hash, epoch)


def _write_file(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as target:
        target.write(content)
        target.flush()
        os.fsync(target.fileno())


def _sync_dir(path: Path) -> None:
    if os.name != "nt":
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


class SnapshotCache:
    def __init__(self, directory: Path):
        self.directory = directory
        self.releases = directory / "releases"
        self.releases.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self._database() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS observed (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    space_id TEXT NOT NULL, head_seq INTEGER NOT NULL,
                    invalidation_epoch INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cache_head (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    release_seq INTEGER NOT NULL, manifest_hash TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS round_pins (
                    workspace_id TEXT NOT NULL, round_id TEXT NOT NULL,
                    release_seq INTEGER, manifest_hash TEXT,
                    PRIMARY KEY (workspace_id, round_id)
                );
                """
            )

    @contextmanager
    def _database(self):
        connection = sqlite3.connect(self.directory / "cache.sqlite3", timeout=5)
        try:
            yield connection
        finally:
            connection.close()

    def observe(self, status: dict) -> tuple[str, int, int]:
        space_id, _ = profile_identity(status)
        head, epoch = status.get("head_seq"), status.get("invalidation_epoch")
        if not _integer(head) or not _integer(epoch):
            raise ValueError("Hub status has an invalid release sequence or epoch")
        with self._database() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute(
                "SELECT space_id, head_seq, invalidation_epoch FROM observed"
            ).fetchone()
            if previous and (
                space_id != previous[0] or head < previous[1] or epoch < previous[2]
            ):
                raise ValueError(
                    "Hub status would change the space or roll back the observed head"
                )
            connection.execute(
                "INSERT OR REPLACE INTO observed VALUES (1, ?, ?, ?)",
                (space_id, head, epoch),
            )
        return space_id, head, epoch

    def sync(self, client: HubClient, status: dict, trust: TrustKey) -> Snapshot:
        before = self.observe(status)
        manifest = client.latest_release()
        snapshot = _verify_manifest(manifest, trust)
        if (
            snapshot.space_id,
            snapshot.release_seq,
            snapshot.invalidation_epoch,
        ) != before:
            raise ValueError(
                "Manifest does not match the current release and invalidation epoch"
            )

        with TemporaryDirectory(prefix=".incoming-", dir=self.releases) as stage:
            staging = Path(stage) / "snapshot"
            for record in manifest["files"]:
                content = client.release_file(snapshot.release_seq, record["id"])
                if (
                    len(content) != record["size"]
                    or hashlib.sha256(content).hexdigest() != record["sha256"]
                ):
                    raise ValueError(
                        "Downloaded snapshot file does not match its manifest"
                    )
                _write_file(staging / record["path"], content)
            _write_file(staging / "manifest.json", canonical_json(manifest))
            directories = [path for path in staging.rglob("*") if path.is_dir()]
            for directory in sorted(directories, key=lambda path: -len(path.parts)):
                _sync_dir(directory)
            _sync_dir(staging)

            after_status = client.status()
            if (
                profile_identity(after_status) != profile_identity(status)
                or self.observe(after_status) != before
            ):
                raise ValueError(
                    "Hub identity, release or invalidation epoch changed during sync"
                )
            self._install(snapshot, staging, manifest, before)
        return snapshot

    def _install(
        self, snapshot: Snapshot, staging: Path, manifest: dict, status: tuple
    ) -> None:
        destination = self.releases / snapshot.directory
        with self._database() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            observed = connection.execute(
                "SELECT space_id, head_seq, invalidation_epoch FROM observed"
            ).fetchone()
            if observed != status:
                raise ValueError(
                    "A newer Hub status was observed while installing the snapshot"
                )
            previous = connection.execute(
                "SELECT release_seq, manifest_hash FROM cache_head"
            ).fetchone()
            if (
                previous
                and previous[0] == snapshot.release_seq
                and previous[1] != snapshot.manifest_hash
            ):
                raise ValueError(
                    "A different manifest already uses this release sequence"
                )
            if destination.is_symlink():
                raise ValueError("Snapshot destination cannot be a symbolic link")
            if destination.exists():
                manifest_path = destination / "manifest.json"
                if (
                    manifest_path.is_symlink()
                    or manifest_path.stat().st_size > MAX_RESPONSE_BYTES
                ):
                    raise ValueError("The existing snapshot manifest is invalid")
                if manifest_path.read_bytes() != canonical_json(manifest):
                    raise ValueError(
                        "The existing snapshot manifest differs from the downloaded version"
                    )
                for record in manifest["files"]:
                    _read_verified_file(destination, record)
            else:
                os.replace(staging, destination)
                _sync_dir(self.releases)
            connection.execute(
                "INSERT OR REPLACE INTO cache_head VALUES (1, ?, ?)",
                (snapshot.release_seq, snapshot.manifest_hash),
            )

    def pin(
        self,
        workspace_id: UUID,
        round_id: str,
        trust: TrustKey | None,
        *,
        online: bool,
        batch_id: str = DEFAULT_BATCH,
        problem_version_id: int = 1,
    ) -> dict:
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", batch_id) or not _integer(
            problem_version_id, minimum=1
        ):
            raise ValueError("Invalid batch or problem version")
        require_general = (batch_id, problem_version_id) != ("b1", 1)
        # Legacy cache keys are bare UUIDs. Only an explicit b1/v1 review
        # can read those pins. Other scopes share verified files, not pins.
        namespace = str(workspace_id)
        if require_general:
            namespace = f"{batch_id}:{problem_version_id}:{workspace_id}"
        identity = (namespace, round_id)
        with self._database() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            pin = connection.execute(
                "SELECT release_seq, manifest_hash FROM round_pins WHERE workspace_id = ? AND round_id = ?",
                identity,
            ).fetchone()
            existing_pin = pin is not None
            if pin is None:
                pin = connection.execute(
                    "SELECT release_seq, manifest_hash FROM cache_head"
                ).fetchone()
            state = {
                "workspace_id": str(workspace_id),
                "round_id": round_id,
                "batch_id": batch_id,
                "problem_version_id": problem_version_id,
                "stale": not online,
            }
            if pin is None or pin[0] is None:
                connection.execute(
                    "INSERT OR IGNORE INTO round_pins VALUES (?, ?, NULL, NULL)",
                    identity,
                )
                return {**state, "source": "seed"}
            if trust is None:
                raise ValueError(
                    "Set the snapshot public key and key ID to read a cached snapshot"
                )
            seq, manifest_hash = pin
            if not _integer(seq, minimum=1) or not SHA256_HEX.fullmatch(manifest_hash):
                raise ValueError("Invalid recorded snapshot pin")
            location = self.releases / f"{seq}-{manifest_hash}"
            manifest_path = location / "manifest.json"
            if location.is_symlink() or manifest_path.is_symlink():
                raise ValueError("Cached snapshot manifest cannot be a symbolic link")
            with manifest_path.open("rb") as manifest_file:
                raw_manifest = manifest_file.read(MAX_RESPONSE_BYTES + 1)
            if len(raw_manifest) > MAX_RESPONSE_BYTES:
                raise ValueError("Cached snapshot manifest exceeds the local limit")
            manifest = json.loads(raw_manifest)
            snapshot = _verify_manifest(manifest, trust)
            observed_space, _, epoch = connection.execute(
                "SELECT space_id, head_seq, invalidation_epoch FROM observed"
            ).fetchone()
            if (snapshot.release_seq, snapshot.manifest_hash, snapshot.space_id) != (
                seq,
                manifest_hash,
                observed_space,
            ):
                raise ValueError("Cached manifest does not match the recorded release")
            # A pre-existing pin must pass the same check as a new cache hit.
            # Only the signed, fully verified manifest can assert portability.
            if require_general or snapshot.invalidation_epoch == epoch:
                for record in manifest["files"]:
                    _read_verified_file(location, record)
            if require_general and manifest.get("offline_scope") != "general":
                return {
                    **state,
                    "source": "needs_review",
                    "reason": "GENERAL_SNAPSHOT_REQUIRED",
                    "release_seq": seq,
                }
            if snapshot.invalidation_epoch != epoch:
                if existing_pin:
                    return {**state, "source": "needs_review", "release_seq": seq}
                connection.execute(
                    "INSERT INTO round_pins VALUES (?, ?, NULL, NULL)", identity
                )
                return {
                    **state,
                    "source": "seed",
                    "reason": "INVALIDATION_EPOCH_ADVANCED",
                }
            connection.execute(
                "INSERT OR IGNORE INTO round_pins VALUES (?, ?, ?, ?)",
                (*identity, *pin),
            )
            return {
                **state,
                "source": "snapshot",
                "release_seq": seq,
                "manifest_hash": manifest_hash,
                "path": str(location),
            }
