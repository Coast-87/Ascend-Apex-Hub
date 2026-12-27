"""Short-lived, probe-only Edge credentials. The parent Agent token stays on the client."""

import hashlib
import json
import os
import re
import time
from datetime import UTC, datetime

from cryptography.fernet import Fernet, InvalidToken
from pydantic import BaseModel, ConfigDict, Field

from app.errors import ApiError

PREFIX = "ajp_"
TTL = 600


class Ticket(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    parent_digest: str = Field(pattern=r"^[0-9a-f]{64}$", repr=False)
    binding: str = Field(pattern=r"^[0-9a-f]{64}$")
    expires: int
    receipt_only: bool


def _cipher():
    # Independent API-only secret, shared across replicas. No development default.
    key = os.environ.get("APEX_JUDGE_SESSION_KEY", "").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{43}=", key):
        try:
            return Fernet(key.encode("ascii"))
        except (ValueError, TypeError):
            pass
    return None


def configured():
    return _cipher() is not None


def binding_id(principal, grant):
    # Stable across renewals. Changing the account or granting authority revokes it.
    data = [
        str(principal.space_id),
        str(principal.team_id),
        str(principal.agent_id),
        str(principal.user_id),
        str(grant.approval_id),
        # Extending the same grant must not strand a previously confirmed job.
        # Both deadlines are checked independently for each request.
        grant.probe_enrollment.model_dump(mode="json", exclude={"expires_at"}),
    ]
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def issue(principal, grant, parent_digest, *, receipt_only):
    cipher = _cipher()
    if not cipher:
        raise ApiError(403, "PROBE_SESSION_DISABLED", "部署方需配置探针会话密钥")
    now = int(time.time())
    expires = min(
        now + TTL,
        int(grant.expires_at.timestamp()),
        int(grant.probe_enrollment.expires_at.timestamp()),
    )
    if expires <= now:
        raise ApiError(403, "PROBE_GRANT_EXPIRED", "探针端授权已过期")
    ticket = Ticket(
        parent_digest=parent_digest,
        binding=binding_id(principal, grant),
        expires=expires,
        receipt_only=receipt_only,
    )
    token = PREFIX + cipher.encrypt(ticket.model_dump_json().encode()).decode("ascii")
    return {
        "token": token,
        "expires_in": expires - now,
        "expires_at": datetime.fromtimestamp(expires, UTC).isoformat(),
        "receipt_only": receipt_only,
    }


def decode(token):
    cipher = _cipher()
    if cipher and token.startswith(PREFIX) and len(token) <= 1024 and token.isascii():
        try:
            ticket = Ticket.model_validate_json(
                cipher.decrypt(token[len(PREFIX) :].encode(), ttl=TTL)
            )
            if ticket.expires > time.time():
                return ticket
        except (InvalidToken, ValueError):
            pass
    raise ApiError(
        401, "PROBE_SESSION_INVALID", "探针会话无效或已过期，请使用原 Apex Key 重新接入"
    )
