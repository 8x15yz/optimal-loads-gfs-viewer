"""IFS queue shared by the web application and the EC2 collector. PyMongo only."""

import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

COLLECTION = os.getenv("MONGO_BACKFILL_COL", "ingestion_backfill_queue")
MODEL = {"source": "ecmwf", "model": "ifs"}
VARIABLES = ("10u", "10v", "mwd", "mwp", "swh")
ORDER = [("batch_seq", 1), ("run_time_utc", -1), ("variable", 1)]


def now_utc():
    return datetime.now(UTC)


def cycle(text):
    dt = datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    if dt.strftime("%Y-%m-%dT%H:%M:%SZ") != text or dt.hour % 6 or dt.minute or dt.second:
        raise ValueError("Expected an IFS cycle at 00, 06, 12 or 18 UTC")
    return dt


class Queue:
    def __init__(self, db):
        self.jobs = db[COLLECTION]
        self.seq = db[COLLECTION + "_counters"]
        self.assets = db[os.getenv("MONGO_COL", "assets_metadata")]

    def ensure(self):
        self.jobs.create_index(
            [(k, 1) for k in (*MODEL, "run_time_utc", "variable")],
            name="one_active_ifs_job",
            unique=True,
            partialFilterExpression={"active": True},
        )
        self.jobs.create_index([("status", 1), *ORDER], name="queue_order")
        self.jobs.create_index([("status", 1), ("lease_until", 1)], name="recovery")
        self.jobs.create_index([("updated_at", -1)])

    def enqueue(self, items, origin, requested_by=None):
        """items maps (run ISO-Z, variable) to residual steps or None before scan."""
        if origin not in ("auto", "manual"):
            raise ValueError("invalid request origin")
        for run, var in items:
            cycle(run)
            if var not in VARIABLES:
                raise ValueError("invalid IFS variable")
        if not items:
            return []
        batch = self.seq.find_one_and_update(
            {"_id": "batch"}, {"$inc": {"value": 1}}, upsert=True, return_document=ReturnDocument.AFTER
        )["value"]
        now = now_utc()
        result = []
        for run, var in sorted(items, key=lambda x: (-cycle(x[0]).timestamp(), x[1])):
            key = {**MODEL, "run_time_utc": run, "variable": var, "active": True}
            steps = items[(run, var)]
            doc = {
                **key,
                "batch_seq": batch,
                "request_origin": origin,
                "requested_by": requested_by,
                "created_at": now,
                "updated_at": now,
                "status": "queued",
                "next_retry_at": now,
                "attempts": 0,
                "remaining_steps": None if steps is None else sorted(set(steps)),
            }
            try:
                change = self.jobs.update_one(key, {"$setOnInsert": doc}, upsert=True)
                inserted = change.upserted_id is not None
            except DuplicateKeyError:
                if not self.jobs.find_one(key, {"_id": 1}):
                    raise
                inserted = False
            result.append(
                {
                    "run_time_utc": run,
                    "variable": var,
                    "result": "registered" if inserted else "already_active",
                }
            )
        return result

    def latest(self):
        # Current collector stores UTC strings. Support legacy BSON dates independently.
        base = {**MODEL, "dataset_code": "original", "type": "forecast"}
        candidates = []
        for kind in ("string", "date"):
            row = self.assets.find_one(
                {**base, "run_time_utc": {"$type": kind}},
                {"run_time_utc": 1},
                sort=[("run_time_utc", -1)],
            )
            if row:
                t = row["run_time_utc"]
                if isinstance(t, datetime):
                    t = (t if t.tzinfo else t.replace(tzinfo=UTC)).astimezone(UTC)
                    t = t.strftime("%Y-%m-%dT%H:%M:%SZ")
                candidates.append(t)
        return max(candidates, default=None)

    def recover(self, close_attempt):
        now = now_utc()
        q = {**MODEL, "active": True, "status": "running", "lease_until": {"$lte": now}}
        for job in self.jobs.find(q):
            close_attempt(job, "backfill lease expired")
            self.jobs.update_one(
                {**q, "_id": job["_id"], "worker_id": job["worker_id"]},
                {
                    "$set": {
                        "status": "queued",
                        "last_stop_reason": "lease_expired",
                        "next_retry_at": now,
                        "updated_at": now,
                    },
                    "$unset": {"worker_id": "", "lease_until": ""},
                },
            )

    def claim(self, lease_until):
        now = now_utc()
        if lease_until <= now:
            return None
        ready = {**MODEL, "active": True, "status": "queued", "next_retry_at": {"$lte": now}}
        latest = self.latest()
        filters = [{"run_time_utc": latest}, {}] if latest else [{}]
        for extra in filters:
            doc = self.jobs.find_one_and_update(
                {**ready, **extra},
                {
                    "$set": {
                        "status": "running",
                        "updated_at": now,
                        "worker_id": uuid4().hex,
                        "lease_until": lease_until,
                        "last_started_at": now,
                    },
                    "$inc": {"attempts": 1},
                },
                sort=ORDER,
                return_document=ReturnDocument.AFTER,
            )
            if doc:
                return doc

    def save(self, job, remaining, reason=None, delay=0):
        """reason=None is a checkpoint. Only an explicit verified completion closes the job."""
        now = now_utc()
        fields = {"updated_at": now}
        if remaining is not None:
            fields["remaining_steps"] = sorted(set(remaining))
        update = {"$set": fields}
        if reason:
            done = reason == "complete"
            if done and (remaining is None or remaining):
                raise ValueError("cannot finish unverified job")
            fields.update(
                status="completed" if done else "queued",
                active=not done,
                last_stop_reason=reason,
                next_retry_at=now + timedelta(seconds=delay),
            )
            if done:
                fields["finished_at"] = now
            update["$unset"] = {"worker_id": "", "lease_until": ""}
        res = self.jobs.update_one(
            {
                "_id": job["_id"],
                "worker_id": job["worker_id"],
                "status": "running",
                "lease_until": {"$gt": now},
            },
            update,
        )
        if not res.matched_count:
            raise RuntimeError("backfill lease lost")
