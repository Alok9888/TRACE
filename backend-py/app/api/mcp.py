from __future__ import annotations

from uuid import uuid4

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from app.api.middleware import error_response, set_no_store, workspace_id_from
from app.services.mcp_service import PROTOCOL_VERSION, SERVER_NAME, UnauthorizedMCPError


def build_mcp_router(auth, server) -> APIRouter:
    router = APIRouter(tags=["mcp"])

    @router.get("/api/mcp/keys")
    async def key_status(request: Request, response: Response):
        set_no_store(response)
        status = await auth.get_status(workspace_id_from(request))
        return status.model_dump(mode="json")

    @router.post("/api/mcp/keys")
    async def generate_key(request: Request):
        label = ""
        try:
            body = await request.json()
            if isinstance(body, dict) and isinstance(body.get("label"), str):
                label = body["label"]
        except Exception:
            pass
        generated = await auth.generate_or_regenerate(workspace_id_from(request), label)
        resp = JSONResponse(status_code=201, content=generated.model_dump(mode="json"))
        set_no_store(resp)
        return resp

    @router.delete("/api/mcp/keys")
    async def revoke_key(request: Request):
        await auth.revoke_all(workspace_id_from(request))
        resp = Response(status_code=204)
        set_no_store(resp)
        return resp

    async def handle_post(request: Request):
        try:
            ws_id = await auth.authenticate(
                request.headers.get("authorization", ""),
                request.headers.get("x-api-key", ""),
            )
        except UnauthorizedMCPError as exc:
            return error_response(401, str(exc))

        try:
            payload = await request.json()
        except Exception:
            return JSONResponse(
                status_code=200,
                content={"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error: invalid JSON"}},
                headers={"Cache-Control": "no-store"},
            )

        result, is_notification = await server.handle_jsonrpc(ws_id, payload)
        if is_notification:
            return Response(status_code=202, headers={"Cache-Control": "no-store"})

        session_id = (request.headers.get("mcp-session-id") or "").strip() or str(uuid4())
        return JSONResponse(
            status_code=200,
            content=result,
            headers={"Cache-Control": "no-store", "Mcp-Session-Id": session_id},
        )

    async def handle_get(request: Request):
        try:
            await auth.authenticate(
                request.headers.get("authorization", ""),
                request.headers.get("x-api-key", ""),
            )
        except UnauthorizedMCPError as exc:
            return error_response(401, str(exc))
        return JSONResponse(
            status_code=405,
            content={
                "server": SERVER_NAME,
                "protocolVersion": PROTOCOL_VERSION,
                "message": "Send JSON-RPC 2.0 requests via HTTP POST to this MCP endpoint.",
            },
        )

    async def handle_delete(request: Request):
        try:
            await auth.authenticate(
                request.headers.get("authorization", ""),
                request.headers.get("x-api-key", ""),
            )
        except UnauthorizedMCPError as exc:
            return error_response(401, str(exc))
        return Response(status_code=204)

    for base in ("/api/mcp", "/mcp"):
        router.add_api_route(base, handle_post, methods=["POST"])
        router.add_api_route(base, handle_get, methods=["GET"])
        router.add_api_route(base, handle_delete, methods=["DELETE"])

    return router
