"""MCP server (Model Context Protocol, transport „Streamable HTTP“) for AI assistants such as Claude.

Endpoint: POST /s/{token}/mcp – the secret household link is the access key, just like for the app.
Only available when the household has the feature „mcp“ switched on. Answers JSON-RPC 2.0 with plain
JSON (no server-sent events, no sessions): initialize, ping, tools/list, tools/call.
"""

import json
import logging

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Space
from app.services import assistant, features

router = APIRouter(prefix="/s/{token}")
log = logging.getLogger("mampfplan.mcp")

SUPPORTED_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
MAX_BODY = 256 * 1024
SERVER_INFO = {"name": "mampfplan", "title": "Mampfplan", "version": "1.0"}

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = -32700, -32600, -32601, -32602, -32603


def _error(msg_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _result(msg_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _tool_list(space: Space) -> list[dict]:
    return [
        {
            "name": t.name,
            "title": t.title,
            "description": t.description,
            "inputSchema": t.input_schema,
            "annotations": {"title": t.title, "readOnlyHint": t.read_only, "destructiveHint": t.destructive, "openWorldHint": False},
        }
        for t in assistant.tools_for(space)
    ]


def _call_tool(db, space: Space, params: dict) -> dict:
    name = params.get("name")
    args = params.get("arguments") or {}
    tool = assistant.TOOLS_BY_NAME.get(name)
    if tool is None or tool not in assistant.tools_for(space):
        raise ValueError(f"unknown tool: {name}")
    if not isinstance(args, dict):
        raise TypeError("arguments must be an object")
    try:
        data = tool.run(db, space, args)
    except assistant.ToolError as exc:
        db.rollback()
        return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
    except (TypeError, KeyError, ValueError) as exc:  # unexpected argument shapes
        db.rollback()
        return {"content": [{"type": "text", "text": f"invalid arguments: {exc}"}], "isError": True}
    text = json.dumps(data, ensure_ascii=False, default=str)
    return {"content": [{"type": "text", "text": text}], "structuredContent": data, "isError": False}


def _handle(token: str, message) -> dict | None:
    """One JSON-RPC message → response (None for notifications)."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return _error(message.get("id") if isinstance(message, dict) else None, INVALID_REQUEST, "invalid JSON-RPC request")
    method, msg_id, params = message["method"], message.get("id"), message.get("params") or {}
    log.info("MCP %s %s", method, params.get("name", "") if isinstance(params, dict) else "")
    if "id" not in message:
        return None  # notification (e.g. notifications/initialized): nothing to answer
    if not isinstance(params, dict):
        return _error(msg_id, INVALID_PARAMS, "params must be an object")
    with SessionLocal() as db:
        space = db.scalars(select(Space).where(Space.token == token)).first()
        if space is None or not features.has(space, features.MCP):
            return _error(msg_id, INVALID_REQUEST, "not available")
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]
            return _result(msg_id, {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
                "instructions": assistant.instructions(db, space),
            })  # fmt: skip
        if method == "ping":
            return _result(msg_id, {})
        if method == "tools/list":
            return _result(msg_id, {"tools": _tool_list(space)})
        if method == "tools/call":
            try:
                return _result(msg_id, _call_tool(db, space, params))
            except (ValueError, TypeError) as exc:
                return _error(msg_id, INVALID_PARAMS, str(exc))
            except Exception:
                log.exception("MCP tool %s failed", params.get("name"))
                db.rollback()
                return _error(msg_id, INTERNAL_ERROR, "internal error")
        if method in ("resources/list", "prompts/list"):
            return _result(msg_id, {method.split("/")[0]: []})
        return _error(msg_id, METHOD_NOT_FOUND, f"method not found: {method}")


def _available(token: str) -> bool:
    with SessionLocal() as db:
        space = db.scalars(select(Space).where(Space.token == token)).first()
        return space is not None and features.has(space, features.MCP)


async def _read_limited(request: Request) -> bytes | None:
    """Request body up to MAX_BODY; None if larger. Stops reading early instead of buffering everything."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY:
        return None
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/mcp", include_in_schema=False)
@router.post("/mcp/", include_in_schema=False)
async def mcp_endpoint(token: str, request: Request):
    if not await run_in_threadpool(_available, token):
        log.info("MCP request for a household without the MCP feature (or unknown link)")
        return JSONResponse({"error": "not found"}, status_code=404)
    body = await _read_limited(request)
    if body is None:
        return JSONResponse(_error(None, INVALID_REQUEST, "request too large"), status_code=413)
    try:
        payload = json.loads(body)
    except ValueError:
        return JSONResponse(_error(None, PARSE_ERROR, "parse error"), status_code=400)
    if isinstance(payload, list):  # batch (protocol 2025-03-26)
        if not payload or len(payload) > 20:
            return JSONResponse(_error(None, INVALID_REQUEST, "invalid batch"), status_code=400)
        answers = [a for a in [await run_in_threadpool(_handle, token, m) for m in payload] if a is not None]
        return JSONResponse(answers) if answers else Response(status_code=202)
    answer = await run_in_threadpool(_handle, token, payload)
    if answer is None:
        return Response(status_code=202)
    return JSONResponse(answer)


@router.get("/mcp", include_in_schema=False)
@router.get("/mcp/", include_in_schema=False)
async def mcp_no_stream(token: str):
    """No server-initiated messages: no SSE stream (405 is allowed by the specification).

    The body explains the page to people who open the connector URL in a browser."""
    if not await run_in_threadpool(_available, token):
        return JSONResponse({"error": "not found"}, status_code=404)
    text = (
        "Mampfplan MCP server is active.\n"
        "This address is meant for an AI assistant, not for the browser: in Claude, open\n"
        "Settings -> Connectors -> Add custom connector and paste this URL (no OAuth).\n"
    )
    return Response(text, status_code=405, headers={"Allow": "POST"}, media_type="text/plain")
