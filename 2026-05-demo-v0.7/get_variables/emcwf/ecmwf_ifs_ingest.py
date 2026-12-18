#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# emcwf_ifs_ingest.py
"""
ECMWF IFS → GRIB2 + S3 + Mongo assets_metadata (+ derived planned) + directories
+ ✅ ingestion_control (pause/resume + 중복 실행 방지)
+ ✅ ingestion_runs (변수별 run 로그: run_time_utc + variable 1건)

문서 단위:
- ingestion_control: 단일 문서 1개 (_id 고정)
- ingestion_runs: 변수별 1개 (_id = "ecmwf|ifs|fc|<stream>|<var>|run=<ISOZ>")
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import argparse
import os
import ecmwf_runtime as runtime
import sys
import time
from contextlib import closing
from uuid import uuid4

import boto3
from botocore.config import Config
from ecmwf.opendata import Client
from pymongo import ASCENDING, MongoClient, ReturnDocument


# ✅ stale/heartbeat 설정
STALE_MINUTES = int(os.getenv("INGESTION_STALE_MINUTES", "30"))  # stale 기준(분)

# --------------------- 사용자 설정 ---------------------
SOURCE_REAL = "ecmwf"
SOURCE = "ecmwf"
MODEL = "ifs"
RESOL = "0p25"

PRODUCT_CODE = "original"  # (= dataset_code for raw)
TYPE_CODE = "fc"           # forecast (ECMWF request value)
ASSET_TYPE = "forecast"    # raw/forecast metadata type

# ✅ 변수별 stream + product_code
PARAMS = {
    "10u":  {"unit": "m/s", "name_en": "Eastward velocity vector component at 10 m", "stream": "oper", "product_code": "original"},
    "10v":  {"unit": "m/s", "name_en": "Northward velocity vector component at 10 m", "stream": "oper", "product_code": "original"},
    "swh":  {"unit": "m",   "name_en": "Significant height of combined wind waves and swell", "stream": "wave", "product_code": "original"},
    "mwp":  {"unit": "s",   "name_en": "Mean wave period", "stream": "wave", "product_code": "original"},
    "mwd":  {"unit": "degree", "name_en": "Mean wave direction", "stream": "wave", "product_code": "original"},
}

# ✅ 파생 변수(바람) planned 메타 생성용
DERIVED_VARS = {
    "wind_speed_10m": {
        "unit": "m/s",
        "name_en": "10 metre wind speed",
        "depends_on": ["10u", "10v"],
        "method": "sqrt(u^2 + v^2)",
        "product_code": "computed",
    },
    "wind_dir_10m": {
        "unit": "degree",
        "name_en": "10 metre wind direction (meteorological)",
        "depends_on": ["10u", "10v"],
        "method": "wind_dir_deg = (atan2(-u, -v) * 180/pi + 360) % 360",
        "convention": "meteorological_from",
        "product_code": "computed",
    },
}

UTC = timezone.utc

SCRIPT_DIR = Path(__file__).resolve().parent
DATA_ROOT = SCRIPT_DIR / "ecmwf" / MODEL / TYPE_CODE  # 로컬 저장 루트

# --------------------- S3 설정 ---------------------
BUCKET = os.getenv("S3_BUCKET", "optimal-loads")
REGION = os.getenv("AWS_REGION", "ap-northeast-2")
S3_PREFIX_ROOT = f"ecmwf/{MODEL}/{TYPE_CODE}"
MIN_GRIB_BYTES = int(os.getenv("ECMWF_MIN_GRIB_BYTES", "10000"))
if MIN_GRIB_BYTES < 100:
    raise ValueError("ECMWF_MIN_GRIB_BYTES must be >= 100")

# --------------------- Mongo 설정 ---------------------
MONGO_URI = os.getenv("MONGO_URI", "")
MONGO_DB = os.getenv("MONGO_DB", "optimal_loads")

# 기존 메타/디렉토리
MONGO_ASSETS_COL = os.getenv("MONGO_COL", "assets_metadata")
MONGO_DIR_COL = os.getenv("MONGO_DIR_COL", "directories")

# ✅ 제어 + 실행 로그
MONGO_CONTROL_COL = os.getenv("MONGO_CONTROL_COL", "ingestion_control")
MONGO_RUNS_COL = os.getenv("MONGO_RUNS_COL", "ingestion_runs")
CONTROL_DOC_ID = os.getenv("CONTROL_DOC_ID", "ecmwf_ifs_ingestion")

mongo: Optional[MongoClient] = None
assets_col = None
dir_col = None
control_col = None
runs_col = None

# directories 구성 범위(루트)
ROOT_DIR = f"{SOURCE}/{MODEL}/"  # ecmwf/ifs/

if MONGO_URI:
    mongo = MongoClient(MONGO_URI, serverSelectionTimeoutMS=10000, connectTimeoutMS=10000, socketTimeoutMS=30000)
    assets_col = mongo[MONGO_DB][MONGO_ASSETS_COL]
    dir_col = mongo[MONGO_DB][MONGO_DIR_COL]
    control_col = mongo[MONGO_DB][MONGO_CONTROL_COL]
    runs_col = mongo[MONGO_DB][MONGO_RUNS_COL]

    try:
        # assets_metadata
        assets_col.create_index([("natural_key", ASCENDING)], unique=True)
        assets_col.create_index([("valid_time_utc", ASCENDING)])
        assets_col.create_index([("run_time_utc", ASCENDING)])
        assets_col.create_index([("valid_key", ASCENDING)])
        assets_col.create_index([("inventory_directory", ASCENDING), ("name", ASCENDING)])

        # directories
        dir_col.create_index([("parent", ASCENDING), ("name", ASCENDING)])
        dir_col.create_index([("last_modified", ASCENDING)])

        # ingestion_runs
        runs_col.create_index([("run_time_utc", ASCENDING)])
        runs_col.create_index([("variable", ASCENDING)])
        runs_col.create_index([("stream", ASCENDING)])
        runs_col.create_index([("status", ASCENDING)])
        runs_col.create_index([("updated_at", ASCENDING)])
    except Exception:
        pass
else:
    print("⚠️ MONGO_URI 환경변수가 비어있어서 Mongo 기능(assets/directories/control/runs)은 비활성화됩니다.")



# --------------------- 공통 유틸 ---------------------
def parse_utc(s: str) -> datetime:
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)

def iso_z(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

def utc_now() -> datetime:
    return datetime.now(UTC)

def parse_run_hours(s: str) -> set[int]:
    out: set[int] = set()
    for x in s.split(","):
        x = x.strip()
        if not x:
            continue
        out.add(int(x))
    return out


# --------------------- step 스케줄 생성 (IFS 규칙) ---------------------
def build_ifs_steps(run_hour: int, max_step: int) -> list[int]:
    """
    IFS Open Data 규칙:
    - 00Z/12Z: 0~144 by 3, 150~360 by 6
    - 06Z/18Z: 0~144 by 3
    """
    steps: list[int] = []

    if run_hour in (0, 12):
        s1_end = min(144, max_step)
        steps.extend(range(0, s1_end + 1, 3))
        if max_step >= 150:
            s2_end = min(360, max_step)
            steps.extend(range(150, s2_end + 1, 6))

    elif run_hour in (6, 18):
        s1_end = min(144, max_step)
        steps.extend(range(0, s1_end + 1, 3))
    else:
        steps.extend(range(0, max_step + 1, 3))

    return sorted(set(steps))


# --------------------- 로컬 폴더 구조 ---------------------
def get_run_set_dir(run_dt: datetime) -> Path:
    yyyy = run_dt.strftime("%Y")
    mm = run_dt.strftime("%m")
    dd = run_dt.strftime("%d")
    hhZ = f"{run_dt:%H}Z"
    return DATA_ROOT / yyyy / mm / dd / hhZ

def get_out_path(run_set_dir: Path, stream: str, param: str, filename: str) -> Path:
    return run_set_dir / stream / param / filename

def ensure_dirs(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


# --------------------- S3 업로드 ---------------------
def build_s3_key(run_dt: datetime, product_code: str, param: str, filename: str) -> str:
    yyyy = run_dt.strftime("%Y")
    mm = run_dt.strftime("%m")
    dd = run_dt.strftime("%d")
    hhZ = f"{run_dt:%H}Z"
    return f"{S3_PREFIX_ROOT}/{yyyy}/{mm}/{dd}/{hhZ}/{product_code}/{param}/{filename}"

def upload_to_s3(s3_client, local_path: Path, s3_key: str) -> None:
    s3_client.upload_file(
        str(local_path),
        BUCKET,
        s3_key,
        ExtraArgs={"ContentType": "application/x-grib"},
    )


# --------------------- Mongo 키 ---------------------
def build_keys(
    source: str,
    dataset_code: str,
    model: str,
    asset_type: str,
    stream: str,
    param: str,
    run_time: datetime,
    step: int,
    valid_time: datetime,
) -> tuple[str, str]:
    natural_key = (
        f"{dataset_code}|{source}|{model}|{asset_type}|{stream}|{param}"
        f"|run={iso_z(run_time)}|step={step}"
    )
    valid_key = (
        f"{dataset_code}|{source}|{model}|{asset_type}|{stream}|{param}"
        f"|valid={iso_z(valid_time)}"
    )
    return natural_key, valid_key


# --------------------- directories 유틸 ---------------------
def _norm_dir(d: str) -> str:
    d = (d or "").strip().lstrip("/")
    if d and not d.endswith("/"):
        d += "/"
    return d

def _split_dir(d: str) -> Tuple[Optional[str], str]:
    d = _norm_dir(d)
    if not d:
        return None, ""
    parts = [p for p in d.strip("/").split("/") if p]
    if not parts:
        return None, ""
    name = parts[-1]
    if len(parts) == 1:
        return None, name
    parent = "/".join(parts[:-1]) + "/"
    return parent, name

def upsert_directories_from_doc(doc: Dict[str, Any]) -> None:
    if dir_col is None:
        return

    inv_dir = _norm_dir(doc.get("inventory_directory", ""))
    if not inv_dir or not inv_dir.startswith(ROOT_DIR):
        return

    lm = doc.get("created_at")
    if not isinstance(lm, datetime):
        try:
            lm = parse_utc(str(lm))
        except Exception:
            lm = utc_now()

    now = utc_now()
    cur = inv_dir

    while cur and cur.startswith(ROOT_DIR):
        parent, name = _split_dir(cur)

        # 1) 현재 디렉토리 upsert
        dir_col.update_one(
            {"_id": cur},
            {
                "$setOnInsert": {
                    "dir": cur,
                    "parent": parent,
                    "name": name,
                    "children_dirs": [],
                    "created_at": now,
                },
                "$max": {"last_modified": lm},
                "$set": {"updated_at": now},
            },
            upsert=True,
        )

        # 2) 부모 upsert → children add
        if parent and parent.startswith(ROOT_DIR):
            p_parent, p_name = _split_dir(parent)

            dir_col.update_one(
                {"_id": parent},
                {
                    "$setOnInsert": {
                        "dir": parent,
                        "parent": p_parent,
                        "name": p_name,
                        "children_dirs": [],
                        "created_at": now,
                    },
                    "$max": {"last_modified": lm},
                    "$set": {"updated_at": now},
                },
                upsert=True,
            )

            child_name = name + "/"
            dir_col.update_one(
                {"_id": parent},
                {
                    "$addToSet": {"children_dirs": child_name},
                    "$max": {"last_modified": lm},
                    "$set": {"updated_at": now},
                },
            )

        cur = parent


# --------------------- 메타 doc 빌더 ---------------------
def build_raw_doc(
    *,
    source: str,
    dataset_code: str,
    model: str,
    resol: str,
    asset_type: str,
    type_code: str,
    stream: str,
    param: str,
    unit: str,
    name_en: str,
    run_time: datetime,
    step: int,
    valid_time: datetime,
    filename: str,
    local_path: Optional[Path],
    s3_key: Optional[str],
    size_bytes: Optional[int] = None,
) -> dict:
    if size_bytes is None:
        if local_path is None:
            raise ValueError("local_path or size_bytes is required")
        size_bytes = local_path.stat().st_size
    natural_key, valid_key = build_keys(
        source=source,
        dataset_code=dataset_code,
        model=model,
        asset_type=asset_type,
        stream=stream,
        param=param,
        run_time=run_time,
        step=step,
        valid_time=valid_time,
    )

    doc: dict = {
        "source": source,
        "dataset_code": dataset_code,

        "variable": param,
        "name_en": name_en,
        "unit": unit,

        "model": model,
        "type": asset_type,  # "forecast"
        "stream": stream,

        "resolution": {"lon_deg": 0.25, "lat_deg": 0.25},

        # 표시/식별용은 문자열
        "run_time_utc": iso_z(run_time),
        "step_hours": step,
        "valid_time_utc": iso_z(valid_time),

        "year": int(valid_time.strftime("%Y")),
        "month": int(valid_time.strftime("%m")),

        "name": filename,
        "format": "grib2",
        "content_type": "application/x-grib",
        "size_bytes": size_bytes,

        "created_at": utc_now(),

        "natural_key": natural_key,
        "valid_key": valid_key,

        "source_parameters": {
            "ecmwf": {
                "type": type_code,
                "stream": stream,
                "time": f"{run_time:%H}",
                "step": step,
                "param": param,
                "resol": resol,
            }
        },

        # ✅ 인벤토리 구조
        "inventory_directory": f"{source}/{model}/{run_time:%Y/%Y-%m/%Y-%m-%d/%H}Z/{dataset_code}/{param}/",
        "inventory_name": f"{dataset_code}_{param}_{run_time:%Y%m%d_%H}Z_step{step:03}",
    }

    if s3_key:
        doc["s3"] = {"bucket": BUCKET, "region": REGION, "key": s3_key}

    return doc

def build_derived_doc(
    *,
    source: str,
    dataset_code: str,  # "computed"
    model: str,
    resol: str,
    type_code: str,
    stream: str,
    derived_var: str,
    derived_meta: dict,
    run_time: datetime,
    step: int,
    valid_time: datetime,
) -> dict:
    asset_type = "derived"

    natural_key, valid_key = build_keys(
        source=source,
        dataset_code=dataset_code,
        model=model,
        asset_type=asset_type,
        stream=stream,
        param=derived_var,
        run_time=run_time,
        step=step,
        valid_time=valid_time,
    )

    doc: dict = {
        "source": source,
        "dataset_code": dataset_code,

        "variable": derived_var,
        "name_en": derived_meta.get("name_en", derived_var),
        "unit": derived_meta.get("unit", ""),

        "model": model,
        "type": asset_type,  # "derived"
        "stream": stream,

        "resolution": {"lon_deg": 0.25, "lat_deg": 0.25},

        "run_time_utc": iso_z(run_time),
        "step_hours": step,
        "valid_time_utc": iso_z(valid_time),

        "year": int(valid_time.strftime("%Y")),
        "month": int(valid_time.strftime("%m")),

        "created_at": utc_now(),

        "natural_key": natural_key,
        "valid_key": valid_key,

        "derivation": {
            "depends_on": derived_meta.get("depends_on", []),
            "method": derived_meta.get("method", ""),
        },

        "source_parameters": {
            "ecmwf": {
                "type": type_code,
                "stream": stream,
                "time": f"{run_time:%H}",
                "step": step,
                "resol": resol,
            }
        },

        "status": "planned",

        "inventory_directory": f"{source}/{model}/{run_time:%Y/%Y-%m/%Y-%m-%d/%H}Z/{dataset_code}/{derived_var}/",
        "inventory_name": f"{dataset_code}_{derived_var}_{run_time:%Y%m%d_%H}Z_step{step:03}",
    }

    conv = derived_meta.get("convention")
    if conv:
        doc["derivation"]["convention"] = conv

    return doc


# --------------------- Mongo upsert (assets + directories) ---------------------
def upsert_assets(doc: dict) -> None:
    if assets_col is None:
        return
    nk = doc["natural_key"]
    # Write directories first. A failed directory write must not leave a completed asset.
    # Existing computed records may already be materialized. Preserve their status.
    upsert_directories_from_doc(doc)
    if doc["dataset_code"] == PRODUCT_CODE and "s3" in doc:
        values = dict(doc)
        created = values.pop("created_at")
        update = {"$set": values, "$setOnInsert": {"created_at": created}}
    else:
        update = {"$setOnInsert": doc}
    assets_col.update_one({"natural_key": nk}, update, upsert=True)


# --------------------- ingestion_control ---------------------
def ensure_control_doc() -> None:
    """초기 1회 생성 보장(없으면 생성)."""
    if control_col is None:
        return
    now = utc_now()
    control_col.update_one(
        {"_id": CONTROL_DOC_ID},
        {"$setOnInsert": {
            "_id": CONTROL_DOC_ID,
            "enabled": True,
            "running": False,
            "status": "idle",
            "error": None,
            "created_at": now,
            "updated_at": now,

            # ✅ 추가 (운영 안정성)
            "last_started_at": None,
            "last_finished_at": None,
            "last_heartbeat_at": None,
        }},
        upsert=True,
    )

def try_begin_ingestion(worker_id: str) -> bool:
    """
    실행 가능하면:
      enabled=true AND running=false 조건을 만족할 때만 running=true로 바꾸고 시작.
    실행 불가면 False.
    """
    if control_col is None:
        return True  # Mongo 비활성화면 제어도 못하니 그냥 진행(로컬 테스트용)

    ensure_control_doc()
    # ✅ stale 자동 정리 먼저
    recover_stale_running()
    now = utc_now()

    # 1) enabled 확인
    ctl = control_col.find_one({"_id": CONTROL_DOC_ID}, {"enabled": 1, "running": 1})
    if not ctl:
        raise RuntimeError("ingestion_control document disappeared")
    if not ctl.get("enabled", True):
        control_col.update_one(
            {"_id": CONTROL_DOC_ID},
            {"$set": {"status": "paused", "updated_at": now}}
        )
        print("⏸️ ingestion_control.enabled=false → 이번 실행은 스킵합니다.")
        return False

    # 2) running=false일 때만 running=true로 바꾸기(중복 실행 방지)
    updated = control_col.find_one_and_update(
        {"_id": CONTROL_DOC_ID, "enabled": True, "running": False},
        {"$set": {
            "running": True,
            "status": "running",
            "worker_id": worker_id,
            "last_started_at": now,
            "last_heartbeat_at": now,  # ✅ 추가
            "updated_at": now,
            "error": None
        }},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        print("⏭️ 이미 수집이 진행 중(running=true) → 이번 실행은 스킵합니다.")
        return False

    return True

def end_ingestion(worker_id: str, overall: str, err_msg: Optional[str] = None, summary: Optional[dict] = None) -> None:
    """성공/실패 상관없이 running=false로 되돌리고 종료 상태 기록."""
    if control_col is None:
        return
    now = utc_now()
    set_doc: dict = {
        "running": False,
        "status": "idle" if overall in ("success", "partial") else "error",
        "last_finished_at": now,
        "updated_at": now,
    }
    if err_msg:
        set_doc["error"] = err_msg[:1000]
    else:
        set_doc["error"] = None
    if summary:
        set_doc["last_run_summary"] = summary

    control_col.update_one(
        {"_id": CONTROL_DOC_ID, "running": True, "worker_id": worker_id, "recovering": None},
        {"$set": set_doc, "$unset": {"worker_id": ""}},
    )

def recover_stale_running() -> None:
    """
    running=true인데 last_heartbeat_at(또는 last_started_at)이 너무 오래됐으면
    비정상 종료로 간주하고 running=false로 정리.
    """
    if control_col is None:
        return

    now = utc_now()
    cutoff = now - timedelta(minutes=STALE_MINUTES)

    q = {
        "_id": CONTROL_DOC_ID,
        "running": True,
        "$or": [
            {"last_heartbeat_at": {"$lt": cutoff}},
            {"last_heartbeat_at": None, "last_started_at": {"$lt": cutoff}},
        ],
    }

    upd = {
        "$set": {
            "running": False,
            "status": "error",
            "error": f"stale reset: no heartbeat for {STALE_MINUTES} minutes",
            "last_finished_at": now,
            "updated_at": now,
        }
    }

    # Fence the old worker before touching its run. If the second write fails,
    # preserve running + worker_id, so the next cron can resume this recovery.
    old = control_col.find_one_and_update(
        q, {"$set": {"status": "recovering", "recovering": True}},
        return_document=ReturnDocument.BEFORE,
    )
    if not old:
        return
    close_abandoned_attempt(old, upd["$set"]["error"])
    upd["$unset"] = {"worker_id": "", "recovering": ""}
    res = control_col.update_one(
        {"_id": CONTROL_DOC_ID, "worker_id": old.get("worker_id"),
         "running": True, "recovering": True}, upd)
    if res.matched_count:
        print(f"stale running reset (>{STALE_MINUTES}m)")


def close_abandoned_attempt(old, reason):
    # No guesses for records from the previous version or manual gap-fill.
    if runs_col is None or not old.get("worker_id"):
        return
    doc = runs_col.find_one({"worker_id": old["worker_id"], "running": True, "source": SOURCE})
    if not doc:
        return
    attempt = doc["attempts"][-1]
    started = attempt["started_at"]
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    errors = [{"phase": "stale_reset", "message": reason}]
    errors.extend((attempt.get("errors") or [])[:MAX_ERRORS - 1])
    notes = attempt.get("notes") or {}
    finish_var_run_log(
        doc["_id"], attempt["attempt_id"], started_at=started,
        status="partial" if notes.get("completed_steps") else "failed",
        counters=attempt["counters"], errors=errors, notes=notes,
    )


def heartbeat(worker_id: str, note: Optional[str] = None) -> None:
    """실행 중임을 표시(비정상 종료 감지용)."""
    if control_col is None:
        return
    now = utc_now()
    set_doc = {"last_heartbeat_at": now, "updated_at": now}
    if note:
        set_doc["heartbeat_note"] = note  # optional
    result = control_col.update_one(
        {"_id": CONTROL_DOC_ID, "running": True, "worker_id": worker_id, "recovering": None},
        {"$set": set_doc},
    )
    if not result.matched_count:
        raise RuntimeError("ingestion_control ownership lost")

# --------------------- ingestion_runs (변수별 run 로그) ---------------------
MAX_ERRORS = 20

def run_doc_id(run_dt: datetime, stream: str, var: str) -> str:
    return f"{SOURCE}|{MODEL}|{TYPE_CODE}|{stream}|{var}|run={iso_z(run_dt)}"

def make_attempt_id(now: datetime) -> str:
    # Timestamp remains readable; suffix disambiguates immediate retries.
    return now.strftime("%Y-%m-%dT%H:%M:%S.%fZ") + "-" + uuid4().hex[:8]

def is_already_success(run_dt: datetime, stream: str, var: str) -> bool:
    """실데이터 점검 후 동일 성공 로그를 다시 만들지 않기 위한 확인."""
    if runs_col is None:
        return False
    _id = run_doc_id(run_dt, stream, var)
    doc = runs_col.find_one({"_id": _id}, {"status": 1})
    return bool(doc and doc.get("status") == "success")

def start_var_run_log(
    *,
    run_dt: datetime,
    stream: str,
    var: str,
    dataset_code: str,
    max_step: int,
    steps: list[int],
    trigger: str,
    worker_id: Optional[str] = None,
    reconcile: bool = False,
) -> tuple[str, str, datetime]:
    """
    변수별 run 로그 attempt 시작.
    반환: (_id, attempt_id, started_at)
    """
    if runs_col is None:
        now = utc_now()
        return run_doc_id(run_dt, stream, var), make_attempt_id(now), now

    now = utc_now()
    _id = run_doc_id(run_dt, stream, var)
    attempt_id = make_attempt_id(now)

    zero_counters = {"downloaded": 0, "existed": 0, "uploaded": 0, "mongo_written": 0, "failed": 0}
    zero_notes = {"derived_planned_written": 0}

    attempt_doc = {
        "attempt_id": attempt_id,
        "trigger": trigger,
        "status": "running",
        "started_at": now,
        "finished_at": None,
        "duration_sec": None,
        "counters": dict(zero_counters),
        "errors": [],
        "notes": dict(zero_notes),
    }

    # 조회 후 시도 번호가 바뀌면 거부한다. running과 attempt를 한 번에 기록한다.
    prev = runs_col.find_one({"_id": _id}, {"attempts_cnt": 1})
    previous_count = (prev or {}).get("attempts_cnt")
    attempt_doc["attempt_no"] = int(previous_count or 0) + 1
    result = runs_col.update_one(
        {"_id": _id, "attempts_cnt": previous_count},
        {
            "$setOnInsert": {
                "_id": _id,
                "source": SOURCE,
                "model": MODEL,
                "type_code": TYPE_CODE,
                "dataset_code": dataset_code,
                "stream": stream,
                "variable": var,
                "run_time_utc": iso_z(run_dt),
                "created_at": now,
                "counters_total": {"downloaded": 0, "existed": 0, "uploaded": 0, "mongo_written": 0, "failed": 0},
            },
            "$push": {"attempts": attempt_doc},
            "$set": {
                "running": True,
                "status": "running",
                "attempts_cnt": attempt_doc["attempt_no"],
                "attempt_id_last": attempt_id,
                "worker_id": worker_id,
                "trigger_last": trigger,
                "backfill_check": reconcile,
                "schedule": {"max_step": max_step, "steps_cnt": len(steps)},
                "started_at_last": now,
                "finished_at_last": None,
                "duration_sec_last": None,
                "counters_last": dict(zero_counters),
                "notes_last": dict(zero_notes),
                "updated_at": now,
            },
        },
        upsert=prev is None,
    )
    if not result.matched_count and result.upserted_id is None:
        raise RuntimeError(f"Concurrent attempt start: {_id}")
    return _id, attempt_id, now

def update_var_run_log(
    _id: str,
    attempt_id: str,
    *,
    counters: dict,
    notes: dict,
    errors: list[dict],
) -> None:
    """성공·실패 step 모두 마지막 시도의 스냅샷을 기록한다. 누적은 종료 시 한 번만."""
    if runs_col is None:
        return
    result = runs_col.update_one(
        {"_id": _id, "attempt_id_last": attempt_id, "running": True},
        {"$set": {
            "updated_at": utc_now(),
            "counters_last": counters, "attempts.$[a].counters": counters,
            "notes_last": notes, "attempts.$[a].notes": notes,
            "attempts.$[a].errors": errors[-MAX_ERRORS:],
        }},
        array_filters=[{"a.attempt_id": attempt_id}],
    )
    if not result.matched_count:
        raise RuntimeError(f"Run ownership lost: {_id}")


def finish_var_run_log(
    _id: str,
    attempt_id: str,
    *,
    started_at: datetime,
    status: str,
    counters: dict,
    errors: list[dict],
    notes: dict,
) -> None:
    """
    attempt 종료 + 문서 top-level last_* 갱신.
    - counters_total은 "시도 누적"으로 더함(원하면 나중에 정책 바꿔도 됨)
    """
    if runs_col is None:
        return

    now = utc_now()
    dur = int((now - started_at).total_seconds())

    # 마지막 시도의 결과. 재실행에서는 S3 / Mongo 목록도 확인한다.
    upd = {
        "$set": {
            "running": False,
            "status": status,
            "updated_at": now,

            "finished_at_last": now,
            "duration_sec_last": dur,
            "counters_last": counters,
            "notes_last": notes,
            **({"backfill_check": False} if status == "success" else {}),

            # 참고용: 마지막 시도 트리거, started는 start에서 이미 set
        },
        "$inc": {
            "counters_total.downloaded": counters.get("downloaded", 0),
            "counters_total.existed": counters.get("existed", 0),
            "counters_total.uploaded": counters.get("uploaded", 0),
            "counters_total.mongo_written": counters.get("mongo_written", 0),
            "counters_total.failed": counters.get("failed", 0),
        },
        "$unset": {"worker_id": "", "attempt_id_last": ""},
    }

    # attempts 내 해당 attempt 마무리
    upd["$set"].update({
        "attempts.$[a].status": status,
        "attempts.$[a].finished_at": now,
        "attempts.$[a].duration_sec": dur,
        "attempts.$[a].counters": counters,
        "attempts.$[a].notes": notes,
        "attempts.$[a].errors": errors[-MAX_ERRORS:],
    })

    result = runs_col.update_one(
        {"_id": _id, "attempt_id_last": attempt_id, "running": True},
        upd,
        array_filters=[{"a.attempt_id": attempt_id}],
    )
    if not result.matched_count:
        print(f"Ignored attempt already closed or replaced: {_id} {attempt_id}", file=sys.stderr)


# --------------------- run 리스트 생성 ---------------------
def build_run_list(
    *,
    run_utc: Optional[str],
    start_utc: Optional[str],
    end_utc: Optional[str],
    run_hours: set[int],
) -> List[datetime]:
    if run_utc:
        return [parse_utc(run_utc)]

    if not start_utc or not end_utc:
        raise SystemExit("❌ 기간 모드면 --start_utc, --end_utc 둘 다 필요합니다. 또는 RUN_UTC 하나를 주면 됩니다.")

    start_dt = parse_utc(start_utc)
    end_dt = parse_utc(end_utc)

    runs: List[datetime] = []
    t = start_dt
    while t <= end_dt:
        if t.hour in run_hours:
            runs.append(t)
        t += timedelta(hours=6)
    return runs


# --------------------- 회차 × 변수별 실데이터 확인 ---------------------
def valid_grib(path):
    if not path.is_file() or path.is_symlink() or path.stat().st_size < MIN_GRIB_BYTES:
        return False
    with path.open("rb") as handle:
        head = handle.read(4)
        handle.seek(-4, 2)
        return head == b"GRIB" and handle.read(4) == b"7777"


def valid_remote(s3, key, size, etag):
    """Only for orphaned or mismatched objects. A read error is not proof of corruption."""
    if size < MIN_GRIB_BYTES:
        return False
    options = {"IfMatch": etag} if etag else {}
    for byte_range, magic in (("bytes=0-3", b"GRIB"), ("bytes=-4", b"7777")):
        response = s3.get_object(Bucket=BUCKET, Key=key, Range=byte_range, **options)
        with closing(response["Body"]) as body:
            value = body.read(4)
        if len(value) != 4:
            raise IOError(f"short S3 range read: {byte_range}")
        if value != magic:
            return False
    return True


def read_assets(keys):
    if assets_col is None:
        return {}
    fields = {"natural_key": 1, "size_bytes": 1, "s3": 1, "step_hours": 1,
              "run_time_utc": 1, "variable": 1, "dataset_code": 1, "model": 1,
              "type": 1, "stream": 1, "source": 1, "name": 1}
    return {doc["natural_key"]: doc for doc in
            assets_col.find({"natural_key": {"$in": list(keys)}}, fields)}


def filename_for(run, param, step):
    return f"{PRODUCT_CODE}_{param}_{run:%Y%m%d_%H}Z_step{step:03}.grib2"


def raw_doc(run, param, step, size, key):
    meta = PARAMS[param]
    return build_raw_doc(
        source=SOURCE, dataset_code=PRODUCT_CODE, model=MODEL, resol=RESOL,
        asset_type=ASSET_TYPE, type_code=TYPE_CODE, stream=meta["stream"],
        param=param, unit=meta["unit"], name_en=meta["name_en"], run_time=run,
        step=step, valid_time=run + timedelta(hours=step), filename=filename_for(run, param, step),
        local_path=None, s3_key=key, size_bytes=size,
    )


def wind_docs(run, steps):
    return {step: [build_derived_doc(
        source=SOURCE, dataset_code="computed", model=MODEL, resol=RESOL,
        type_code=TYPE_CODE, stream="oper", derived_var=name, derived_meta=meta,
        run_time=run, step=step, valid_time=run + timedelta(hours=step),
    ) for name, meta in DERIVED_VARS.items()] for step in steps}


def missing_wind(run, steps):
    if assets_col is None:
        return {}
    docs = wind_docs(run, steps)
    existing = read_assets(d["natural_key"] for group in docs.values() for d in group)
    return {step: [d for d in group if d["natural_key"] not in existing]
            for step, group in docs.items()}


def list_snapshot(s3, run, param, steps):
    """List one prefix and query indexed natural keys once per variable/pass."""
    if s3 is None:
        return {}, set()
    prefix = build_s3_key(run, PRODUCT_CODE, param, "")
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=prefix)
    objects = {item["Key"]: item for page in pages for item in page.get("Contents", [])}
    expected = {}
    for step in steps:
        key = prefix + filename_for(run, param, step)
        if key in objects:
            expected[step] = raw_doc(run, param, step, objects[key]["Size"], key)
    docs = read_assets(d["natural_key"] for d in expected.values()) if expected else {}
    verified = set()
    fields = ("size_bytes", "step_hours", "run_time_utc", "variable", "dataset_code",
              "model", "type", "stream", "source", "name")
    for step, want in expected.items():
        got = docs.get(want["natural_key"]) or {}
        if (want["size_bytes"] >= MIN_GRIB_BYTES and all(got.get(k) == want[k] for k in fields)
                and all((got.get("s3") or {}).get(k) == v for k, v in want["s3"].items())):
            verified.add(step)
    return objects, verified


def fetch_file(client, run, stream, param, step, tmp, target):
    client.retrieve(
        date=run.date(), type=TYPE_CODE, stream=stream, time=f"{run:%H}",
        step=step, param=param, target=str(tmp),
    )
    if not valid_grib(tmp):
        raise ValueError("invalid GRIB size or header/trailer")
    tmp.replace(target)


class VariablePass:
    """One normal pass or a single targeted retry. Only one open attempt at a time."""
    def __init__(self, job, run, param, steps, maximum, wind, retry=None):
        self.job = job
        self.run, self.param, self.steps = run, param, steps
        self.maximum = maximum
        self.stream = PARAMS[param]["stream"]
        self.wind = wind if param in ("10u", "10v") else {}
        self.retry = retry
        self.phase, self.step = "inventory", None
        self.owned_local = False
        self.errors = []
        self.counts = dict(downloaded=0, existed=0, uploaded=0, mongo_written=0, failed=0)
        self.notes = dict(derived_planned_written=0, verified_existing_steps=0,
                          metadata_repaired=0, processed_steps=0, completed_steps=0,
                          failed_steps=[], pass_no=2 if retry is not None else 1)
        self.completed = set()
        self.failed = set()

    def status(self):
        if len(self.completed) == len(self.steps):
            return "success"
        return "partial" if self.completed else "failed"

    def sync_notes(self):
        self.notes.update(completed_steps=len(self.completed), failed_steps=sorted(self.failed),
                          remaining_steps=sorted(set(self.steps) - self.completed))

    def can_retry(self):
        return time.monotonic() + self.job.args.step_timeout_seconds + 30 < self.job.deadline

    def run_pass(self):
        job = self.job
        job.guard.check()
        label = f"run={iso_z(self.run)} var={self.param} pass={self.notes['pass_no']}"
        heartbeat(job.worker, f"inventory {label}")
        self.objects, self.verified = list_snapshot(job.s3, self.run, self.param, self.steps)
        self.completed = {s for s in self.verified if not self.wind.get(s)}
        self.notes["verified_existing_steps"] = len(self.verified)
        if self.retry is not None and (job.s3 is None or assets_col is None):
            # Without both inventories, retain the first pass's local success set.
            self.completed.update(set(self.steps) - self.retry)
        if (self.status() == "success" and
                is_already_success(self.run, self.stream, self.param)):
            print(f"SKIP verified {label} steps={len(self.steps)}")
            return set()
        targets = set(self.steps) if self.retry is None else self.retry
        todo = sorted(targets - self.completed)
        if self.retry is not None and todo and not self.can_retry():
            print(f"retry deferred: time budget {label}")
            return set(self.steps) - self.completed

        job.guard.check()
        log_id, attempt_id, started = start_var_run_log(
            run_dt=self.run, stream=self.stream, var=self.param, dataset_code=PRODUCT_CODE,
            max_step=self.maximum, steps=self.steps, trigger=job.args.trigger, worker_id=job.worker,
            reconcile=job.auto_backfill,
        )
        job.open_attempt = True
        try:
            job.guard.check()
            print(f"START {label} expected={len(self.steps)} verified={len(self.verified)} todo={len(todo)}")
            for index, step in enumerate(todo, 1):
                job.guard.check()
                if self.retry is not None and not self.can_retry():
                    self.notes["retry_deferred"] = True
                    break
                self.step = step
                self.do_step()
                self.notes.update(processed_steps=index, last_step=step)
                self.sync_notes()
                update_var_run_log(log_id, attempt_id, counters=self.counts,
                                   notes=self.notes, errors=self.errors)
                message = (f"{label} step={step} processed={index}/{len(todo)} "
                           f"complete={len(self.completed)}/{len(self.steps)} failed={len(self.failed)}")
                heartbeat(job.worker, message)
                if index == 1 or index % 10 == 0 or index == len(todo) or step in self.failed:
                    print(f"[{iso_z(utc_now())}] {message}")
                self.step = None
                self.phase = "between_steps"
                job.guard.check()
                time.sleep(job.args.sleep)
            job.guard.check()
        except BaseException as exc:
            self.notes["interrupted"] = True
            reason = {"phase": "interrupted", "step": self.step,
                      "message": f"{self.phase} {type(exc).__name__}: {exc}"[:500]}
            self.errors = [reason] + self.errors[:MAX_ERRORS - 1]
            raise
        finally:
            self.sync_notes()
            finish_var_run_log(log_id, attempt_id, started_at=started, status=self.status(),
                               counters=self.counts, notes=self.notes, errors=self.errors)
            job.open_attempt = False
            job.results[(self.run, self.param)] = self.status()
        heartbeat(job.worker, f"done {label} status={self.status()}")
        print(f"VAR Done {label} status={self.status()} counters={self.counts}")
        return set(self.steps) - self.completed

    def do_step(self):
        job, step = self.job, self.step
        name = filename_for(self.run, self.param, step)
        tmp = job.work / (name + ".part")
        path = job.work / name
        if job.args.storage_mode == "legacy":
            path = get_out_path(get_run_set_dir(self.run), self.stream, self.param, name)
        self.phase = "prepare"
        try:
            with job.guard.step():
                self.store_step(path, tmp)
            self.completed.add(step)
        except runtime.DiskFull:
            raise
        except (runtime.StepExpired, Exception) as exc:
            self.failed.add(step)
            self.counts["failed"] += 1
            kind = "timeout" if isinstance(exc, runtime.StepExpired) else self.phase
            message = f"{self.phase} {type(exc).__name__}: {exc}"[:500]
            self.errors.append({"phase": kind, "step": step, "message": message})
            print(f"STEP ERROR {iso_z(self.run)} {self.param} step={step} {message}", file=sys.stderr)
        finally:
            # Cleanup is outside the interruptible section. Never remove --no_s3 outputs.
            tmp.unlink(missing_ok=True)
            if job.s3 is not None and path.parent == job.work:
                path.unlink(missing_ok=True)
            elif job.s3 is not None and self.owned_local:
                path.unlink(missing_ok=True)
            self.owned_local = False

    def store_step(self, path, tmp):
        job, step, run, param = self.job, self.step, self.run, self.param
        key = build_s3_key(run, PRODUCT_CODE, param, path.name) if job.s3 is not None else None
        if step not in self.verified:
            stored = self.objects.get(key)
            self.phase = "s3_verify"
            if stored and valid_remote(job.s3, key, stored["Size"], stored.get("ETag")):
                size = stored["Size"]
                repair = True
            else:
                repair = False
                self.phase = "retrieve"
                ensure_dirs(path.parent)
                runtime.check_disk(path.parent)
                if path.is_symlink():
                    raise ValueError("refusing local file symlink")
                if valid_grib(path):
                    self.counts["existed"] += 1
                else:
                    fetch_file(job.client, run, self.stream, param, step, tmp, path)
                    self.owned_local = True
                    self.counts["downloaded"] += 1
                size = path.stat().st_size
                if job.s3 is not None:
                    self.phase = "s3"
                    # Single synchronous request: a timed-out transfer has no background uploader.
                    with path.open("rb") as data:
                        job.s3.put_object(Bucket=BUCKET, Key=key, Body=data,
                                          ContentType="application/x-grib")
                    self.owned_local = True
                    self.counts["uploaded"] += 1
            self.phase = "mongo"
            if assets_col is not None:
                upsert_assets(raw_doc(run, param, step, size, key))
                self.counts["mongo_written"] += 1
                if repair:
                    self.notes["metadata_repaired"] += 1

        self.phase = "derived"
        missing = self.wind.get(step)
        while missing:
            doc = missing[-1]
            doc["created_at"] = utc_now()
            upsert_assets(doc)
            missing.pop()
            self.counts["mongo_written"] += 1
            self.notes["derived_planned_written"] += 1


class Job:
    def __init__(self, args, guard, worker, deadline, work):
        self.args, self.guard, self.worker = args, guard, worker
        self.work, self.deadline = work, deadline
        self.auto_backfill = (
            args.trigger == "cron" and not args.test_mode and not args.no_s3 and not args.no_mongo
            and args.max_step is None and args.max_step_long == 360 and args.max_step_short == 144
            and os.getenv("IFS_AUTO_BACKFILL") == "1"
        )
        self.results = {}
        self.open_attempt = False
        self.client = runtime.make_client(Client, args, MODEL, RESOL)
        self.s3 = None
        if not args.no_s3:
            self.s3 = boto3.client("s3", region_name=REGION, config=Config(
                connect_timeout=8, read_timeout=30, retries={"mode": "standard", "total_max_attempts": 3}
            ))

    def collect(self, run):
        maximum = self.args.max_step
        if maximum is None:
            maximum = self.args.max_step_long if run.hour in (0, 12) else self.args.max_step_short
        steps = build_ifs_steps(run.hour, maximum)
        if not steps:
            raise ValueError("empty forecast step list")
        print(f"ECMWF RUN {iso_z(run)} steps={len(steps)} mode={self.args.storage_mode}")
        wind = missing_wind(run, steps) if set(PARAMS) & {"10u", "10v"} else {}
        pending = {}
        for param in PARAMS:
            first = VariablePass(self, run, param, steps, maximum, wind)
            remaining = first.run_pass()
            self.results[(run, param)] = first.status()
            if remaining:
                pending[param] = remaining
        # One pass only. Refresh both inventories, including ambiguous S3/Mongo failures.
        for param, remaining in pending.items():
            retry = VariablePass(self, run, param, steps, maximum, wind, retry=remaining)
            if not retry.can_retry():
                print(f"retry deferred: insufficient budget run={iso_z(run)} var={param}")
                break
            pending[param] = retry.run_pass()
            self.results[(run, param)] = retry.status()
        return {var: steps for var, steps in pending.items() if steps}


def main():
    ap = argparse.ArgumentParser(
        description="ECMWF IFS → GRIB2 + S3 + Mongo metadata (+ derived planned) + directories + ingestion_control + ingestion_runs"
    )

    ap.add_argument("--test_mode", action="store_true", help="테스트 모드: 커서 기반으로 RUN_UTC 1개만 실행")
    ap.add_argument("--test_cursor_start", default="2025-01-01T00:00:00Z", help="테스트 시작 RUN_UTC")
    ap.add_argument("--test_max_runs", type=int, default=1, help="한 번 실행에서 처리할 run 개수(기본 1)")


    ap.add_argument("RUN_UTC", nargs="?", help="런 시각 예: 2025-12-16T00:00:00Z")
    ap.add_argument("--start_utc", help="기간 시작(UTC) 예: 2025-07-01T00:00:00Z")
    ap.add_argument("--end_utc", help="기간 끝(UTC) 예: 2025-11-30T18:00:00Z")
    ap.add_argument("--run_hours", default="0,6,12,18",
                    help="실행할 런 시각(UTC hour) 콤마구분. 예: 0,12 또는 6,18 또는 0,6,12,18")

    ap.add_argument("--max_step_long", type=int, default=360, help="00/12 런 max_step (기본 360)")
    ap.add_argument("--max_step_short", type=int, default=144, help="06/18 런 max_step (기본 144)")
    ap.add_argument("--max_step", type=int, default=None, help="단일 RUN에서 max_step 강제 (기존 호환)")

    ap.add_argument("--sleep", type=float, default=0.2, help="요청 간 sleep(초)")
    ap.add_argument("--no_s3", action="store_true", help="S3 업로드 비활성화")
    ap.add_argument("--no_mongo", action="store_true", help="Mongo 메타 저장 비활성화(assets+directories+control+runs 모두)")
    ap.add_argument("--trigger", default="cron", help="trigger 값(기본 cron)")

    runtime.add_source_args(ap, SOURCE_REAL)
    ap.add_argument("--step_timeout_seconds", type=runtime.positive, default=300)
    ap.add_argument("--budget_seconds", type=runtime.positive, default=5400,
                    help="Gate 포함 재시도 판단용 예산(초). 전체 종료는 외부 timeout이 수행")
    ap.add_argument("--storage_mode", choices=["legacy", "temp"],
                    default=os.getenv("ECMWF_LOCAL_STORAGE_MODE", "legacy"))
    args = ap.parse_args()
    if args.storage_mode not in ("legacy", "temp") or args.sleep < 0:
        ap.error("invalid storage mode or negative sleep")
    if args.no_s3:
        args.storage_mode = "legacy"
    if args.no_mongo:
        global assets_col, dir_col, control_col, runs_col
        assets_col = dir_col = control_col = runs_col = None
    elif control_col is None and not args.no_s3:
        ap.error("MONGO_URI is empty. For intentional S3-only use, specify --no_mongo.")
    if control_col is not None and args.step_timeout_seconds >= STALE_MINUTES * 60:
        print("WARNING step timeout reaches control stale interval. Check INGESTION_STALE_MINUTES.")
    with runtime.StopGuard(args.step_timeout_seconds) as guard:
        try:
            run_ingestion(args, guard)
        except runtime.StopIngestion as exc:
            raise SystemExit(128 + exc.signum) from None


def run_ingestion(args, guard):
    worker = uuid4().hex
    start = float(os.environ.get("ECMWF_GATE_STARTED_MONOTONIC", time.monotonic()))
    deadline = start + args.budget_seconds
    guard.check()
    if not try_begin_ingestion(worker):
        return
    results = {}
    total = 0
    current = None
    job = None
    overall, reason = "failed", None
    try:
        guard.check()
        if args.test_mode:
            # step=0만
            args.max_step = 0

            # 커서 읽기(없으면 start로 초기화)
            if control_col is not None:
                ctl = control_col.find_one({"_id": CONTROL_DOC_ID}, {"test_cursor_run_utc": 1})
                cur = (ctl or {}).get("test_cursor_run_utc") or args.test_cursor_start
            else:
                cur = args.test_cursor_start

            run_list = []
            cur_dt = parse_utc(cur)
            for _ in range(args.test_max_runs):
                run_list.append(cur_dt)
                cur_dt = cur_dt + timedelta(hours=6)

            # 커서 저장(다음 실행을 위해)
            if control_col is not None:
                control_col.update_one(
                    {"_id": CONTROL_DOC_ID},
                    {"$set": {"test_cursor_run_utc": iso_z(cur_dt), "updated_at": utc_now()}},
                    upsert=True,
                )

        else:
            run_hours = parse_run_hours(args.run_hours)
            run_list = build_run_list(
                run_utc=args.RUN_UTC,
                start_utc=args.start_utc,
                end_utc=args.end_utc,
                run_hours=run_hours,
            )

        total = len(PARAMS) * len(run_list)
        with runtime.workspace("ingest") as work:
            job = Job(args, guard, worker, deadline, work)
            results = job.results
            for run in run_list:
                current = iso_z(run)
                pending = job.collect(run)
                # The scheduler opts in. Never enqueue a replay, test or reduced step schedule.
                if job.auto_backfill and pending:
                    try:
                        from backfill_bridge import register_pending
                        print("backfill enqueue", register_pending(mongo[MONGO_DB], current, pending))
                    except Exception as err:
                        # The completed attempt already records notes_last.remaining_steps.
                        # Reconciliation by the next worker can safely replay this insert.
                        print(f"backfill enqueue failed run={current} {type(err).__name__}",
                              file=sys.stderr)
            guard.check()
        guard.check()
        overall = ("success" if all(s == "success" for s in results.values()) else
                   "failed" if all(s == "failed" for s in results.values()) else "partial")
    except BaseException as exc:
        reason = f"{type(exc).__name__}: {exc}"
        print(f"[{iso_z(utc_now())}] interrupted run={current} {reason}", file=sys.stderr)
        raise
    finally:
        summary = dict(run_time_utc=current, overall=overall, vars_total=total,
                       vars_success=sum(s == "success" for s in results.values()),
                       vars_failed=sum(s != "success" for s in results.values()))
        if job is not None and job.open_attempt:
            print("Attempt close unconfirmed; retain worker lease for stale recovery", file=sys.stderr)
        else:
            end_ingestion(worker, overall=overall, err_msg=reason, summary=summary)
    if overall == "failed":
        raise SystemExit(2)
    if overall == "partial":
        raise SystemExit(3)


if __name__ == "__main__":
    main()
