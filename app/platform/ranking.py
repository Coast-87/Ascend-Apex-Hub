"""Read-only leaderboard MCP client."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any

import httpx

DEFAULT_BOARD_MCP_URL = "https://ict.nerv-base.com/api/mcp"
DEFAULT_BOARD_MCP_TIMEOUT = 8.0


@dataclass(slots=True)
class BoardSyncResult:
    """Structured outcome for a read-only leaderboard MCP tool call."""

    ok: bool
    tool: str
    data: Any = None
    raw_text: str | None = None
    error: str | None = None
    status_code: int | None = None


def _parse_mcp_http_response(
    tool_name: str,
    response: httpx.Response,
) -> BoardSyncResult:
    """Parse Streamable HTTP MCP JSON or SSE JSON-RPC 2.0 response safely."""
    status_code = response.status_code
    if status_code >= 400:
        return BoardSyncResult(
            ok=False,
            tool=tool_name,
            error=f"HTTP {status_code}: {response.text[:300]}",
            status_code=status_code,
        )

    content_type = response.headers.get("content-type", "").lower()
    rpc_payload: dict[str, Any] | None = None

    try:
        if "text/event-stream" in content_type:
            for raw_line in response.text.splitlines():
                line = raw_line.strip()
                if not line.startswith("data:"):
                    continue
                data_str = line[len("data:") :].strip()
                if not data_str or data_str == "[DONE]":
                    continue
                parsed = json.loads(data_str)
                if isinstance(parsed, dict) and (
                    "result" in parsed or "error" in parsed
                ):
                    rpc_payload = parsed
                    break
        else:
            parsed = response.json()
            if isinstance(parsed, dict):
                rpc_payload = parsed
    except Exception as exc:
        return BoardSyncResult(
            ok=False,
            tool=tool_name,
            error=f"Failed to parse MCP response: {exc}",
            raw_text=response.text[:1000],
            status_code=status_code,
        )

    if rpc_payload is None:
        return BoardSyncResult(
            ok=False,
            tool=tool_name,
            error="Empty or unrecognized JSON-RPC payload from MCP endpoint",
            raw_text=response.text[:1000],
            status_code=status_code,
        )

    if "error" in rpc_payload and rpc_payload["error"] is not None:
        err = rpc_payload["error"]
        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
        return BoardSyncResult(
            ok=False,
            tool=tool_name,
            error=f"MCP JSON-RPC error: {msg}",
            status_code=status_code,
        )

    result = rpc_payload.get("result")
    if not isinstance(result, dict):
        return BoardSyncResult(
            ok=True,
            tool=tool_name,
            data=result,
            status_code=status_code,
        )

    raw_text: str | None = None
    content = result.get("content")
    if isinstance(content, list):
        text_parts = [
            item.get("text", "")
            for item in content
            if isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        ]
        if text_parts:
            raw_text = "\n".join(text_parts)

    if result.get("isError"):
        return BoardSyncResult(
            ok=False,
            tool=tool_name,
            raw_text=raw_text,
            error=raw_text or "MCP tool returned isError=true",
            status_code=status_code,
        )

    if "structuredContent" in result and result["structuredContent"] is not None:
        return BoardSyncResult(
            ok=True,
            tool=tool_name,
            data=result["structuredContent"],
            raw_text=raw_text,
            status_code=status_code,
        )

    data: Any = result
    if raw_text is not None:
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError:
            data = raw_text

    return BoardSyncResult(
        ok=True,
        tool=tool_name,
        data=data,
        raw_text=raw_text,
        status_code=status_code,
    )


class BoardMcpClient:
    """Read-only Streamable HTTP JSON-RPC 2.0 client for the contest leaderboard MCP."""

    def __init__(
        self,
        url: str | None = None,
        team_name: str | None = None,
        timeout: float = DEFAULT_BOARD_MCP_TIMEOUT,
    ) -> None:
        env_url = os.getenv("APEX_BOARD_MCP_URL", DEFAULT_BOARD_MCP_URL)
        self.url = (
            url if url is not None else env_url
        ).strip() or DEFAULT_BOARD_MCP_URL
        env_team = os.getenv("APEX_BOARD_TEAM_NAME")
        self.team_name = (
            team_name
            if team_name is not None
            else (env_team.strip() if env_team else None)
        )
        self.timeout = float(timeout)
        self._request_id = 0

    def _build_rpc_request(
        self, tool_name: str, arguments: dict[str, Any]
    ) -> tuple[dict[str, str], dict[str, Any]]:
        self._request_id += 1
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        body = {
            "jsonrpc": "2.0",
            "id": self._request_id,
            "method": "tools/call",
            "params": {
                "name": tool_name,
                "arguments": arguments,
            },
        }
        return headers, body

    def call_tool(
        self, tool_name: str, arguments: dict[str, Any] | None = None
    ) -> BoardSyncResult:
        """Synchronously invoke a read-only MCP tool; never raises network exceptions."""
        headers, body = self._build_rpc_request(tool_name, arguments or {})
        try:
            with httpx.Client(timeout=self.timeout) as client:
                response = client.post(self.url, headers=headers, json=body)
            return _parse_mcp_http_response(tool_name, response)
        except Exception as exc:
            return BoardSyncResult(
                ok=False,
                tool=tool_name,
                error=f"Board MCP request failed: {exc}",
            )

    async def acall_tool(
        self, tool_name: str, arguments: dict[str, Any] | None = None
    ) -> BoardSyncResult:
        """Asynchronously invoke a read-only MCP tool; never raises network exceptions."""
        headers, body = self._build_rpc_request(tool_name, arguments or {})
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(self.url, headers=headers, json=body)
            return _parse_mcp_http_response(tool_name, response)
        except Exception as exc:
            return BoardSyncResult(
                ok=False,
                tool=tool_name,
                error=f"Board MCP request failed: {exc}",
            )

    @staticmethod
    def _compact_args(kwargs: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in kwargs.items() if v is not None}

    def list_boards(self, **extra: Any) -> BoardSyncResult:
        return self.call_tool("ict_list_boards", self._compact_args(extra))

    async def alist_boards(self, **extra: Any) -> BoardSyncResult:
        return await self.acall_tool("ict_list_boards", self._compact_args(extra))

    def get_team(
        self,
        team_name: str | None = None,
        *,
        board_id: str | None = None,
        **extra: Any,
    ) -> BoardSyncResult:
        resolved_team = team_name if team_name is not None else self.team_name
        if not resolved_team:
            return BoardSyncResult(
                ok=False,
                tool="ict_get_team",
                error="team_name is required (pass explicitly or set APEX_BOARD_TEAM_NAME)",
            )
        args = self._compact_args({"team": resolved_team, **extra})
        return self.call_tool("ict_get_team", args)

    async def aget_team(
        self,
        team_name: str | None = None,
        *,
        board_id: str | None = None,
        **extra: Any,
    ) -> BoardSyncResult:
        resolved_team = team_name if team_name is not None else self.team_name
        if not resolved_team:
            return BoardSyncResult(
                ok=False,
                tool="ict_get_team",
                error="team_name is required (pass explicitly or set APEX_BOARD_TEAM_NAME)",
            )
        args = self._compact_args({"team": resolved_team, **extra})
        return await self.acall_tool("ict_get_team", args)

    def analyze_cutoff(
        self,
        *,
        board_id: str | None = None,
        rank: int | None = None,
        team: str | None = None,
        **extra: Any,
    ) -> BoardSyncResult:
        args = self._compact_args(
            {"boardId": board_id, "rank": rank, "team": team, **extra}
        )
        return self.call_tool("ict_analyze_cutoff", args)
