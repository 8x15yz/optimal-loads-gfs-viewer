"""One scheduler document per invocation. Keep monitoring failures off the data path."""

import json
import os
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4


def utc(epoch=None):
    return datetime.fromtimestamp(time.time() if epoch is None else epoch, UTC)


def encode(dt):
    return dt.isoformat().replace("+00:00", "Z")


def event_line(doc):
    return "SCHEDULER_JSON " + json.dumps(doc, default=encode, separators=(",", ":"))


def outcome(code, model):
    if code == 0:
        return "ok"
    if code in (124, 137):
        return "timeout_or_killed"
    if model == "ifs" and code == 3:
        return "partial"
    return "failed"


def summarize(path):
    # Each step record is written only after the queue checkpoint succeeds.
    stats = {
        "jobs_started": 0,
        "jobs_completed": 0,
        "steps_recovered": 0,
        "steps_failed": 0,
        "p1_completed": 0,
        "p2_completed": 0,
        "auto_completed": 0,
        "manual_completed": 0,
        "already_complete": 0,
        "jobs_resumed": 0,
        "job_seconds": 0.0,
        "stops": {},
    }
    events = 0
    with path.open(encoding="utf-8") as fp:
        for line in fp:
            try:
                row = json.loads(line)
            except ValueError:
                stats["incomplete_events"] = True
                continue
            events += 1
            kind = row["event"]
            if kind == "claim":
                stats["jobs_started"] += 1
                stats["jobs_resumed"] += int(row["resumed"])
            elif kind == "step":
                stats["steps_recovered" if row["ok"] else "steps_failed"] += 1
            elif kind == "finish":
                reason = row["reason"]
                stats["stops"][reason] = stats["stops"].get(reason, 0) + 1
                stats["job_seconds"] += row["seconds"]
                if reason == "complete":
                    stats["jobs_completed"] += 1
                    stats[row["priority"] + "_completed"] += 1
                    stats[row["origin"] + "_completed"] += 1
                    stats["already_complete"] += int(row["already_complete"])
            elif kind == "stop":
                stats["stop_reason"] = row["reason"]
    if stats["jobs_started"] != sum(stats["stops"].values()) or "stop_reason" not in stats:
        stats["incomplete_events"] = True
    stats["job_seconds"] = round(stats["job_seconds"], 3)
    return stats if events else {}


