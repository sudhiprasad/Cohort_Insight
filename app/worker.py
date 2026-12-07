import asyncio
import logging
import random
from datetime import timedelta
from uuid import uuid4

from pymongo import ReturnDocument

from app.config import Settings, configure_logging
from app.models import Outputs, StageName, mock_summary, mock_tags, now
from app.storage import Store, open_store

log = logging.getLogger(__name__)


async def claim(store: Store, stage: StageName) -> dict | None:
    at = now()
    states = ["queued", "processing"] if stage == "processing" else ["enriching"]
    return await store.docs.find_one_and_update(
        {"status": {"$in": states}, "lease_until": {"$lte": at}},
        {"$set": {"status": stage, "lease_token": uuid4().hex,
                  "lease_until": at + timedelta(seconds=store.settings.lease_seconds), "updated_at": at,
                  f"stages.{stage}.state": "running", f"stages.{stage}.started_at": at},
         "$inc": {f"stages.{stage}.attempts": 1}},
        sort=[("lease_until", 1), ("_id", 1)], return_document=ReturnDocument.AFTER,
    )


async def finish(store: Store, job: dict, *, failed: bool) -> bool:
    stage, version, h = job["status"], job["content_version"], job["content_hash"]
    at = now()
    fields = {
        "updated_at": at, "lease_token": None, "lease_until": at,
        f"stages.{stage}.finished_at": at, f"stages.{stage}.state": "failed" if failed else "succeeded",
    }
    outputs = None
    if failed:
        fields.update(status="failed", failure={"stage": stage, "error": "simulated_stage_failure", "at": at})
    elif stage == "processing":
        fields.update(status="enriching", summary={
            "text": mock_summary(job["content"]), "content_version": version, "content_hash": h,
        })
    else:
        summary = job["summary"]
        if (summary["content_version"], summary["content_hash"]) != (version, h):
            raise RuntimeError("Stage checkpoint does not match claimed content")
        outputs = Outputs(summary=summary["text"], tags=mock_tags(summary["text"]))
        fields.update(status="completed", result={
            **outputs.model_dump(), "content_version": version, "content_hash": h, "completed_at": at,
        })
    terminal = failed or outputs is not None
    update = {"$set": fields}
    if terminal:
        update["$unset"] = {"slot": "", "admission": ""}
    write = await store.docs.update_one(
        {"_id": job["_id"], "content_version": version, "lease_token": job["lease_token"], "status": stage}, update,
    )
    info = {"stage": stage, "version": version, "document_id": str(job["_id"])}
    if not write.matched_count:
        log.info("Discarded superseded stage", extra=info)
        return False
    if terminal:
        await store.release(job["user_id"], job["admission"])
    if outputs:
        await store.cache(h, outputs)
    log.info("Stage failed" if failed else "Stage finished", extra=info)
    return True


async def run_one(store: Store) -> bool:
    job = await claim(store, "enriching") or await claim(store, "processing")
    if not job:
        return False
    cfg = store.settings
    bounds = ((cfg.process_min_seconds, cfg.process_max_seconds) if job["status"] == "processing"
              else (cfg.enrich_min_seconds, cfg.enrich_max_seconds))
    await asyncio.sleep(random.uniform(*bounds))
    await finish(store, job, failed=random.random() < cfg.failure_probability)
    return True


async def main() -> None:
    configure_logging()
    async with open_store(Settings()) as store:
        log.info("Worker ready")
        while True:
            if not await run_one(store):
                await asyncio.sleep(store.settings.poll_seconds)


if __name__ == "__main__":
    asyncio.run(main())
