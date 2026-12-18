"""Called by weather_scheduler under both the shared and the IFS lock."""

import argparse
import json
import os
import sys
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import ecmwf_ifs_ingest as ing
import ecmwf_runtime as runtime
from backfill_bridge import VARIABLES, Queue, cycle

RESERVE = 20
MIN_STEP = 5
CAP = 300


def emit(event, **data):
    # An inherited, private scheduler directory holds only this slot's counters.
    # Each line survives timeout of the worker, and is aggregated by its parent.
    folder = os.getenv("WEATHER_METRIC_DIR")
    if not folder:
        return
    try:
        with (Path(folder) / "events").open("a", encoding="utf-8") as fp:
            fp.write(json.dumps({"event": event, **data}) + "\n")
    except (OSError, ValueError, TypeError):
        pass


class ObservedQueue(Queue):
    """Remember the exact latest() value used by Queue.claim, without a second query."""

    latest_observed = None

    def latest(self):
        self.latest_observed = super().latest()
        return self.latest_observed


class YieldSlot(BaseException):
    """A scheduling boundary, not a failed download."""


class BudgetGuard(runtime.StopGuard):
    def __init__(self, deadline):
        super().__init__(CAP)
        self.deadline = deadline

    def available(self):
        self.check()
        return int(self.deadline - time.monotonic() - RESERVE)

    @contextmanager
    def step(self):
        left = self.available()
        if left < MIN_STEP:
            raise YieldSlot()
        self.seconds = min(CAP, left)
        try:
            with super().step():
                yield
        except runtime.StepExpired:
            if self.seconds < CAP:
                raise YieldSlot() from None
            raise


def enabled():
    control = ing.control_col.find_one({"_id": ing.CONTROL_DOC_ID})
    return bool(
        control
        and control.get("enabled")
        and not control.get("running")
        and not control.get("recovering")
    )


def reconcile(q):
    # Only attempts explicitly marked by the new cron, never historical test runs.
    docs = ing.runs_col.find(
        {
            "source": "ecmwf",
            "model": "ifs",
            "backfill_check": True,
            "running": False,
            "trigger_last": "cron",
        },
        {"run_time_utc": 1, "variable": 1, "notes_last": 1, "status": 1, "updated_at": 1},
    ).limit(100)
    for doc in docs:
        if doc["status"] != "success":
            steps = (doc.get("notes_last") or {}).get("remaining_steps")
            q.enqueue({(doc["run_time_utc"], doc["variable"]): steps or None}, "auto")
        ing.runs_col.update_one(
            {"_id": doc["_id"], "updated_at": doc["updated_at"]}, {"$unset": {"backfill_check": ""}}
        )


