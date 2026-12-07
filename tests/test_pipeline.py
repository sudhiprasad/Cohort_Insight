import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.models import digest, now
from app.worker import claim, finish, run_one

pytestmark = pytest.mark.integration


async def post(client, content="cohort baseline", *, user="alice", ref=None):
    return await client.post("/documents", headers={"X-User-Id": user}, json={
        "user_id": user, "title": "Cohort", "content": content, "client_doc_ref": ref,
    })


async def test_crosswalk_retries_out_of_order_and_ownership(system):
    client, store = system
    a, b = await asyncio.gather(post(client, ref="partner1"), post(client, ref="partner1"))
    assert sorted([a.status_code, b.status_code]) == [200, 201]
    path = a.headers["location"]
    assert path == b.headers["location"]
    assert (await client.patch(path, json={"content": "replacement"})).status_code == 202
    assert (await post(client, ref="partner1")).status_code == 409  # delayed original
    assert (await post(client, "replacement", ref="partner1")).status_code == 200
    lookup = "/documents/by-ref/partner1"
    assert (await client.get(lookup)).json()["content_version"] == 2
    other = {"X-User-Id": "bob"}
    for location in (path, lookup, "/users/alice/documents"):
        assert (await client.get(location, headers=other)).status_code == 404
    assert (await client.patch(path, headers=other, json={"content": "hidden"})).status_code == 404
    assert (await client.post(path + "/retry", headers=other)).status_code == 404
    foreign = await post(client, user="bob", ref="partner1")
    assert foreign.status_code == 409 and a.json()["document_id"] not in foreign.text
    assert await store.docs.count_documents({}) == 1
    plan = await store.docs.find({"client_doc_ref": "partner1", "user_id": "alice"}).explain()
    assert "external_ref" in str(plan["queryPlanner"]["winningPlan"])


async def test_old_worker_cannot_publish_or_release_replacement(system):
    client, store = system
    path = (await post(client, "alpha result")).headers["location"]
    assert await run_one(store) and await run_one(store)
    original = (await client.get(path)).json()["result"]
    await client.patch(path, json={"content": "beta result"})
    assert await run_one(store)
    late = await claim(store, "enriching")
    response = await client.patch(path, json={"content": "gamma result"})
    assert response.status_code == 202
    stale = response.json()
    assert stale["content_version"] == 3 and not stale["is_current"] and stale["result"] == original
    assert not await finish(store, late, failed=False)
    assert not await finish(store, late, failed=True)
    assert await store.redis.zcard(store.active_key("alice")) == 1
    assert await run_one(store)
    assert (await client.get(path)).json()["result"] == original
    assert await run_one(store)
    current = (await client.get(path)).json()
    assert current["is_current"] and current["result"]["content_version"] == 3
    assert current["result"]["content_hash"] == digest("gamma result")
    assert current["result"]["summary"] == "gamma result" and current["result"]["tags"] == ["gamma", "result"]
    hit = await client.patch(path, json={"content": "alpha result"})
    assert hit.status_code == 200 and hit.json()["status"] == "completed"
    assert hit.json()["result"]["tags"] == original["tags"] and hit.json()["result"]["content_version"] == 4
    cached = await post(client, "gamma result", user="bob")
    assert cached.status_code == 201 and cached.json()["is_current"]
    assert cached.json()["document_id"] != current["document_id"] and cached.json()["content_version"] == 1


@pytest.mark.parametrize("failed_stage", ["processing", "enriching"])
async def test_resume_only_failed_stage(system, failed_stage):
    client, store = system
    path = (await post(client)).headers["location"]
    if failed_stage == "enriching":
        assert await run_one(store)
    job = await claim(store, failed_stage)
    assert await finish(store, job, failed=True)
    failed = (await client.get(path)).json()
    assert failed["failure"]["stage"] == failed_stage and failed["status"] == "failed"
    assert await store.redis.zcard(store.active_key("alice")) == 0
    assert (await client.post(path + "/retry")).status_code == 202
    assert (await client.post(path + "/retry")).status_code == 409
    while await run_one(store):
        pass
    done = (await client.get(path)).json()
    assert done["is_current"] and done["stages"][failed_stage]["attempts"] == 2
    other_stage = "enriching" if failed_stage == "processing" else "processing"
    assert done["stages"][other_stage]["attempts"] == 1


async def test_expired_lease_is_fenced(system):
    client, store = system
    await post(client)
    claims = await asyncio.gather(claim(store, "processing"), claim(store, "processing"))
    assert sum(job is not None for job in claims) == 1
    old = next(job for job in claims if job)
    await store.docs.update_one({"_id": old["_id"]}, {"$set": {"lease_until": now() - timedelta(seconds=1)}})
    replacement = await claim(store, "processing")
    assert not await finish(store, old, failed=True)
    assert await finish(store, replacement, failed=False)
    assert await run_one(store)


async def test_racing_patches_and_preconditions(system):
    client, _ = system
    path = (await post(client)).headers["location"]
    results = await asyncio.gather(*(client.patch(path, json={"content": text}, headers={"If-Match": '"1"'})
                                     for text in ["first update", "second update"]))
    assert sorted(r.status_code for r in results) == [202, 412]
    assert (await client.get(path)).json()["content_version"] == 2
    assert (await client.patch(path, json={"content": "other"}, headers={"If-Match": "*"})).status_code == 400


async def test_limit_covers_both_stages_and_list_is_scoped(system):
    client, store = system
    first = await post(client, "first")
    assert await run_one(store)  # enriching
    second = await post(client, "second")
    await claim(store, "processing")
    third = await post(client, "third")  # queued
    assert (await post(client, "fourth")).status_code == 429
    assert (await post(client, "independent", user="bob")).status_code == 201
    page = await client.get("/users/alice/documents?page=2&page_size=1")
    assert [d["document_id"] for d in page.json()["items"]] == [second.json()["document_id"]]
    filtered = await client.get("/users/alice/documents?status=queued")
    assert [d["document_id"] for d in filtered.json()["items"]] == [third.json()["document_id"]]
    assert (await client.get("/documents?status=queued")).json() == filtered.json()
    assert (await client.patch(first.headers["location"], json={"content": "first revised"})).status_code == 202
    assert (await client.get("/users/alice/documents?page_size=101")).status_code == 422


async def test_redis_outage_concurrent_cap_and_cache_fallback(system, monkeypatch):
    client, store = system
    await post(client, "cached baseline")
    assert await run_one(store) and await run_one(store)
    monkeypatch.setattr(store.redis, "execute_command", AsyncMock(side_effect=RedisConnectionError("offline")))
    ready = await client.get("/health/ready")
    assert ready.status_code == 200 and ready.json()["status"] == "degraded"
    responses = await asyncio.gather(*(post(client, f"unique {i}") for i in range(8)))
    assert sorted(r.status_code for r in responses) == [201] * 3 + [429] * 5
    cached = await post(client, "cached baseline")
    assert cached.status_code == 201 and cached.json()["is_current"]
    assert await run_one(store) and await run_one(store)
    assert (await post(client, "replacement")).status_code == 201


async def test_header_and_request_validation(system):
    client, _ = system
    body = {"user_id": "bob", "title": "A", "content": "valid"}
    assert (await client.post("/documents", json=body)).status_code == 403
    response = await client.get("/documents/no-such-id", headers={"X-User-Id": ""})
    assert response.status_code == 401
    assert response.headers["X-Request-Id"] == response.json()["error"]["request_id"]
    invalid = await client.post("/documents", json={**body, "user_id": "alice", "content": " "})
    assert invalid.status_code == 422 and invalid.json()["error"]["code"] == "validation_error"
