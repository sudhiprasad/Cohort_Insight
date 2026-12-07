import hashlib
import re
from datetime import datetime, timezone
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

IDENTIFIER = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"
Identifier = Annotated[str, StringConstraints(pattern=IDENTIFIER, max_length=128)]


class PatchDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: str = Field(min_length=1, max_length=200_000)

    @field_validator("content")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("content must contain non-whitespace characters")
        return value


class SubmitDocument(PatchDocument):
    user_id: Identifier
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
    client_doc_ref: Identifier | None = None


class Status(StrEnum):
    queued = "queued"
    processing = "processing"
    enriching = "enriching"
    completed = "completed"
    failed = "failed"


StageName = Literal["processing", "enriching"]


class Stage(BaseModel):
    state: Literal["pending", "running", "succeeded", "failed", "cached"] = "pending"
    attempts: int = 0
    started_at: datetime | None = None
    finished_at: datetime | None = None


class Stages(BaseModel):
    processing: Stage
    enriching: Stage


class Failure(BaseModel):
    stage: StageName
    error: str
    at: datetime


class Outputs(BaseModel):
    summary: str
    tags: list[str]


class Result(Outputs):
    content_version: int
    content_hash: str
    completed_at: datetime


class DocumentView(BaseModel):
    document_id: str
    user_id: str
    title: str
    client_doc_ref: str | None = None
    content_version: int
    content_hash: str
    status: Status
    stages: Stages
    failure: Failure | None
    result: Result | None
    is_current: bool
    created_at: datetime
    updated_at: datetime


class DocumentPage(BaseModel):
    page: int
    page_size: int
    items: list[DocumentView]


def now() -> datetime:
    return datetime.now(timezone.utc)


def digest(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def mock_summary(content: str) -> str:
    return " ".join(content.split()[:40])


def mock_tags(summary: str) -> list[str]:
    words = re.findall(r"[^\W_]+", summary.casefold())
    return list(dict.fromkeys(word for word in words if len(word) >= 3))[:5]


def public(doc: dict) -> DocumentView:
    result = doc.get("result")
    return DocumentView.model_validate({
        **doc,
        "document_id": str(doc["_id"]),
        "is_current": result is not None and result["content_version"] == doc["content_version"],
    })