def work_one(q, job, ticket):
    run, var = cycle(ticket["run_time_utc"]), ticket["variable"]
    if var not in VARIABLES:
        raise ValueError("unknown variable")
    maximum = 360 if run.hour in (0, 12) else 144
    steps = ing.build_ifs_steps(run.hour, maximum)
    started = time.monotonic()
    run_id = os.getenv("WEATHER_SCHEDULER_ID")
    priority = "p1" if ticket["run_time_utc"] == getattr(q, "latest_observed", None) else "p2"
    emit("claim", resumed=ticket.get("attempts", 1) > 1)
    initial = None
    remaining = None
    reason = "error"
    attempt = None
    try:
        wind = ing.missing_wind(run, steps) if var in ("10u", "10v") else {}
        part = ing.VariablePass(job, run, var, steps, maximum, wind)
        part.objects, part.verified = ing.list_snapshot(job.s3, run, var, steps)
        part.completed = {s for s in part.verified if not wind.get(s)}
        remaining = set(steps) - part.completed
        initial = len(remaining)
        q.save(ticket, remaining)
        if not remaining and ing.is_already_success(run, part.stream, var):
            reason = "complete"
            return reason
        attempt = ing.start_var_run_log(
            run_dt=run,
            stream=part.stream,
            var=var,
            dataset_code=ing.PRODUCT_CODE,
            max_step=maximum,
            steps=steps,
            trigger="backfill",
            worker_id=ticket["worker_id"],
        )
        part.notes.update(
            verified_existing_steps=len(part.verified),
            request_origin=ticket["request_origin"],
            queue_id=str(ticket["_id"]),
            scheduler_run_id=run_id,
            priority_at_claim=priority.upper(),
            missing_at_start=initial,
        )
        for step in sorted(remaining):
            if job.guard.available() < MIN_STEP:
                raise YieldSlot()
            if not enabled():
                reason = "paused"
                break
            part.step = step
            part.do_step()
            remaining = set(steps) - part.completed
            part.notes["processed_steps"] += 1
            part.notes["last_step"] = step
            part.sync_notes()
            ing.update_var_run_log(
                attempt[0], attempt[1], counters=part.counts, notes=part.notes, errors=part.errors
            )
            q.save(ticket, remaining)
            emit("step", ok=step in part.completed)
            if step in part.failed and part.phase in {"mongo", "s3", "s3_verify", "derived"}:
                reason = "storage_error"
                break
            time.sleep(0.2)
        else:
            reason = "retry" if remaining else "complete"
    except YieldSlot:
        reason = "deadline"
    except runtime.StopIngestion:
        reason = "interrupted"
        raise
    finally:
        if attempt:
            part.sync_notes()
            part.notes["stop_reason"] = reason
            status = part.status()
            if reason in ("deadline", "paused", "interrupted") and remaining:
                status = "partial"
            ing.finish_var_run_log(
                attempt[0],
                attempt[1],
                started_at=attempt[2],
                status=status,
                counters=part.counts,
                notes=part.notes,
                errors=part.errors,
            )
        cooldown = reason in ("retry", "error", "storage_error") or (attempt and part.failed)
        q.save(ticket, remaining, reason, delay=600 if cooldown else 0)
        emit(
            "finish",
            reason=reason,
            seconds=round(time.monotonic() - started, 4),
            priority=priority,
            origin=ticket["request_origin"],
            already_complete=initial == 0,
        )
        print(
            f"backfill run={ticket['run_time_utc']} var={var} stop={reason} "
            f"remaining={len(remaining) if remaining is not None else 'unknown'}"
        )
    return reason


def drain(until):
    reason = "error"
    try:
        reason = run_queue(until)
        return reason
    except runtime.StopIngestion:
        reason = "interrupted"
        raise
    finally:
        emit("stop", reason=reason)


def run_queue(until):
    if ing.mongo is None:
        raise RuntimeError("MongoDB is required")
    deadline = time.monotonic() + until - time.time()
    if deadline - time.monotonic() <= RESERVE + MIN_STEP:
        return "deadline"
    ing.ensure_control_doc()
    ing.recover_stale_running()
    if not enabled():
        print("backfill skipped: IFS paused or busy")
        return "paused_or_busy"
    q = ObservedQueue(ing.mongo[ing.MONGO_DB])
    q.ensure()
    q.recover(ing.close_abandoned_attempt)
    reconcile(q)
    if not q.jobs.find_one(
        {"active": True, "status": "queued", "next_retry_at": {"$lte": ing.utc_now()}}, {"_id": 1}
    ):
        print("backfill idle")
        return "idle"
    # The scheduler kills this process by the fixed slot end, before this lease expires.
    lease_until = datetime.fromtimestamp(until, UTC) + timedelta(seconds=15)
    with BudgetGuard(deadline) as guard, runtime.workspace("ingest") as work:
        args = SimpleNamespace(
            source_real="aws",
            max_retries=3,
            retry_after=30,
            no_s3=False,
            storage_mode="temp",
            trigger="backfill",
        )
        job = ing.Job(args, guard, "backfill", deadline, work)
        job.s3.list_objects_v2(Bucket=ing.BUCKET, Prefix=ing.S3_PREFIX_ROOT + "/", MaxKeys=1)
        had_retry = False
        while guard.available() >= MIN_STEP:
            if not enabled():
                return "paused_or_busy"
            ticket = q.claim(lease_until)
            if ticket is None:
                return "retry" if had_retry else "no_ready_jobs"
            reason = work_one(q, job, ticket)
            if reason not in ("complete", "retry"):
                return reason
            had_retry |= reason == "retry"
        return "deadline"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--until", type=float, required=True)
    parser.add_argument("--lock-fd", type=int, required=True)
    args = parser.parse_args()
    # Never allow a second run outside the shared scheduler lock.
    import fcntl

    if not os.path.samestat(os.fstat(args.lock_fd), os.stat("/tmp/weather_ingestion.lock")):
        sys.exit("invalid scheduler lock")
    fcntl.flock(args.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        drain(args.until)
    except runtime.StopIngestion as exc:
        sys.exit(128 + exc.signum)
