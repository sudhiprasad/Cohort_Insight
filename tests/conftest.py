from uuid import uuid4

import httpx
import pytest

from app.config import Settings
from app.main import create_app


@pytest.fixture
async def system():
    # Never use the deployment database, cache namespace or its live worker.
    name = "cohort_test_" + uuid4().hex
    settings = Settings(mongo_database=name, redis_prefix=name, process_min_seconds=0, process_max_seconds=0,
                        enrich_min_seconds=0, enrich_max_seconds=0, failure_probability=0)
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        store = app.state.store
        await store.redis.ping()
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                         headers={"X-User-Id": "alice"}) as client:
                yield client, store
        finally:
            await store.docs.database.client.drop_database(name)
            keys = [key async for key in store.redis.scan_iter(match=f"{name}:*")]
            if keys:
                await store.redis.delete(*keys)
