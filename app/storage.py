import logging
from contextlib import asynccontextmanager
from uuid import uuid4

from pydantic import ValidationError
from pymongo import ASCENDING, DESCENDING, AsyncMongoClient, IndexModel
from pymongo.asynchronous.collection import AsyncCollection
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from app.config import Settings
from app.models import Outputs

log = logging.getLogger(__name__)
CAPACITY = 3

# Independent expirations bound the cost of a crashed API or a missed release.
RESERVE = """
local key = KEYS[1]
local now = tonumber(redis.call('TIME')[1])
redis.call('ZREMRANGEBYSCORE', key, '-inf', now)
if redis.call('ZCARD', key) >= tonumber(ARGV[3]) then return 0 end
redis.call('ZADD', key, now + tonumber(ARGV[2]), ARGV[1])
redis.call('EXPIRE', key, ARGV[2])
return 1
"""


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


def full() -> ApiError:
    return ApiError(429, "capacity_exceeded", "At most three documents may be active per user.")


def not_found() -> ApiError:
    return ApiError(404, "not_found", "Document not found.")


class Store:
    def __init__(self, docs: AsyncCollection, redis: Redis, settings: Settings):
        self.docs = docs
        self.redis = redis
        self.settings = settings

    async def ensure_indexes(self) -> None:
        listing = [("created_at", DESCENDING), ("_id", DESCENDING)]
        await self.docs.create_indexes([
            IndexModel([("user_id", ASCENDING), *listing], name="user_newest"),
            IndexModel([("user_id", ASCENDING), ("status", ASCENDING), *listing], name="user_status_newest"),
            IndexModel("client_doc_ref", unique=True, name="external_ref",
                       partialFilterExpression={"client_doc_ref": {"$exists": True}}),
            IndexModel([("user_id", ASCENDING), ("slot", ASCENDING)], unique=True, name="active_slot",
                       partialFilterExpression={"slot": {"$exists": True}}),
            IndexModel("result.content_hash", name="cached_result"),
            IndexModel([("status", ASCENDING), ("lease_until", ASCENDING), ("_id", ASCENDING)], name="claim_stage"),
        ])

    def active_key(self, user: str) -> str:
        return f"{self.settings.redis_prefix}:active:{user}"

    async def reserve(self, user: str) -> str:
        token = uuid4().hex
        try:
            accepted = await self.redis.execute_command(
                "EVAL", RESERVE, 1, self.active_key(user), token, self.settings.reservation_ttl_seconds, CAPACITY,
            )
        except RedisError:
            log.warning("Redis reservation unavailable; enforcing Mongo slot constraint", exc_info=True)
        else:
            if not accepted:
                raise full()
        return token

    async def release(self, user: str, token: str) -> None:
        try:
            await self.redis.zrem(self.active_key(user), token)
        except RedisError:
            log.warning("Redis release unavailable; reservation will expire", exc_info=True)

    def cache_key(self, content_hash: str) -> str:
        return f"{self.settings.redis_prefix}:outputs:v1:{content_hash}"

    async def cached(self, content_hash: str) -> Outputs | None:
        try:
            raw = await self.redis.get(self.cache_key(content_hash))
            if raw is not None:
                return Outputs.model_validate_json(raw)
        except (RedisError, ValidationError):
            log.warning("Content cache unavailable or invalid; checking Mongo", exc_info=True)
        found = await self.docs.find_one({"result.content_hash": content_hash}, {"result": 1})
        return Outputs.model_validate(found["result"]) if found else None

    async def cache(self, content_hash: str, outputs: Outputs) -> None:
        try:
            await self.redis.set(self.cache_key(content_hash), outputs.model_dump_json(),
                                 ex=self.settings.cache_ttl_seconds)
        except RedisError:
            log.warning("Cache write unavailable; result is durable in Mongo", exc_info=True)


@asynccontextmanager
async def open_store(settings: Settings):
    mongo = AsyncMongoClient(settings.mongo_uri, serverSelectionTimeoutMS=3000, tz_aware=True)
    redis = Redis.from_url(settings.redis_url, socket_connect_timeout=1, socket_timeout=1,
                           retry=Retry(NoBackoff(), retries=0))
    try:
        store = Store(mongo[settings.mongo_database].documents, redis, settings)
        await store.ensure_indexes()
        yield store
    finally:
        await redis.aclose()
        await mongo.close()
