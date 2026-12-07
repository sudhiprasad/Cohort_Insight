import re
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request, Response

from app import documents
from app.models import IDENTIFIER, DocumentPage, DocumentView, PatchDocument, Status, SubmitDocument, public
from app.storage import ApiError, Store, not_found

router = APIRouter()


def current_user(x_user_id: Annotated[str | None, Header()] = None) -> str:
    if not x_user_id or not re.fullmatch(IDENTIFIER, x_user_id):
        raise ApiError(401, "identity_required", "A valid X-User-Id is required.")
    return x_user_id


def store_for(request: Request) -> Store:
    return request.app.state.store


User = Annotated[str, Depends(current_user)]
Storage = Annotated[Store, Depends(store_for)]


def expected_version(if_match: Annotated[str | None, Header()] = None) -> int | None:
    if if_match is None:
        return None
    if not re.fullmatch(r'"[1-9][0-9]{0,17}"|[1-9][0-9]{0,17}', if_match):
        raise ApiError(400, "invalid_precondition", 'If-Match must contain one positive content version, e.g. "1".')
    return int(if_match.strip('"'))


@router.post("/documents", status_code=201)
async def create(body: SubmitDocument, user: User, store: Storage, response: Response) -> DocumentView:
    if user != body.user_id:
        raise ApiError(403, "identity_mismatch", "Body user_id must match X-User-Id.")
    doc, response.status_code = await documents.submit(store, body)
    response.headers["Location"] = f"/documents/{doc['_id']}"
    return public(doc)


@router.get("/documents/by-ref/{client_doc_ref}")
async def by_ref(client_doc_ref: str, user: User, store: Storage) -> DocumentView:
    doc = await store.docs.find_one({"client_doc_ref": client_doc_ref, "user_id": user})
    if not doc:
        raise not_found()
    return public(doc)


@router.get("/documents/{document_id}")
async def get(document_id: str, user: User, store: Storage) -> DocumentView:
    return public(await documents.get_document(store, user, document_id))


@router.patch("/documents/{document_id}", status_code=202)
async def update(document_id: str, body: PatchDocument, user: User, store: Storage, response: Response,
                 version: Annotated[int | None, Depends(expected_version)]) -> DocumentView:
    doc, response.status_code = await documents.patch(store, user, document_id, body.content, version)
    return public(doc)


@router.post("/documents/{document_id}/retry", status_code=202)
async def retry_stage(document_id: str, user: User, store: Storage) -> DocumentView:
    return public(await documents.retry(store, user, document_id))


@router.get("/users/{user_id}/documents")
@router.get("/documents")
async def list_user(user: User, store: Storage, user_id: str | None = None,
                    page: Annotated[int, Query(ge=1, le=1_000_000)] = 1,
                    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
                    status: Status | None = None) -> DocumentPage:
    if user_id is not None and user_id != user:
        raise not_found()
    criteria = {"user_id": user}
    if status:
        criteria["status"] = status.value
    cursor = store.docs.find(criteria, {"content": 0, "summary": 0}).sort([("created_at", -1), ("_id", -1)])
    items = [public(doc) async for doc in cursor.skip((page - 1) * page_size).limit(page_size)]
    return DocumentPage(page=page, page_size=page_size, items=items)
