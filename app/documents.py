from collections.abc import Awaitable, Callable
from datetime import datetime

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.models import Outputs, Stage, Status, SubmitDocument, digest, now
from app.storage import CAPACITY, ApiError, Store, full, not_found


def generation(content: str, version: int, content_hash: str, outputs: Outputs | None, at: datetime) -> dict:
    state = Stage(state="cached", finished_at=at) if outputs else Stage()
    fields = {
        "content": content, "content_version": version, "content_hash": content_hash,
        "status": "completed" if outputs else "queued", "updated_at": at,
        "stages": {s: state.model_dump() for s in ("processing", "enriching")},
        "summary": None, "failure": None, "lease_token": None, "lease_until": at,
    }
    if outputs:
        fields["result"] = {
            **outputs.model_dump(), "content_version": version, "content_hash": content_hash, "completed_at": at,
        }
    return fields


async def admit(store: Store, user: str, write: Callable[[int, str], Awaitable[dict | None]]) -> dict | None:
    token = await store.reserve(user)
    retained = False
    try:
        for slot in range(CAPACITY):
            try:
                doc = await write(slot, token)
            except DuplicateKeyError as exc:
                if (exc.details or {}).get("keyPattern") != {"user_id": 1, "slot": 1}:
                    raise
                continue
            retained = doc is not None
            return doc
        raise full()
    finally:
        if not retained:
            await store.release(user, token)


async def repeat_ref(store: Store, body: SubmitDocument, content_hash: str) -> dict | None:
    if body.client_doc_ref is None:
        return None
    found = await store.docs.find_one({"client_doc_ref": body.client_doc_ref})
    if not found:
        return None
    if found["user_id"] != body.user_id:
        raise ApiError(409, "ref_conflict", "External reference unavailable.")
    if found["content_hash"] != content_hash:
        raise ApiError(409, "ref_conflict", f"Use PATCH /documents/{found['_id']} to change content.")
    return found


async def submit(store: Store, body: SubmitDocument) -> tuple[dict, int]:
    h = digest(body.content)
    existing = await repeat_ref(store, body, h)
    if existing:
        return existing, 200
    outputs = await store.cached(h)
    at = now()
    doc = {
        "_id": ObjectId(), "user_id": body.user_id, "title": body.title, "created_at": at,
        "result": None, **generation(body.content, 1, h, outputs, at),
    }
    if body.client_doc_ref is not None:
        doc["client_doc_ref"] = body.client_doc_ref

    async def insert_slot(slot: int, token: str) -> dict:
        record = {**doc, "slot": slot, "admission": token}
        await store.docs.insert_one(record)
        return record

    try:
        if outputs:
            await store.docs.insert_one(doc)
        else:
            admitted = await admit(store, body.user_id, insert_slot)
            assert admitted is not None  # insert_slot returns a record or raises
            doc = admitted
    except (DuplicateKeyError, ApiError):
        existing = await repeat_ref(store, body, h)
        if existing:
            return existing, 200
        raise
    return doc, 201


def owned(user: str, document_id: str) -> dict:
    if not ObjectId.is_valid(document_id):
        raise not_found()
    return {"_id": ObjectId(document_id), "user_id": user}


async def get_document(store: Store, user: str, document_id: str) -> dict:
    doc = await store.docs.find_one(owned(user, document_id))
    if not doc:
        raise not_found()
    return doc


async def patch(store: Store, user: str, document_id: str, content: str, expected: int | None) -> tuple[dict, int]:
    h = digest(content)
    while True:
        old = await get_document(store, user, document_id)
        version = old["content_version"]
        if expected is not None and version != expected:
            raise ApiError(412, "version_mismatch", "Content version no longer matches If-Match.")
        if old["content_hash"] == h:
            return old, 200
        outputs = await store.cached(h)
        fields = generation(content, version + 1, h, outputs, now())
        # A completion or retry may change admission without changing content_version.
        criteria = {**owned(user, document_id), "content_version": version, "admission": old.get("admission")}

        async def change(slot: int, token: str) -> dict | None:
            return await store.docs.find_one_and_update(criteria, {"$set": {**fields, "slot": slot, "admission": token}},
                                                        return_document=ReturnDocument.AFTER)

        if outputs:
            doc = await store.docs.find_one_and_update(criteria, {"$set": fields, "$unset": {"slot": "", "admission": ""}},
                                                       return_document=ReturnDocument.AFTER)
            if doc and "admission" in old:
                await store.release(user, old["admission"])
        elif "admission" in old:
            doc = await change(old["slot"], old["admission"])
        else:
            doc = await admit(store, user, change)
        if doc:
            return doc, 200 if outputs else 202


async def retry(store: Store, user: str, document_id: str) -> dict:
    old = await get_document(store, user, document_id)
    if old["status"] != Status.failed:
        raise ApiError(409, "not_failed", "Only failed documents can be retried.")
    stage = old["failure"]["stage"]

    async def resume(slot: int, token: str) -> dict | None:
        at = now()
        return await store.docs.find_one_and_update(
            {**owned(user, document_id), "content_version": old["content_version"], "status": "failed",
             "failure": old["failure"]},
            {"$set": {"slot": slot, "admission": token, "updated_at": at, "lease_until": at,
                      "failure": None, "status": "queued" if stage == "processing" else "enriching",
                      f"stages.{stage}.state": "pending", f"stages.{stage}.finished_at": None}},
            return_document=ReturnDocument.AFTER,
        )

    doc = await admit(store, user, resume)
    if not doc:
        raise ApiError(409, "state_changed", "Document changed before retry; poll its current status.")
    return doc
