"""Use the same database contract as the Docker image, without importing FastAPI."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "fastapi-inventory"))
try:
    from app.backfill_queue import VARIABLES, Queue, cycle
finally:
    sys.path.pop(0)


__all__ = ["VARIABLES", "Queue", "cycle", "register_pending"]


def register_pending(db, run_iso, pending):
    q = Queue(db)
    q.ensure()
    items = {(run_iso, var): steps for var, steps in pending.items() if steps}
    return q.enqueue(items, "auto")
