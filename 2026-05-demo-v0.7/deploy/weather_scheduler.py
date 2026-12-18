"""Run one scheduled collection and lend unused time to the IFS queue (Linux)."""

import argparse
import fcntl
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from scheduler_metrics import Trace, utc

ROOT = Path(__file__).resolve().parents[1]
LOCKS = {
    "shared": "/tmp/weather_ingestion.lock",
    "ifs": "/tmp/ecmwf_gate_and_ingest.lock",
    "gfs": "/tmp/noaa_gfs_gate_and_ingest.lock",
}


def slot_end(model, now):
    # Use the same local minute boundaries as crond, even in half-hour time zones.
    local = datetime.fromtimestamp(now)
    minute = local.minute
    offset = 0 if model == "ifs" else 10
    minutes_since_start = (minute - offset) % 20
    return int(now) - local.second - 60 * minutes_since_start + 9 * 60


@contextmanager
def lock(key):
    fd = os.open(LOCKS[key], os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"skip: lock busy {key}")
            yield None
        else:
            yield fd
    finally:
        os.close(fd)


def regular_command(model):
    python = sys.executable
    if model == "ifs":
        flags = [
            "./get_variables/emcwf/ecmwf_ifs_gate_and_ingest.py",
            "--source_real",
            "aws",
            "--gate_timeout_seconds",
            "600",
            "--max_retries",
            "3",
            "--retry_after",
            "30",
            "--python",
            python,
            "--ingest_script",
            "./get_variables/emcwf/ecmwf_ifs_ingest.py",
            "--lookback_runs",
            "6",
            "--delay_hours",
            "4",
            "--require_all_gates",
            "--extra_args",
            "--trigger cron --step_timeout_seconds 300 --budget_seconds 5400",
        ]
    else:
        flags = [
            "./get_variables/noaa/noaa_gfs_gate_and_ingest.py",
            "--python",
            python,
            "--ingest_script",
            "./get_variables/noaa/noaa_gfs_ingest.py",
            "--lookback_runs",
            "4",
            "--delay_hours",
            "4",
            "--trigger",
            "cron",
        ]
    return ["timeout", "--verbose", "--kill-after=2m", "90m", python, "-u", *flags]


def run(model):
    end = slot_end(model, time.time())
    print(f"scheduled {model} backfill cutoff={datetime.fromtimestamp(end).isoformat()}", flush=True)
    env = dict(
        os.environ,
        ECMWF_LOCAL_STORAGE_MODE=os.getenv("ECMWF_LOCAL_STORAGE_MODE") or "temp",
        IFS_AUTO_BACKFILL="1",
    )
    trace = Trace(model, end)
    try:
        with lock("shared") as shared:
            trace.lock.update(acquired=shared is not None, checked_at=utc())
            trace.setup(env)
            if shared is None:
                trace.skip("shared_lock_busy")
                return 0
            with lock(model) as local:
                trace.lock["model_acquired"] = local is not None
                if local is None:
                    trace.skip("model_lock_busy")
                    return 0
                trace.regular["status"] = "starting"
                trace.persist()
                trace.regular.update(status="running", started_at=utc())
                started = time.monotonic()
                result = subprocess.run(
                    regular_command(model), cwd=ROOT, env=env, check=False, pass_fds=(shared, local)
                ).returncode
                trace.regular_end(result, time.monotonic() - started)
            if result != 0 and not (model == "ifs" and result == 3):
                print(f"skip: {model} exited {result}")
                trace.skip("regular_exit")
                return result
            if end - time.time() < 30:
                print("skip: no backfill budget")
                trace.skip("no_budget")
                return result
            with lock("ifs") as ifs:
                trace.lock["backfill_acquired"] = ifs is not None
                if ifs is None:
                    trace.skip("ifs_lock_busy")
                    return result
                available = end - time.time()
                remain = int(available)
                if remain < 30:
                    trace.skip("no_budget")
                    return result
                cmd = [
                    "timeout",
                    "--verbose",
                    "--kill-after=5s",
                    f"{remain - 6}s",
                    sys.executable,
                    "-u",
                    "./get_variables/emcwf/backfill_worker.py",
                    "--until",
                    str(end),
                    "--lock-fd",
                    str(shared),
                ]
                trace.backfill.update(
                    status="running", started_at=utc(), available_seconds=round(available, 3)
                )
                started = time.monotonic()
                code = subprocess.run(
                    cmd, cwd=ROOT, env=env, check=False, pass_fds=(shared, ifs)
                ).returncode
                trace.worker_end(code, time.monotonic() - started)
                print(f"regular={result} backfill={code}")
                return code or result
    except BaseException as err:
        trace.doc["exception_type"] = type(err).__name__
        trace.doc["status"] = "error"
        raise
    finally:
        trace.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("model", choices=["ifs", "gfs"])
    sys.exit(run(parser.parse_args().model))
