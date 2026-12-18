"""Operator API for requesting IFS recovery. Downloads only run in the EC2 worker."""

import os
from datetime import timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from pymongo.errors import PyMongoError

from app.backfill_queue import MODEL, ORDER, VARIABLES, Queue, cycle, now_utc
from app.db import backfill_database
from app.ingestion_access import operator
from app.ingestion_coverage import SOURCES, _cell_from_doc

router = APIRouter(
    prefix="/api/ingestion/backfill", dependencies=[Depends(operator)], include_in_schema=False
)


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: Literal["ifs"]
    run_time_utc: str = Field(max_length=20)
    variable: str = Field(max_length=8)


class Batch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[Item] = Field(min_length=1, max_length=100)


def queue():
    return Queue(backfill_database())


@router.post("", status_code=202)
def enqueue(batch: Batch, user: Annotated[str, Depends(operator)], q: Annotated[Queue, Depends(queue)]):
    now = now_utc()
    keys = {}
    for item in batch.items:
        try:
            at = cycle(item.run_time_utc)
        except ValueError as exc:
            raise HTTPException(422, "Invalid UTC cycle") from exc
        if item.variable not in VARIABLES or at > now:
            raise HTTPException(422, "Invalid IFS variable or future cycle")
        keys[(item.run_time_utc, item.variable)] = None
    try:
        runs = q.jobs.database[os.getenv("MONGO_RUNS_COL", "ingestion_runs")]
        times = {k[0] for k in keys}
        docs = runs.find(
            {**MODEL, "run_time_utc": {"$in": list(times) + [cycle(t) for t in times]}},
            {"run_time_utc": 1, "variable": 1, "status": 1, "updated_at": 1},
        )
        statuses = {}
        for doc in docs:
            t = doc["run_time_utc"]
            if not isinstance(t, str):
                t = t.strftime("%Y-%m-%dT%H:%M:%SZ")
            statuses[t, doc["variable"]] = _cell_from_doc(doc, now)["status"]
        active = {
            (d["run_time_utc"], d["variable"])
            for d in q.jobs.find(
                {**MODEL, "active": True, "run_time_utc": {"$in": list(times)}},
                {"run_time_utc": 1, "variable": 1},
            )
        }
        lag = timedelta(hours=SOURCES["ecmwf"]["ready_lag_hours"])
        for key in keys:
            if key in active:
                continue
            status = statuses.get(key)
            if status is None:
                status = "missing" if cycle(key[0]) + lag <= now else "pending"
            if status not in {"failed", "partial", "missing", "stale"}:
                raise HTTPException(409, f"{key[0]} {key[1]} is {status}. Refresh Coverage.")
        pending = {key: None for key in keys if key not in active}
        q.ensure()
        result = q.enqueue(pending, "manual", user)
        result.extend(
            {"run_time_utc": run, "variable": var, "result": "already_active"}
            for run, var in keys
            if (run, var) in active
        )
        return {"items": result}
    except PyMongoError as exc:
        raise HTTPException(503, "Queue unavailable. Refresh before retrying.") from exc


@router.get("")
def activity(q: Annotated[Queue, Depends(queue)]):
    fields = {
        "_id": 0,
        "variable": 1,
        "run_time_utc": 1,
        "status": 1,
        "request_origin": 1,
        "remaining_steps": 1,
        "last_stop_reason": 1,
        "next_retry_at": 1,
        "updated_at": 1,
        "created_at": 1,
        "attempts": 1,
        "batch_seq": 1,
    }
    try:
        latest = q.latest()
        active = list(q.jobs.find({**MODEL, "active": True}, fields).sort(ORDER))
        # Preserve batch order within both groups. Priority is never persisted.
        active.sort(key=lambda x: (x["status"] != "running", x["run_time_utc"] != latest))
        recent = list(
            q.jobs.find({**MODEL, "status": "completed"}, fields).sort("updated_at", -1).limit(10)
        )
        return {"latest": latest, "active": active, "recent": recent}
    except PyMongoError as exc:
        raise HTTPException(503, "Queue unavailable") from exc
