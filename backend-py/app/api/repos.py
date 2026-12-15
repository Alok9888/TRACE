from __future__ import annotations

import re
from uuid import UUID

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from app.api.middleware import error_response, set_no_store, workspace_id_from
from app.db.pool import NotFoundError
from app.models import IndexStatus

_GITHUB_REPO_RE = re.compile(r"^(?:https://github\.com/)?([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$")


def build_repos_router(repos, indexer) -> APIRouter:
    router = APIRouter(prefix="/api/repos", tags=["repositories"])

    @router.get("")
    async def list_repos(request: Request):
        ws_id = workspace_id_from(request)
        items = await repos.list_by_user(ws_id)
        return [item.model_dump(mode="json") for item in items]

    @router.post("/analyze")
    async def analyze_repo(request: Request):
        try:
            body = await request.json()
        except Exception:
            return error_response(400, "Invalid JSON payload")
        repo_url = str((body or {}).get("repoUrl") or "").strip()
        m = _GITHUB_REPO_RE.match(repo_url)
        if not m:
            return error_response(400, "Enter a valid public GitHub repository URL")

        force = (request.query_params.get("force") or "").lower() == "true"
        ws_id = workspace_id_from(request)
        owner, name = m.group(1), m.group(2)

        decision = await indexer.prepare_analyze(ws_id, owner, name, force)
        if decision.should_start:
            indexer.analyze_and_index_async(ws_id, owner, name, decision.repo.id, force)

        status = 202 if (decision.repo.index_status == IndexStatus.INDEXING or decision.should_start) else 200
        return JSONResponse(status_code=status, content=decision.repo.to_response().model_dump(mode="json"))

    @router.get("/analyze/status")
    async def analyze_status(request: Request, response: Response):
        set_no_store(response)
        ws_id = workspace_id_from(request)
        raw_id = (request.query_params.get("repoId") or "").strip()
        if raw_id:
            try:
                rid = UUID(raw_id)
            except ValueError:
                return error_response(400, "Invalid repoId")
            try:
                st = await repos.status_by_id(rid, ws_id)
                return st.model_dump(mode="json")
            except NotFoundError:
                return error_response(404, "Repository not found")

        raw_url = (request.query_params.get("url") or "").strip()
        m = _GITHUB_REPO_RE.match(raw_url)
        if not m:
            return error_response(400, "Invalid URL")
        st = await repos.status_by_owner_name(ws_id, m.group(1), m.group(2))
        return st.model_dump(mode="json")

    @router.get("/{repo_id}")
    async def get_repo(repo_id: str, request: Request, response: Response):
        set_no_store(response)
        try:
            rid = UUID(repo_id)
        except ValueError:
            return error_response(400, "Invalid repository ID")
        try:
            repo = await repos.find_by_id_and_user(rid, workspace_id_from(request))
            return repo.to_response().model_dump(mode="json")
        except NotFoundError:
            return error_response(404, "Repository not found")

    @router.post("/{repo_id}/index")
    async def reindex_repo(repo_id: str, request: Request):
        try:
            rid = UUID(repo_id)
        except ValueError:
            return error_response(400, "Invalid repository ID")
        try:
            repo = await indexer.start_reindex(rid, workspace_id_from(request))
            return JSONResponse(status_code=202, content=repo.to_response().model_dump(mode="json"))
        except NotFoundError:
            return error_response(404, "Repository not found")
        except ValueError as exc:
            return error_response(400, str(exc))

    @router.get("/{repo_id}/status")
    async def repo_status(repo_id: str, request: Request, response: Response):
        set_no_store(response)
        try:
            rid = UUID(repo_id)
        except ValueError:
            return error_response(400, "Invalid repository ID")
        try:
            st = await repos.status_by_id(rid, workspace_id_from(request))
            return st.model_dump(mode="json")
        except NotFoundError:
            return error_response(404, "Repository not found")

    return router
