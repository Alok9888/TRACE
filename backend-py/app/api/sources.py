from __future__ import annotations

from fastapi import APIRouter, File, Request, UploadFile
from fastapi.responses import JSONResponse

from app.api.middleware import error_response, workspace_id_from
from app.models import IndexStatus


def build_sources_router(ingestor) -> APIRouter:
    router = APIRouter(tags=["sources"])

    async def _handle_upload(request: Request, file: UploadFile | None = File(default=None)):
        if file is None:
            return error_response(400, "Please select a non-empty file to upload.")
        ws_id = workspace_id_from(request)
        try:
            source = await ingestor.ingest(ws_id, file)
        except ValueError as exc:
            msg = str(exc)
            code = 413 if "size limit" in msg.lower() else 400
            return error_response(code, msg)
        status = 200 if source.index_status == IndexStatus.READY else 202
        return JSONResponse(status_code=status, content=source.to_response().model_dump(mode="json"))

    router.add_api_route("/api/sources/upload", _handle_upload, methods=["POST"])
    router.add_api_route("/api/sources/pdf", _handle_upload, methods=["POST"])
    router.add_api_route("/api/repos/pdf", _handle_upload, methods=["POST"])
    return router
