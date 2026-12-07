import logging
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pymongo.errors import ConnectionFailure
from redis.exceptions import RedisError

from app.config import Settings, configure_logging
from app.routes import Storage, router
from app.storage import ApiError, open_store

log = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        configure_logging()
        async with open_store(settings or Settings()) as store:
            app.state.store = store
            yield

    app = FastAPI(title="Cohort Insights API", lifespan=lifespan)
    app.include_router(router)

    @app.middleware("http")
    async def log_request(request: Request, call_next):
        request.state.request_id = uuid4().hex
        response = await call_next(request)
        response.headers["X-Request-Id"] = request.state.request_id
        log.info("Request finished", extra={"request_id": request.state.request_id, "method": request.method,
                                             "status_code": response.status_code})
        return response

    def error(request: Request, status: int, code: str, message: str) -> JSONResponse:
        return JSONResponse({"error": {"code": code, "message": message, "request_id": request.state.request_id}},
                            status_code=status)

    @app.exception_handler(ApiError)
    async def api_error(request: Request, exc: ApiError):
        return error(request, exc.status, exc.code, str(exc))

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError):
        message = "; ".join(f"{'.'.join(map(str, item['loc']))}: {item['msg']}" for item in exc.errors())
        return error(request, 422, "validation_error", message)

    @app.exception_handler(ConnectionFailure)
    async def database_unavailable(request: Request, exc: ConnectionFailure):
        log.error("Mongo unavailable", exc_info=exc, extra={"request_id": request.state.request_id})
        return error(request, 503, "database_unavailable", "Document store unavailable; retry later.")

    @app.get("/health")
    @app.get("/health/ready")
    async def health(store: Storage):
        try:
            await store.docs.database.command("ping")
            mongo_up = True
        except ConnectionFailure:
            mongo_up = False
        try:
            redis_up = bool(await store.redis.execute_command("PING"))
        except RedisError:
            redis_up = False
        status = "unavailable" if not mongo_up else ("ok" if redis_up else "degraded")
        return JSONResponse({"status": status, "mongo": mongo_up, "redis": redis_up},
                            status_code=200 if mongo_up else 503)

    return app


app = create_app()
