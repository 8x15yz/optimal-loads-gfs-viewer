#!/usr/bin/env python3
"""Read-only preflight. No imports of the collector (which creates indexes)."""
from __future__ import annotations
import argparse
from importlib.metadata import version, PackageNotFoundError
import inspect
import os
from pathlib import Path
import shutil
import sys


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--probe", action="store_true", help="also ping Mongo and list one S3 prefix")
    args = parser.parse_args()
    errors = []
    print(f"Python {sys.version.split()[0]}")
    for name in ("boto3", "botocore", "ecmwf-opendata", "multiurl", "pymongo"):
        try:
            print(name, version(name))
        except PackageNotFoundError:
            errors.append(f"not installed: {name}")
    for module in ("deploy/weather_scheduler.py", "get_variables/emcwf/backfill_bridge.py",
                   "get_variables/emcwf/backfill_worker.py", "fastapi-inventory/app/backfill_queue.py"):
        if not Path(module).is_file():
            errors.append(f"missing C scheduler module: {module}")
    for tool in ("flock", "timeout"):
        if not shutil.which(tool):
            errors.append(f"missing {tool}")
    if not sys.platform.startswith("linux"):
        errors.append("requires Linux signals and file locks")
    if not os.getenv("MONGO_URI"):
        errors.append("MONGO_URI missing")
    if os.getenv("ECMWF_LOCAL_STORAGE_MODE", "temp") not in ("temp", "legacy"):
        errors.append("invalid ECMWF_LOCAL_STORAGE_MODE")
    try:
        minimum = int(os.getenv("ECMWF_MIN_FREE_MB", "512"))
        stale = int(os.getenv("INGESTION_STALE_MINUTES", "30"))
        size = int(os.getenv("ECMWF_MIN_GRIB_BYTES", "10000"))
        free = shutil.disk_usage("get_variables/emcwf").free // 1048576
        print(f"disk={free}MiB minimum={minimum}MiB control_stale={stale}m min_grib={size}B")
        if free < minimum or minimum < 0 or size < 100 or stale <= 0:
            errors.append("disk threshold or numeric settings invalid")
        if stale <= 5:
            print("WARNING control stale interval <= step timeout")
    except (ValueError, OSError):
        errors.append("check project directory or numeric environment variables")
    if not os.access("get_variables/emcwf", os.W_OK):
        errors.append("collector folder is not writable")
    if errors:
        for error in errors:
            print("ERROR", error, file=sys.stderr)
        return 1
    from ecmwf.opendata import Client
    import boto3
    from botocore.config import Config
    from pymongo import MongoClient
    supported = inspect.signature(Client).parameters
    missing = sorted({"maximum_retries", "retry_after", "use_server_retry_after"} - supported.keys())
    if missing:
        print(f"WARNING Client unsupported={missing}. Outer gate and step deadlines remain active.")
    else:
        print("Client retry options supported (3, 30s, server Retry-After enabled)")
    if args.probe:
        from contextlib import closing
        with MongoClient(os.environ["MONGO_URI"], serverSelectionTimeoutMS=8000,
                         socketTimeoutMS=8000, connectTimeoutMS=8000) as client:
            db = client[os.getenv("MONGO_DB", "optimal_loads")]
            db.command("ping")
            for var, default in (("MONGO_COL","assets_metadata"), ("MONGO_DIR_COL","directories"),
                                 ("MONGO_BACKFILL_COL","ingestion_backfill_queue"),
                                 ("MONGO_RUNS_COL","ingestion_runs"), ("MONGO_CONTROL_COL","ingestion_control")):
                db[os.getenv(var, default)].find_one({}, {"_id": 1})
        print("Mongo ping + read OK")
        s3 = boto3.client("s3", region_name=os.getenv("AWS_REGION", "ap-northeast-2"),
                          config=Config(connect_timeout=8, read_timeout=10, retries={"total_max_attempts": 2}))
        bucket = os.getenv("S3_BUCKET", "optimal-loads")
        page = s3.list_objects_v2(Bucket=bucket, Prefix="ecmwf/ifs/fc/", MaxKeys=10)
        print("S3 list OK")
        obj = next((o for o in page.get("Contents", []) if o.get("Size", 0) >= 4), None)
        if obj:
            result = s3.get_object(Bucket=bucket, Key=obj["Key"], Range="bytes=0-3")
            with closing(result["Body"]) as body:
                if len(body.read(4)) != 4:
                    raise IOError("short range read")
            print("S3 sample range read OK")
        else:
            print("WARNING no sample object for range read")
    print("Preflight passed. No writes attempted.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        # Do not echo URI, access keys or connection strings.
        print("Preflight failed:", type(exc).__name__, file=sys.stderr)
        sys.exit(1)
