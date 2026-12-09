import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .protocol import canonical_json, parse_batch

SCHEMA = """
CREATE TABLE IF NOT EXISTS profile_config (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
    idempotency_key TEXT PRIMARY KEY,
    payload BLOB NOT NULL,
    payload_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'sending', 'acked', 'dead')),
    created_at REAL NOT NULL,
    retry_at REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    lease_token TEXT,
    lease_until REAL,
    receipt BLOB,
    last_error TEXT
);
CREATE INDEX IF NOT EXISTS outbox_pending ON outbox (status, retry_at, created_at);
CREATE INDEX IF NOT EXISTS outbox_leases ON outbox (status, lease_until);
"""


class LocalConflict(ValueError):
    """A local key was already bound to another payload."""


@dataclass(frozen=True)
class LeasedBatch:
    idempotency_key: str
    payload: bytes
    lease_token: str
    attempts: int


class Outbox:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(SCHEMA)

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA synchronous = FULL")
            yield connection
        finally:
            connection.close()

    def bind(
        self,
        *,
        destination: str,
        space_id: str | None = None,
        team_id: str | None = None,
    ):
        bindings = {
            "destination": destination,
            "space_id": space_id,
            "team_id": team_id,
        }
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for key, value in bindings.items():
                if value is None:
                    continue
                current = connection.execute(
                    "SELECT value FROM profile_config WHERE key = ?", (key,)
                ).fetchone()
                if current is not None and current[0] != value:
                    raise ValueError(
                        f"The selected profile is bound to a different {key}"
                    )
                connection.execute(
                    "INSERT OR IGNORE INTO profile_config (key, value) VALUES (?, ?)",
                    (key, value),
                )
            connection.commit()

    def enqueue(self, source: bytes) -> dict:
        key, payload, digest = parse_batch(source)
        now = time.time()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            inserted = connection.execute(
                """
                INSERT INTO outbox (
                    idempotency_key, payload, payload_hash, status, created_at, retry_at
                ) VALUES (?, ?, ?, 'pending', ?, ?)
                ON CONFLICT (idempotency_key) DO NOTHING
                """,
                (key, payload, digest, now, now),
            ).rowcount
            row = connection.execute(
                "SELECT * FROM outbox WHERE idempotency_key = ?", (key,)
            ).fetchone()
            if row["payload_hash"] != digest:
                raise LocalConflict(
                    "This idempotency key already identifies a different batch"
                )
            connection.commit()
        return {
            "idempotency_key": key,
            "status": row["status"],
            "replayed": not bool(inserted),
            "receipt": json.loads(row["receipt"])
            if row["receipt"] is not None
            else None,
        }

    def claim(self, *, lease_seconds: float = 60) -> LeasedBatch | None:
        if lease_seconds <= 0:
            raise ValueError("Lease duration must be positive")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            now = time.time()
            row = connection.execute(
                """
                SELECT idempotency_key, payload, attempts FROM outbox
                WHERE (status = 'pending' AND retry_at <= ?)
                   OR (status = 'sending' AND lease_until <= ?)
                ORDER BY created_at, idempotency_key LIMIT 1
                """,
                (now, now),
            ).fetchone()
            if row is None:
                connection.commit()
                return None
            token = str(uuid4())
            attempts = row["attempts"] + 1
            connection.execute(
                """
                UPDATE outbox SET status = 'sending', lease_token = ?, lease_until = ?, attempts = ?
                WHERE idempotency_key = ?
                """,
                (token, now + lease_seconds, attempts, row["idempotency_key"]),
            )
            connection.commit()
        return LeasedBatch(row["idempotency_key"], row["payload"], token, attempts)

    def acknowledge(self, batch: LeasedBatch, receipt: dict) -> bool:
        return self._finish(batch, status="acked", receipt=canonical_json(receipt))

    def reject(self, batch: LeasedBatch, reason_code: str) -> bool:
        return self._finish(batch, status="dead", error=reason_code)

    def requeue(self, batch: LeasedBatch, reason_code: str, delay: float) -> bool:
        return self._finish(batch, status="pending", error=reason_code, delay=delay)

    def _finish(self, batch, *, status, receipt=None, error=None, delay=0) -> bool:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            now = time.time()
            result = connection.execute(
                """
                UPDATE outbox SET status = ?, receipt = ?, last_error = ?, retry_at = ?,
                    lease_token = NULL, lease_until = NULL
                WHERE idempotency_key = ? AND status = 'sending'
                  AND lease_token = ? AND lease_until > ?
                """,
                (
                    status,
                    receipt,
                    error,
                    now + delay,
                    batch.idempotency_key,
                    batch.lease_token,
                    now,
                ),
            )
            connection.commit()
        return result.rowcount == 1

    def counts(self) -> dict[str, int]:
        counts = dict.fromkeys(("pending", "sending", "acked", "dead"), 0)
        with self._connect() as connection:
            counts.update(
                connection.execute(
                    "SELECT status, count(*) FROM outbox GROUP BY status"
                )
            )
        return counts

    def receipt(self, key: str) -> dict | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT idempotency_key, status, attempts, last_error, receipt
                FROM outbox WHERE idempotency_key = ?
                """,
                (key,),
            ).fetchone()
        if row is None:
            return None
        result = dict(row)
        if result["receipt"] is not None:
            result["receipt"] = json.loads(result["receipt"])
        return result
