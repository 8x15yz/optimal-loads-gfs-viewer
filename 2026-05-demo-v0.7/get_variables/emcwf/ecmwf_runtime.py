"""ECMWF cron helpers. Linux only. Does not connect to MongoDB or S3 on import."""
from __future__ import annotations

import argparse
import fcntl
import inspect
import os
import re
import shutil
import signal
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

TEMP_ROOT = Path(__file__).resolve().parent / "_ingest_tmp"
MARKER = ".ecmwf-ifs-v1"
OWNED_DIR = re.compile(r"(?:gate|ingest)-[0-9a-f]{32}")


def positive(value):
    n = int(value)
    if n <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return n


def add_source_args(parser, source):
    parser.add_argument("--source_real", default=source, help="ecmwf or aws")
    parser.add_argument("--max_retries", type=positive, default=3)
    parser.add_argument("--retry_after", type=positive, default=30)


def make_client(factory, args, model, resol):
    # Earlier ecmwf-opendata releases delegate to multiurl without exposing these
    # options. Do not patch process-global defaults or assume **kwargs accepts them.
    supported = inspect.signature(factory).parameters
    policy = {"maximum_retries": args.max_retries, "retry_after": args.retry_after,
              "use_server_retry_after": True}
    applied = {k: v for k, v in policy.items() if k in supported}
    missing = sorted(set(policy) - applied.keys())
    if missing:
        print(f"WARNING Client unsupported={missing} using library defaults for those options; "
              "gate/step time limits still apply", file=sys.stderr)
    print(f"ECMWF source={args.source_real} client_options={applied}", flush=True)
    return factory(source=args.source_real, model=model, resol=resol, **applied)


class DiskFull(RuntimeError):
    pass


def check_disk(directory):
    floor_mb = int(os.environ.get("ECMWF_MIN_FREE_MB", "512"))
    if floor_mb < 0:
        raise ValueError("ECMWF_MIN_FREE_MB must be nonnegative")
    free_mb = shutil.disk_usage(directory).free // (1024 * 1024)
    if free_mb < floor_mb:
        raise DiskFull(f"Insufficient space at {directory}: {free_mb} MiB free, need {floor_mb} MiB")


def clean_abandoned(root):
    # A matching name alone is insufficient. Only delete managed, unlocked folders.
    for child in root.iterdir():
        if not OWNED_DIR.fullmatch(child.name) or child.is_symlink() or not child.is_dir():
            continue
        marker = child / MARKER
        if marker.is_symlink() or not marker.is_file():
            continue
        try:
            with marker.open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if lock.read(64) == child.name.encode():
                    shutil.rmtree(child)
                    print(f"removed interrupted workspace {child.name}")
        except (BlockingIOError, FileNotFoundError):
            continue


@contextmanager
def workspace(role):
    if role not in ("gate", "ingest"):
        raise ValueError(role)
    root = TEMP_ROOT
    if root.is_symlink():
        raise RuntimeError("ECMWF temp root cannot be a symlink")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    clean_abandoned(root)
    check_disk(root)
    job = root / f"{role}-{uuid4().hex}"
    job.mkdir(mode=0o700)
    with (job / MARKER).open("xb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        lock.write(job.name.encode())
        lock.flush()
        try:
            yield job
        finally:
            shutil.rmtree(job)


class StepExpired(BaseException):
    """Escape broad exception handlers inside download libraries."""


class StopIngestion(BaseException):
    def __init__(self, signum):
        self.signum = signum
        super().__init__(signal.Signals(signum).name)


class StopGuard:
    """Defer termination across run-log writes. A step alarm is never a job stop."""
    def __init__(self, seconds):
        self.seconds = seconds
        self.pending = None
        self.interruptible = False
        self.previous = {}

    def _request(self, sig, frame):
        if sig == signal.SIGALRM:
            if self.interruptible and self.pending is None:
                raise StepExpired(f"step exceeded {self.seconds}s")
            return
        if self.pending is None:
            self.pending = sig
            if self.interruptible:
                self.check()

    def check(self):
        if self.pending is not None:
            raise StopIngestion(self.pending)

    def __enter__(self):
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGALRM):
            self.previous[sig] = signal.signal(sig, self._request)
        return self

    def __exit__(self, *exc):
        signal.alarm(0)
        for sig, handler in self.previous.items():
            signal.signal(sig, handler)

    @contextmanager
    def step(self):
        self.check()
        start = time.monotonic()
        try:
            self.interruptible = True
            self.check()
            signal.alarm(self.seconds)
            yield
            # A C extension or downstream bare exception handler may defer the alarm.
            if time.monotonic() - start >= self.seconds:
                raise StepExpired(f"step exceeded {self.seconds}s")
        finally:
            self.interruptible = False
            signal.alarm(0)
        self.check()
