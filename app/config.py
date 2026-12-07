import json
import logging

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    mongo_uri: str = "mongodb://127.0.0.1:27017"
    mongo_database: str = "cohort_insights"
    redis_url: str = "redis://127.0.0.1:6379/0"
    redis_prefix: str = "cohort"
    cache_ttl_seconds: int = Field(default=86400, gt=0)
    reservation_ttl_seconds: int = Field(default=120, gt=0)
    process_min_seconds: float = Field(default=10, ge=0)
    process_max_seconds: float = Field(default=20, ge=0)
    enrich_min_seconds: float = Field(default=5, ge=0)
    enrich_max_seconds: float = Field(default=15, ge=0)
    failure_probability: float = Field(default=0.1, ge=0, le=1)
    lease_seconds: int = Field(default=45, gt=0)
    poll_seconds: float = Field(default=0.5, gt=0)

    @model_validator(mode="after")
    def valid_timings(self):
        if self.process_min_seconds > self.process_max_seconds or self.enrich_min_seconds > self.enrich_max_seconds:
            raise ValueError("minimum stage duration exceeds maximum")
        if self.lease_seconds <= max(self.process_max_seconds, self.enrich_max_seconds):
            raise ValueError("lease must outlast the longest stage")
        return self


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        event = {"level": record.levelname, "logger": record.name, "message": record.getMessage()}
        for key in ("request_id", "method", "status_code", "document_id", "stage", "version"):
            if hasattr(record, key):
                event[key] = getattr(record, key)
        if record.exc_info:
            event["exception"] = self.formatException(record.exc_info)
        return json.dumps(event)


def configure_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