class Trace:
    def __init__(self, model, cutoff):
        self.db = self.client = self.temp = None
        self.collection = "ingestion_scheduler_runs"
        self.doc = {
            "_id": uuid4().hex,
            "schema": 1,
            "model": model,
            "scheduled_at": utc(cutoff - 540),
            "cutoff_at": utc(cutoff),
            "started_at": utc(),
            "status": "running",
            "lock": {"acquired": False},
            "regular_ingestion": {"status": "not_started"},
            "backfill": {"status": "not_started", "available_seconds": 0, "actual_seconds": 0},
            "queue": {},
            "warnings": [],
        }
        self.cutoff = cutoff
        self.regular = self.doc["regular_ingestion"]
        self.backfill = self.doc["backfill"]
        self.queue = self.doc["queue"]
        self.lock = self.doc["lock"]

    def warn(self, part, err):
        # Never record credentials, command lines, exception text or environment values.
        self.doc["warnings"].append(part + ":" + type(err).__name__)

    def setup(self, env):
        env.pop("WEATHER_METRIC_DIR", None)
        try:
            self.temp = tempfile.TemporaryDirectory(prefix="weather-run-")
            env["WEATHER_METRIC_DIR"] = self.temp.name
        except OSError as err:
            self.warn("temp", err)
        env["WEATHER_SCHEDULER_ID"] = self.doc["_id"]
        if not os.getenv("MONGO_URI"):
            self.doc["warnings"].append("missing_mongo_uri")
            return
        try:
            from pymongo import MongoClient

            self.client = MongoClient(
                os.environ["MONGO_URI"],
                tz_aware=True,
                timeoutMS=1200,
                serverSelectionTimeoutMS=1000,
                connectTimeoutMS=1000,
                socketTimeoutMS=1000,
                retryWrites=False,
                retryReads=False,
            )
            self.db = self.client[os.getenv("MONGO_DB", "optimal_loads")]
        except Exception as err:  # noqa: BLE001 - telemetry may not stop collection
            self.warn("connect", err)

    def persist(self):
        if self.db is None:
            return
        try:
            self.db[self.collection].replace_one({"_id": self.doc["_id"]}, self.doc, upsert=True)
        except Exception as err:  # noqa: BLE001 - telemetry may not stop collection
            self.warn("write", err)

    def snapshot(self, point):
        if self.db is None:
            return
        try:
            jobs = self.db[os.getenv("MONGO_BACKFILL_COL", "ingestion_backfill_queue")]
            now = utc()
            data = list(
                jobs.aggregate(
                    [
                        {"$match": {"source": "ecmwf", "model": "ifs", "active": True}},
                        {
                            "$group": {
                                "_id": "$status",
                                "count": {"$sum": 1},
                                "oldest": {"$min": "$created_at"},
                                "ready": {"$sum": {"$cond": [{"$lte": ["$next_retry_at", now]}, 1, 0]}},
                            }
                        },
                    ],
                    maxTimeMS=700,
                )
            )
            groups = {d["_id"]: d for d in data}
            waiting = groups.get("queued", {})
            oldest = waiting.get("oldest")
            if oldest and not oldest.tzinfo:
                oldest = oldest.replace(tzinfo=UTC)
            self.queue.update(
                {
                    "sampled_" + point: now,
                    "waiting_" + point: waiting.get("count", 0),
                    "ready_" + point: waiting.get("ready", 0),
                    "running_" + point: groups.get("running", {}).get("count", 0),
                    "oldest_wait_seconds_" + point: max(0, int((now - oldest).total_seconds()))
                    if oldest
                    else None,
                }
            )
        except Exception as err:  # noqa: BLE001 - telemetry may not stop collection
            self.warn("snapshot_" + point, err)

    def skip(self, reason):
        self.doc.update(
            status="skipped" if self.regular["status"] == "not_started" else self.regular["status"],
            skip_reason=reason,
        )
        self.backfill.update(status="skipped", stop_reason=reason)

    def regular_end(self, code, seconds):
        finished = time.time()
        self.regular.update(
            status=outcome(code, self.doc["model"]),
            exit_code=code,
            finished_at=utc(finished),
            duration_seconds=round(seconds, 3),
        )
        # Distinguish time left on the clock from time actually eligible for the worker.
        self.backfill["seconds_left_after_regular"] = round(max(0, self.cutoff - finished), 3)
        if self.temp:
            try:
                gate = Path(self.temp.name, "gate")
                stamp = gate.read_text().strip()
                self.regular["gate_checked_at"] = utc(gate.stat().st_mtime)
                self.regular["gate"] = "closed" if stamp == "-" else "open"
                if stamp != "-":
                    self.regular["run_time_utc"] = stamp
            except (OSError, ValueError) as err:
                self.warn("gate", err)
        self.doc["status"] = "running"
        self.snapshot("before")
        self.persist()

    def worker_end(self, code, seconds):
        b = self.backfill
        b.update(
            finished_at=utc(),
            exit_code=code,
            actual_seconds=round(seconds, 3),
            status=outcome(code, "worker"),
        )
        if self.temp:
            try:
                b.update(summarize(Path(self.temp.name, "events")))
            except (OSError, ValueError, KeyError, TypeError) as err:
                self.warn("worker", err)
        if code:
            b["stop_reason"] = b["status"]
        elif "stop_reason" not in b:
            b["stop_reason"] = "unobserved"
        if b.get("stop_reason") in ("storage_error", "error"):
            b["status"] = "failed"
        if b.get("stop_reason") == "retry":
            b["status"] = "partial"
        self.doc["status"] = b["status"] if b["status"] != "ok" else self.regular["status"]

    def close(self):
        if self.doc["status"] == "running":
            self.doc["status"] = "interrupted"
        self.doc["finished_at"] = utc()
        if self.lock["acquired"]:
            self.lock["released_at"] = self.doc["finished_at"]
        self.snapshot("after")
        self.persist()
        try:
            print(event_line(self.doc), flush=True)
        except (OSError, ValueError, TypeError) as err:
            self.warn("stdout", err)
        for item, method in ((self.temp, "cleanup"), (self.client, "close")):
            if item is not None:
                try:
                    getattr(item, method)()
                except Exception as err:  # noqa: BLE001 - telemetry may not stop collection
                    print("scheduler cleanup", type(err).__name__, file=sys.stderr)
