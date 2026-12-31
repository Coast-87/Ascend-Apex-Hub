"""Local MCP stdio server backed by the same authenticated REST service as the CLI."""

import json
import os
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from app.governance.verification_routes import (
    ClaimVerificationInput,
    SubmitVerificationInput,
    VerifyTaskQuery,
)
from app.platform.batches import BatchId
from app.publisher.schemas import ContextTag
from app.schemas import BatchInput, EvidenceInput, FamilyProposalInput, ProposalInput

server = FastMCP("Ascend Apex Hub")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _request(
    path: str, payload: dict | None = None, *, batch_id: BatchId | None = None
) -> dict[str, Any]:
    endpoint = os.getenv("APEX_HUB_URL", "http://127.0.0.1:8000").rstrip("/")
    parsed = urlsplit(endpoint)
    loopback = parsed.scheme == "http" and parsed.hostname in {
        "127.0.0.1",
        "::1",
        "localhost",
    }
    if (
        not (parsed.scheme == "https" or loopback)
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ToolError("Configure APEX_HUB_URL as HTTPS or loopback HTTP")
    token = os.getenv("APEX_HUB_TOKEN")
    if not token:
        raise ToolError("Configure APEX_HUB_TOKEN in the server environment")
    data = (
        json.dumps(payload, allow_nan=False).encode() if payload is not None else None
    )
    request = Request(
        endpoint + "/api/v1" + path,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    if batch_id is not None:
        request.add_header("X-Apex-Batch", batch_id)
    opener = build_opener(ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=10) as response:
            raw = response.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024:
                raise ToolError("Hub response exceeds the MCP tool budget")
            return json.loads(raw)
    except HTTPError as error:
        with error:
            try:
                code = json.loads(error.read(4096)).get("code", "HTTP_ERROR")
            except (ValueError, AttributeError):
                code = "HTTP_ERROR"
        name = (
            code
            if isinstance(code, str) and len(code) <= 64 and code.isidentifier()
            else "HTTP_ERROR"
        )
        raise ToolError(f"{name} (HTTP {error.code})") from None
    except (URLError, TimeoutError, ValueError):
        raise ToolError("Hub unavailable or returned invalid JSON") from None


@server.tool()
def kb_status() -> dict[str, Any]:
    """Read the authenticated space, current release, invalidation epoch, and queue status."""
    return _request("/status")


@server.tool()
def kb_search(
    release: int,
    query: str = "",
    context: dict | None = None,
    limit: int = 20,
    cursor: int = 0,
    batch_id: BatchId | None = None,
) -> dict[str, Any]:
    """Search a pinned release. Omit batch_id for the team's default batch."""
    return _request(
        "/search",
        {
            "release": release,
            "query": query,
            "context": context or {},
            "limit": limit,
            "cursor": cursor,
        },
        batch_id=batch_id,
    )


@server.tool()
def kb_get(
    entry_id: UUID,
    release: int,
    batch_id: BatchId | None = None,
    op_slug: ContextTag | None = None,
) -> dict[str, Any]:
    """Read a pinned entry in the team's default or selected batch. Use op_slug for one problem."""
    params: dict[str, int | str] = {"release": release}
    if op_slug is not None:
        params["op_slug"] = op_slug
    return _request(f"/knowledge/{entry_id}?{urlencode(params)}", batch_id=batch_id)


@server.tool()
def kb_get_release(release: int | None = None) -> dict[str, Any]:
    """Fetch a specific release manifest or the latest release for a new round."""
    return _request(
        "/releases/latest" if release is None else f"/releases/{release}/manifest"
    )


@server.tool()
def kb_submit_batch(batch: BatchInput) -> dict[str, Any]:
    """Durably submit a four-question distillation batch for review."""
    return _request(
        "/distillation-batches",
        batch.model_dump(mode="json", by_alias=True, exclude_none=True),
    )


@server.tool()
def kb_add_evidence(evidence: EvidenceInput) -> dict[str, Any]:
    """Submit an evidence summary for verification."""
    return _request(
        "/evidence", evidence.model_dump(mode="json", by_alias=True, exclude_none=True)
    )


@server.tool()
def kb_propose(proposal: ProposalInput) -> dict[str, Any]:
    """Durably submit one proposal using a stable idempotency key."""
    return _request(
        "/proposals", proposal.model_dump(mode="json", by_alias=True, exclude_none=True)
    )


@server.tool()
def kb_proposal_status(proposal_id: UUID) -> dict[str, Any]:
    """Read the review status of an authorized proposal."""
    return _request(f"/proposals/{proposal_id}")


@server.tool()
def kb_report_conflict(proposal: ProposalInput) -> dict[str, Any]:
    """Submit a conflict against an exact release and revision for review."""
    return _request(
        "/conflicts", proposal.model_dump(mode="json", by_alias=True, exclude_none=True)
    )


@server.tool()
def kb_request_promotion(proposal: ProposalInput) -> dict[str, Any]:
    """Request a promotion with evidence against an exact published revision."""
    return _request(
        "/promotion-requests",
        proposal.model_dump(mode="json", by_alias=True, exclude_none=True),
    )


@server.tool()
def kb_get_verification_tasks(profile: VerifyTaskQuery) -> dict[str, Any]:
    """List tasks whose verified scope matches this local environment."""
    query = urlencode(profile.model_dump(mode="json", exclude_none=True), doseq=True)
    return _request(f"/verification-tasks?{query}")


@server.tool()
def kb_claim_verification(
    task_id: UUID, claim: ClaimVerificationInput
) -> dict[str, Any]:
    """Acquire a bounded lease for an authorized local verification task."""
    return _request(
        f"/verification-tasks/{task_id}/claim",
        claim.model_dump(mode="json", exclude_none=True),
    )


@server.tool()
def kb_submit_verification(
    task_id: UUID, result: SubmitVerificationInput
) -> dict[str, Any]:
    """Submit a verification result and attached evidence for a current lease."""
    return _request(
        f"/verification-tasks/{task_id}/results", result.model_dump(mode="json")
    )


@server.tool()
def kb_list_families(release: int) -> dict[str, Any]:
    """List the family registry in a pinned release."""
    return _request(f"/families?{urlencode({'release': release})}")


@server.tool()
def kb_register_family(proposal: FamilyProposalInput) -> dict[str, Any]:
    """Submit a family and template for explicit maintainer review."""
    return _request(
        "/families", proposal.model_dump(mode="json", by_alias=True, exclude_none=True)
    )


if __name__ == "__main__":
    server.run(transport="stdio")
