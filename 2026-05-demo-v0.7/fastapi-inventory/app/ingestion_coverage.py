# app/ingestion_coverage.py - 수집 커버리지 대시보드 (회차 × 변수 그리드)
"""
회차(run_time_utc) × 변수 그리드로 날짜별 수집 상태를 보여주는 페이지.

- 예상 회차를 코드에서 생성해서 문서가 아예 없는 칸은 missing으로 표시
- running인데 updated_at이 STALE_MINUTES 이상 갱신 안 된 건 stale로 표시
- attempts[].trigger / trigger_last가 REPLAY_TRIGGERS에 해당하면 백필/수동 재수집(↺) 표시
- 셀 클릭 시 최근 시도 이력·카운터·에러 표시

라우트
- GET /ingestion/coverage          : HTML 페이지
- GET /api/ingestion/coverage      : 같은 내용 JSON
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from app.ingestion_access import operator
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.db import get_ingestion_runs_collection

templates = Jinja2Templates(directory="app/templates")
router = APIRouter(tags=["ingestion"], dependencies=[Depends(operator)])

# ==================== 설정 ====================

# 소스별 기대 변수·회차·가용 지연시간
# ready_lag_hours: 회차 시각 + 이 시간이 지나도 레코드가 없으면 missing (그 전이면 pending)
SOURCES: Dict[str, Dict[str, Any]] = {
    "ecmwf": {
        "label": "ECMWF IFS",
        "variables": ["10u", "10v", "mwd", "mwp", "swh"],
        "cycles": [0, 6, 12, 18],
        "ready_lag_hours": int(os.getenv("ECMWF_READY_LAG_HOURS", "12")),
    },
    "noaa": {
        "label": "NOAA GFS",
        "variables": ["DIRPW", "HTSGW", "PERPW", "UGRD", "VGRD", "WDIR", "WIND"],
        "cycles": [0, 6, 12, 18],
        "ready_lag_hours": int(os.getenv("NOAA_READY_LAG_HOURS", "8")),
    },
}

STALE_MINUTES = int(os.getenv("INGESTION_STALE_MINUTES", "90"))

# 정기 수집(cron)이 아닌 재수집으로 볼 trigger 값
REPLAY_TRIGGERS = {
    t.strip().lower()
    for t in os.getenv("INGESTION_REPLAY_TRIGGERS", "backfill,manual,retry,rerun").split(",")
    if t.strip()
}

MAX_ATTEMPTS_IN_DETAIL = 10
MAX_ERRORS_PER_ATTEMPT = 5
MAX_ERROR_CHARS = 600

# 요약 표시 순서 (문제 상태 먼저)
STATUS_ORDER = ["missing", "stale", "failed", "partial", "running", "pending", "success"]
ISSUE_STATUSES = {"missing", "stale", "failed", "partial", "unknown"}

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


# ==================== 유틸 ====================

def _as_utc(v: Any) -> Optional[datetime]:
    """datetime / ISO 문자열 → aware UTC datetime"""
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if isinstance(v, str) and v.strip():
        s = v.strip().replace("Z", "+00:00")
        try:
            d = datetime.fromisoformat(s)
        except ValueError:
            return None
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    return None


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fmt(v: Any) -> str:
    dt = _as_utc(v)
    if dt is not None:
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    return "" if v is None else str(v)


def _jsonable(v: Any) -> Any:
    """Mongo 문서 → JSON 직렬화 가능 형태 (datetime, ObjectId 등 처리)"""
    if isinstance(v, datetime):
        return _fmt(v)
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if v is None or isinstance(v, (str, int, float, bool)):
        return v
    return str(v)


def _norm_trigger(v: Any) -> str:
    return str(v or "").strip().lower()


def _expected_runs(start: datetime, now: datetime, cycles: List[int]) -> List[datetime]:
    """start ~ now 사이에 존재해야 하는 회차 목록"""
    out: List[datetime] = []
    t = start.replace(minute=0, second=0, microsecond=0)
    while t <= now:
        if t.hour in cycles:
            out.append(t)
        t += timedelta(hours=1)
    return out


# ==================== 셀 구성 ====================

def _norm_attempt(a: Dict[str, Any]) -> Dict[str, Any]:
    errors = a.get("errors") or []
    if not isinstance(errors, list):
        errors = [errors]
    return {
        "trigger": a.get("trigger") or "",
        "status": a.get("status") or "",
        "started_at": _fmt(a.get("started_at")),
        "finished_at": _fmt(a.get("finished_at")),
        "duration_sec": a.get("duration_sec"),
        "counters": _jsonable(a.get("counters")) if a.get("counters") else None,
        "errors": [str(_jsonable(e))[:MAX_ERROR_CHARS] for e in errors[:MAX_ERRORS_PER_ATTEMPT]],
        "errors_total": len(errors),
    }


def _cell_from_doc(doc: Dict[str, Any], now: datetime) -> Dict[str, Any]:
    raw = str(doc.get("status") or "unknown").lower()
    status = raw
    updated = _as_utc(doc.get("updated_at"))
    stale_for_min: Optional[int] = None
    if raw == "running" and updated is not None:
        idle = now - updated
        if idle > timedelta(minutes=STALE_MINUTES):
            status = "stale"
            stale_for_min = int(idle.total_seconds() // 60)

    attempts = [a for a in (doc.get("attempts") or []) if isinstance(a, dict)]
    attempts_cnt = doc.get("attempts_cnt")
    if attempts_cnt is None:
        attempts_cnt = len(attempts)

    triggers = {_norm_trigger(a.get("trigger")) for a in attempts}
    triggers.add(_norm_trigger(doc.get("trigger_last") or doc.get("trigger")))
    triggers.discard("")
    replayed = bool(triggers & REPLAY_TRIGGERS)

    detail = {
        "raw_status": raw,
        "stale_for_min": stale_for_min,
        "attempts_cnt": int(attempts_cnt),
        "triggers_seen": sorted(triggers),
        "trigger_last": doc.get("trigger_last") or doc.get("trigger") or "",
        "started_at_last": _fmt(doc.get("started_at_last") or doc.get("started_at")),
        "finished_at_last": _fmt(doc.get("finished_at_last") or doc.get("finished_at")),
        "duration_sec_last": doc.get("duration_sec_last"),
        "updated_at": _fmt(doc.get("updated_at")),
        "stream": doc.get("stream") or "",
        "counters_last": _jsonable(doc.get("counters_last") or doc.get("counters")),
        "counters_total": _jsonable(doc.get("counters_total")),
        "attempts": [_norm_attempt(a) for a in attempts],
    }
    return {
        "status": status,
        "attempts": int(attempts_cnt),
        "replayed": replayed,
        "detail": detail,
    }


def assemble_coverage(
    source: str,
    docs: List[Dict[str, Any]],
    start: datetime,
    now: datetime,
    only_issues: bool = False,
) -> Dict[str, Any]:
    """runs 문서 목록 → 회차 × 변수 그리드 (DB 접근 없는 순수 함수)"""
    cfg = SOURCES[source]
    lag = timedelta(hours=cfg["ready_lag_hours"])

    # 변수 목록: 설정값 순서 유지 + 설정에 없는 실제 변수 뒤에 추가
    base_vars = list(cfg["variables"])
    extra_vars = sorted({d.get("variable") for d in docs if d.get("variable")} - set(base_vars))
    variables = base_vars + extra_vars

    # (run, variable) → 가장 최근 문서
    by_key: Dict[tuple, Dict[str, Any]] = {}
    for d in docs:
        rt = _as_utc(d.get("run_time_utc"))
        var = d.get("variable")
        if rt is None or not var:
            continue
        key = (_iso(rt), var)
        prev = by_key.get(key)
        if prev is None or (_as_utc(d.get("updated_at")) or _EPOCH) > (_as_utc(prev.get("updated_at")) or _EPOCH):
            by_key[key] = d

    run_times = {_iso(t) for t in _expected_runs(start, now, cfg["cycles"])}
    run_times |= {k[0] for k in by_key}

    summary: Dict[str, int] = {s: 0 for s in STATUS_ORDER}
    summary["replayed"] = 0
    rows: List[Dict[str, Any]] = []

    for rt_iso in sorted(run_times, reverse=True):
        rt = _as_utc(rt_iso)
        cells: List[Dict[str, Any]] = []
        for var in variables:
            doc = by_key.get((rt_iso, var))
            if doc is None:
                cell = {
                    "status": "pending" if rt + lag > now else "missing",
                    "attempts": 0,
                    "replayed": False,
                    "detail": None,
                }
            else:
                cell = _cell_from_doc(doc, now)
            cell["variable"] = var
            cell["id"] = f"{source}|{rt_iso}|{var}"
            cells.append(cell)

            summary[cell["status"]] = summary.get(cell["status"], 0) + 1
            if cell["replayed"]:
                summary["replayed"] += 1

        has_issue = any(c["status"] in ISSUE_STATUSES for c in cells)
        if only_issues and not has_issue:
            continue
        rows.append({
            "run_time_utc": rt_iso,
            "date": rt.strftime("%m-%d"),
            "cycle": rt.strftime("%HZ"),
            "cells": cells,
            "ok": sum(c["status"] == "success" for c in cells),
            "due": sum(c["status"] != "pending" for c in cells),
            "has_issue": has_issue,
        })

    # 날짜가 바뀌는 첫 행 표시 (구분선·날짜 라벨용)
    prev_date = None
    for r in rows:
        r["is_day_start"] = r["date"] != prev_date
        prev_date = r["date"]

    return {
        "source": source,
        "label": cfg["label"],
        "variables": variables,
        "rows": rows,
        "summary": summary,
        "ready_lag_hours": cfg["ready_lag_hours"],
    }


# ==================== DB 조회 ====================

async def _fetch_docs(source: str, start: datetime) -> List[Dict[str, Any]]:
    col = await get_ingestion_runs_collection()
    # run_time_utc가 문자열/ datetime 어느 쪽으로 저장돼 있어도 걸리도록 $or
    q = {
        "source": source,
        "$or": [
            {"run_time_utc": {"$gte": _iso(start)}},
            {"run_time_utc": {"$gte": start}},
        ],
    }
    proj = {
        "_id": 0,
        "source": 1,
        "run_time_utc": 1,
        "stream": 1,
        "variable": 1,
        "status": 1,
        "updated_at": 1,
        "attempts_cnt": 1,
        "started_at_last": 1,
        "finished_at_last": 1,
        "duration_sec_last": 1,
        "trigger_last": 1,
        "counters_last": 1,
        "counters_total": 1,
        "attempts": {"$slice": -MAX_ATTEMPTS_IN_DETAIL},
        # legacy
        "started_at": 1,
        "finished_at": 1,
        "counters": 1,
        "trigger": 1,
    }
    return await col.find(q, proj).to_list(length=None)


async def _build_panels(days: int, only_issues: bool, sources: List[str]) -> tuple[datetime, List[Dict[str, Any]]]:
    now = datetime.now(timezone.utc)
    start = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    panels = []
    for source in sources:
        docs = await _fetch_docs(source, start)
        panels.append(assemble_coverage(source, docs, start, now, only_issues))
    return now, panels


# ==================== 라우트 ====================

@router.get("/ingestion/coverage", response_class=HTMLResponse, include_in_schema=False)
async def coverage_page(
    request: Request,
    days: int = Query(7, ge=1, le=60),
    only_issues: bool = Query(False),
):
    now, panels = await _build_panels(days, only_issues, list(SOURCES))

    details = {
        c["id"]: c["detail"]
        for p in panels
        for r in p["rows"]
        for c in r["cells"]
        if c["detail"] is not None
    }
    # <script type="application/json"> 안에 넣으므로 </script> 탈출 방지
    details_json = json.dumps(_jsonable(details), ensure_ascii=False).replace("</", "<\\/")

    return templates.TemplateResponse(
        headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"},
        name="ingestion_coverage.html",
        request=request, context={
            "request": request,
            "active_nav": "ingestion",
            "panels": panels,
            "details_json": details_json,
            "days": days,
            "only_issues": only_issues,
            "generated_at": _fmt(now),
            "stale_minutes": STALE_MINUTES,
            "replay_triggers": sorted(REPLAY_TRIGGERS),
        },
    )


@router.get("/api/ingestion/coverage", include_in_schema=False)
async def api_coverage(
    source: Optional[str] = Query(None, description="ecmwf or noaa (미지정 시 전체)"),
    days: int = Query(7, ge=1, le=60),
    only_issues: bool = Query(False),
):
    sources = [source] if source in SOURCES else list(SOURCES)
    now, panels = await _build_panels(days, only_issues, sources)
    return {
        "generated_at": _iso(now),
        "days": days,
        "stale_minutes": STALE_MINUTES,
        "replay_triggers": sorted(REPLAY_TRIGGERS),
        "sources": _jsonable(panels),
    }
