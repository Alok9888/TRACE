from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

ANONYMOUS_WORKSPACE_ID = UUID("00000000-0000-0000-0000-000000000001")


class SourceType(StrEnum):
    GITHUB_REPO = "GITHUB_REPO"
    PDF = "PDF"
    NOTEBOOK = "NOTEBOOK"
    IAC = "IAC"
    EPUB = "EPUB"

    @classmethod
    def effective(cls, raw: str | SourceType | None) -> SourceType:
        if not raw:
            return cls.GITHUB_REPO
        try:
            return cls(str(raw))
        except ValueError:
            return cls.GITHUB_REPO


class IndexStatus(StrEnum):
    PENDING = "PENDING"
    INDEXING = "INDEXING"
    READY = "READY"
    FAILED = "FAILED"


class MessageRole(StrEnum):
    USER = "USER"
    ASSISTANT = "ASSISTANT"


class CamelModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, from_attributes=True)


# --- Domain records (DB rows) ---


@dataclass
class Repository:
    id: UUID
    user_id: UUID
    source_type: SourceType
    github_repo_id: int
    owner: str
    name: str
    full_name: str
    is_private: bool = False
    default_branch: str = "main"
    language: str | None = None
    html_url: str | None = None
    description: str | None = None
    index_status: IndexStatus = IndexStatus.PENDING
    indexed_at: datetime | None = None
    chunk_count: int = 0
    files_total: int = 0
    files_processed: int = 0
    chunks_total: int = 0
    chunks_processed: int = 0
    indexing_stage: str | None = None
    indexing_detail: str | None = None
    error_message: str | None = None
    tree_sha: str | None = None
    indexed_files_json: str | None = None
    file_name: str | None = None
    file_size_bytes: int | None = None
    page_count: int | None = None
    storage_key: str | None = None
    source_metadata_json: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def to_response(self) -> RepositoryResponse:
        return RepositoryResponse(
            id=self.id,
            githubRepoId=self.github_repo_id,
            owner=self.owner,
            name=self.name,
            fullName=self.full_name,
            isPrivate=self.is_private,
            defaultBranch=self.default_branch,
            language=self.language,
            htmlUrl=self.html_url,
            description=self.description,
            indexStatus=self.index_status,
            indexedAt=self.indexed_at,
            chunkCount=self.chunk_count,
            filesTotal=self.files_total,
            filesProcessed=self.files_processed,
            errorMessage=self.error_message,
            sourceType=SourceType.effective(self.source_type),
            fileName=self.file_name,
            fileSizeBytes=self.file_size_bytes,
            pageCount=self.page_count,
        )


@dataclass
class McpAPIKey:
    id: UUID
    workspace_id: UUID
    key_hash: str
    key_prefix: str
    key_last4: str
    label: str | None = None
    revoked: bool = False
    created_at: datetime | None = None
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None

    def masked_preview(self) -> str:
        return f"{self.key_prefix}••••••••••••{self.key_last4}"


@dataclass
class VectorChunk:
    id: UUID
    content: str
    metadata: dict[str, Any]
    embedding: list[float] = field(default_factory=list)


@dataclass
class SearchHit:
    content: str
    score: float
    source_id: str
    metadata: dict[str, Any]
    citation: Citation


# --- HTTP API DTOs (1:1 contract with client/lib/api.ts) ---


class RepositoryResponse(CamelModel):
    id: UUID
    githubRepoId: int
    owner: str
    name: str
    fullName: str
    isPrivate: bool
    defaultBranch: str
    language: str | None = None
    htmlUrl: str | None = None
    description: str | None = None
    indexStatus: IndexStatus
    indexedAt: datetime | None = None
    chunkCount: int
    filesTotal: int
    filesProcessed: int
    errorMessage: str | None = None
    sourceType: SourceType
    fileName: str | None = None
    fileSizeBytes: int | None = None
    pageCount: int | None = None


class IndexStatusResponse(CamelModel):
    repositoryId: UUID | None = None
    indexStatus: IndexStatus
    filesTotal: int = 0
    filesProcessed: int = 0
    chunkCount: int = 0
    chunksTotal: int = 0
    chunksProcessed: int = 0
    indexingStage: str | None = None
    indexingDetail: str | None = None
    indexedAt: datetime | None = None
    errorMessage: str | None = None


class AnalyzeRepoRequest(CamelModel):
    repoUrl: str = ""


class CreateChatSessionRequest(CamelModel):
    repositoryId: UUID | None = None
    title: str | None = None


class ChatSessionResponse(CamelModel):
    id: UUID
    repositoryId: UUID
    title: str
    createdAt: datetime


class Citation(CamelModel):
    filePath: str
    startLine: int | None = None
    endLine: int | None = None
    language: str | None = None
    sourceType: str | None = None
    pageNumber: int | None = None
    sectionHeading: str | None = None
    chunkIndex: int | None = None


class ChatMessageRequest(CamelModel):
    sessionId: UUID | None = None
    content: str = ""
    temperature: float | None = None
    maxTokens: int | None = None
    topK: int | None = None
    similarityThreshold: float | None = None
    systemPrompt: str | None = None


class ChatMessageResponse(CamelModel):
    id: UUID
    role: MessageRole
    content: str
    citations: list[Citation] = Field(default_factory=list)
    createdAt: datetime


class McpKeyStatusResponse(CamelModel):
    hasActiveKey: bool
    id: UUID | None = None
    maskedKey: str | None = None
    keyPrefix: str | None = None
    keyLast4: str | None = None
    label: str | None = None
    createdAt: datetime | None = None
    lastUsedAt: datetime | None = None
    mcpEndpointPath: str = "/api/mcp"


class McpKeyGeneratedResponse(CamelModel):
    id: UUID
    apiKey: str
    maskedKey: str
    keyPrefix: str
    keyLast4: str
    label: str | None = None
    createdAt: datetime
    mcpEndpointPath: str = "/api/mcp"
