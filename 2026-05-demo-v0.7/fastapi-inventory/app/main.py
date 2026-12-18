# main.py
from __future__ import annotations

import os
import re
import json
import math
from datetime import datetime, timezone
from typing import Optional, Any, Dict, List

from dotenv import load_dotenv
from fastapi import FastAPI, Request, Query, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.cors import CORSMiddleware
from app.ingestion_backfill import router as backfill_router
from app.ingestion import router as ingestion_router
from app.ingestion_coverage import router as coverage_router

from app.db import get_assets_collection, get_directories_collection, get_s100_assets_collection
from app.api import router as api_router, meta_router, s100_router
from app.latest import latest_router
from app.monitoring import router as monitoring_router
from app.request_logging import RequestLogMiddleware, request_logging_lifespan

from urllib.parse import quote
from fastapi.responses import HTMLResponse, PlainTextResponse

load_dotenv()

APP_TITLE = "BlueMap Weather Service API"
APP_VERSION = "1.0.0"
templates = Jinja2Templates(directory="app/templates")


templates.env.filters["urlencode"] = lambda v: quote(v or "")

# (optional) start path shown at the /inventory root
ROOT_DIR = os.getenv("INVENTORY_ROOT_DIR", "/")

APP_DESCRIPTION = """
Provides NOAA GFS Wave gridded marine weather data (wave, wind, current) as JSON.

**Endpoint**: `GET /api/griddata`

- Source / dataset / model are fixed: `noaa` / `original` / `gfs`
- Select exactly one variable (`DIRPW`, `HTSGW`, `PERPW`, `UGRD`, `VGRD`, `WDIR`, `WIND`)
- Valid run times: 00:00, 06:00, 12:00, 18:00 UTC
- Area: center point (`lat`, `lon`) + `buffer_km`
- Data indexing: row-major, bottom-up (south → north)
"""

app = FastAPI(
    lifespan=request_logging_lifespan,
    title=APP_TITLE,
    version=APP_VERSION,
    description=APP_DESCRIPTION,
    terms_of_service="https://weather-api.bmap.kr/guide/terms/usage-terms-v1.0.pdf",
    contact={"name": "BlueMap", "email": "hjk@bluemap.dev"},
    license_info={
        "name": "Usage Terms and Conditions",
        "url": "https://weather-api.bmap.kr/guide/terms/usage-terms-v1.0.pdf",
    },
    openapi_tags=[{"name": "weather service", "description": "Gridded marine weather data (NOAA GFS Wave)"}],
)

app.mount("/guide", StaticFiles(directory="app/templates/static/guide"), name="guide")
app.mount("/svgs", StaticFiles(directory="app/templates/svgs"), name="svgs")


@app.get("/ko", response_class=HTMLResponse, include_in_schema=False)
async def root_ko(request: Request):
    return templates.TemplateResponse(
        "guide/index_ko.html",
        {
            "request": request,
            "active_nav": "manual",
            "show_lang_switch": True,
            "lang_switch_href": "/",
            "lang_switch_label": "EN",
            "lang_switch_aria": "Switch to English",
        },
    )


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def root_en(request: Request):
    return templates.TemplateResponse(
        "guide/index_en.html",
        {
            "request": request,
            "active_nav": "manual",
            "show_lang_switch": True,
            "lang_switch_href": "/ko",
            "lang_switch_label": "KO",
            "lang_switch_aria": "Switch to Korean",
            "show_pdf_manual": True,
        },
    )


# Public API (documented in /docs)
app.include_router(api_router)

# Internal / legacy routers: still served, but hidden from /docs (not part of the service specification)
app.include_router(backfill_router, include_in_schema=False)
app.include_router(ingestion_router, include_in_schema=False)
app.include_router(coverage_router, include_in_schema=False)
app.include_router(meta_router, include_in_schema=False)
app.include_router(s100_router, include_in_schema=False)
app.include_router(latest_router, include_in_schema=False)
app.include_router(monitoring_router, include_in_schema=False)


# ---- CORS ----
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(RequestLogMiddleware)

# =========================================================
# NOAA Index 스타일 helper
# =========================================================

def _norm_path(p: str) -> str:
    p = (p or "/").strip()
    if not p.startswith("/"):
        p = "/" + p
    if p != "/" and p.endswith("/"):
        p = p[:-1]
    return p


def _parent_path(p: str) -> Optional[str]:
    p = _norm_path(p)
    if p == "/":
        return None
    parts = p.strip("/").split("/")
    if len(parts) <= 1:
        return "/"
    return "/" + "/".join(parts[:-1])


def _human_size(n: Optional[int]) -> Optional[str]:
    if n is None:
        return None
    size = float(n)
    for unit in ["B", "K", "M", "G", "T"]:
        if size < 1024 or unit == "T":
            if unit == "B":
                return f"{int(size)}"
            return f"{size:.1f}{unit}"
        size /= 1024.0
    return str(n)


def _to_iso_z(v: Any) -> str:
    """
    datetime -> "YYYY-MM-DDTHH:MM:SSZ"
    str이면 그대로 반환(이미 Z 포맷이라고 가정)
    """
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    if isinstance(v, datetime):
        if v.tzinfo is None:
            v = v.replace(tzinfo=timezone.utc)
        return v.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(v)


def _fmt_lm(v: Any) -> Optional[str]:
    """created_at/last_modified가 datetime 또는 ISO Z string일 수 있으니 안전 변환"""
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.strftime("%d-%b-%Y %H:%M")
    if isinstance(v, str):
        # "2025-12-29T03:51:25.349+00:00" 또는 "...Z" 모두 대응
        try:
            s = v.replace("Z", "+00:00")
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).strftime("%d-%b-%Y %H:%M")
        except Exception:
            return None
    return None


# =========================================================
# S-100 helper
# =========================================================

_S100_PREFIXES = ("s111/", "s413/", "s102/", "gebco/s102/")


def _is_s100_path(prefix_dir: str) -> bool:
    return any(prefix_dir.startswith(p) for p in _S100_PREFIXES)


def _build_s100_tile_api_url(doc: Dict[str, Any]) -> str:
    product = doc.get("product", "")
    tile = doc.get("tile", {})
    bbox = (
        f"&nw_lon={tile.get('west', '')}"
        f"&nw_lat={tile.get('north', '')}"
        f"&se_lon={tile.get('east', '')}"
        f"&se_lat={tile.get('south', '')}"
    )
    if product == "s102":
        return f"http://weather-api.bmap.kr/api/s100/tiles?product=s102{bbox}"
    run_time = doc.get("run_time_utc", "")
    return (
        f"http://weather-api.bmap.kr/api/s100/forecast-tiles"
        f"?product={product}&run_time_utc={run_time}{bbox}"
    )


def _build_api_example(doc: Dict[str, Any], lat: float = 35.0, lon: float = 129.0, buffer_km: float = 50.0) -> str:
    """
    Final griddata API example - Center point + buffer method
    - Dynamically generated by fetching all fields from doc
    - datetime in RFC3339 as-is (NO URL encoding)
    """
    source = doc.get("source", "")
    dataset_code = doc.get("dataset_code", "")
    model = doc.get("model", "")
    variable = doc.get("variable", "")

    run_time_utc = _to_iso_z(doc.get("run_time_utc"))
    step_hours = int(doc.get("step_hours", 0))

    return (
        "http://weather-api.bmap.kr/api/griddata"
        f"?source={source}"
        f"&dataset_code={dataset_code}"
        f"&model={model}"
        f"&variable={variable}"
        f"&run_time_utc={run_time_utc}"
        f"&step_hours={step_hours}"
        f"&lat={lat}"
        f"&lon={lon}"
        f"&buffer_km={buffer_km}"
    )


def _build_api_example_corners(doc: Dict[str, Any], lat: float = 35.0, lon: float = 129.0, buffer_km: float = 50.0) -> str:
    """
    Final griddata API example - Northwest/Southeast corner method
    - Converts center point (lat, lon) and buffer (buffer_km) to corner coordinates
    - Uses nw_lon, nw_lat, se_lon, se_lat parameters
    """
    source = doc.get("source", "")
    dataset_code = doc.get("dataset_code", "")
    model = doc.get("model", "")
    variable = doc.get("variable", "")

    run_time_utc = _to_iso_z(doc.get("run_time_utc"))
    step_hours = int(doc.get("step_hours", 0))

    # km → degree 변환
    buffer_deg_lat = buffer_km / 111.0
    buffer_deg_lon = buffer_km / (111.0 * math.cos(math.radians(lat)))
    
    # 최소 버퍼 보장 (API와 동일한 로직)
    min_buffer_deg = 0.125  # 0.25° / 2
    buffer_deg_lat = max(buffer_deg_lat, min_buffer_deg)
    buffer_deg_lon = max(buffer_deg_lon, min_buffer_deg / math.cos(math.radians(lat)))
    
    # 모서리 계산
    # nw = 북서(좌상단) = (min_lon, max_lat)
    # se = 남동(우하단) = (max_lon, min_lat)
    nw_lon = lon - buffer_deg_lon
    nw_lat = lat + buffer_deg_lat
    se_lon = lon + buffer_deg_lon
    se_lat = lat - buffer_deg_lat
    
    # 소수점 6자리로 반올림 (경도 0.000001° ≈ 0.11m)
    nw_lon = round(nw_lon, 6)
    nw_lat = round(nw_lat, 6)
    se_lon = round(se_lon, 6)
    se_lat = round(se_lat, 6)

    return (
        "http://weather-api.bmap.kr/api/griddata"
        f"?source={source}"
        f"&dataset_code={dataset_code}"
        f"&model={model}"
        f"&variable={variable}"
        f"&run_time_utc={run_time_utc}"
        f"&step_hours={step_hours}"
        f"&nw_lon={nw_lon}"
        f"&nw_lat={nw_lat}"
        f"&se_lon={se_lon}"
        f"&se_lat={se_lat}"
    )

def _build_api_example_file(doc: Dict[str, Any]) -> str:
    """
    gridfile API example - presigned URL 반환 (bbox 없음)
    """
    source = doc.get("source", "")
    dataset_code = doc.get("dataset_code", "")
    model = doc.get("model", "")
    variable = doc.get("variable", "")
    run_time_utc = _to_iso_z(doc.get("run_time_utc"))
    step_hours = int(doc.get("step_hours", 0))

    return (
        "http://weather-api.bmap.kr/api/gridfile"
        f"?source={source}"
        f"&dataset_code={dataset_code}"
        f"&model={model}"
        f"&variable={variable}"
        f"&run_time_utc={run_time_utc}"
        f"&step_hours={step_hours}"
    )


# =========================================================
# ✅ /inventory (Index of …) - directories + assets_metadata
# =========================================================

@app.get("/s102-test", response_class=HTMLResponse, include_in_schema=False)
async def s102_test(request: Request):
    return templates.TemplateResponse("s102_test.html", {"request": request, "active_nav": "s102"})


@app.get("/inventory", response_class=HTMLResponse, include_in_schema=False)
async def inventory_index(
    request: Request,
    path: str = Query("/", description="directory-like path. e.g. /ecmwf/ifs/2025/2025-07/2025-07-16/06Z/"),
    lat: float = Query(default=35.0, description="Center latitude"),
    lon: float = Query(default=129.0, description="Center longitude"),
    buffer_km: float = Query(default=50.0, ge=1.0, le=500.0, description="Buffer distance in km"),
):
    assets = await get_assets_collection()
    dirs = await get_directories_collection()

    current_path = _norm_path(path)
    if current_path != "/" and not current_path.endswith("/"):
        current_path += "/"

    parent_path = _parent_path(current_path.rstrip("/"))
    if parent_path and not parent_path.endswith("/"):
        parent_path += "/"

    # path -> prefix (앞 "/" 제거)  ※ directories._id와 동일한 포맷 (trailing "/" 포함)
    prefix_dir = current_path.lstrip("/")  # e.g. "ecmwf/ifs/.../original/"
    # 루트면 prefix_dir == ""

    entries: List[Dict[str, Any]] = []
    top_level_docs = await dirs.find(
        {"_id": {"$regex": "^[^/]+/$"}},
        {"_id": 1, "name": 1}
    ).to_list(length=1000)
    source_label_map = {
        "ecmwf": "ecmwf / ifs",
        "noaa": "noaa / gfs",
    }
    source_badge_map = {
        "ecmwf": ["JSON", "grib"],
        "noaa": ["JSON", "grib"],
        "eot20": ["JSON", "nc"],
        "s102": ["h5 tiles"],
        "s111": ["h5 tiles"],
        "s413": ["h5 tiles"],
    }
    original_sources = {"ecmwf", "noaa", "eot20"}
    s100_sources = {"s102", "s111", "s413"}
    source_order = {
        "noaa": 0,
        "ecmwf": 1,
        "eot20": 2,
        "s102": 10,
        "s111": 11,
        "s413": 12,
    }
    source_nav = []
    for d in sorted(
        top_level_docs,
        key=lambda item: (
            source_order.get((item.get("name") or item.get("_id", "")).strip("/"), 100),
            item.get("_id", ""),
        ),
    ):
        source_name = (d.get("name") or d.get("_id", "")).strip("/")
        if not source_name:
            continue
        source_nav.append({
            "name": source_name,
            "label": source_label_map.get(source_name, source_name),
            "path": f"/{source_name}/",
            "badges": source_badge_map.get(source_name, ["data"]),
            "group": "s100" if source_name in s100_sources else "original" if source_name in original_sources else "other",
        })

    # -----------------------------
    # 1) ✅ 하위 폴더 목록: directories에서 즉시 조회
    # -----------------------------
    if prefix_dir:
        ddoc = await dirs.find_one({"_id": prefix_dir}, {"children_dirs": 1})
        children = (ddoc or {}).get("children_dirs", [])
    else:
        # ✅ 루트(/)에서: 최상위 디렉토리들 모두 표시
        # directories 컬렉션에서 depth=1인 디렉토리들 찾기
        children = sorted([d["_id"] for d in top_level_docs])

    for child in sorted(children):
        name = child.rstrip("/")
        child_path = (current_path + child).replace("//", "/")
        entries.append({
            "name": name,
            "is_dir": True,
            "path": child_path,
            "file_id": None,
            "last_modified": None,  # 필요하면 child들의 last_modified를 한번에 조회해서 넣기
            "size_human": None,
        })

    # -----------------------------
    # 2) ✅ 현재 디렉토리의 파일 목록: assets_metadata에서 조회
    # -----------------------------
    file_docs = await assets.find(
        {"inventory_directory": prefix_dir},
        {
            "inventory_name": 1,
            "name": 1,
            "natural_key": 1,
            "created_at": 1,
            "size_bytes": 1,
            "source": 1,
            "dataset_code": 1,
            "model": 1,
            "variable": 1,
            "run_time_utc": 1,
            "step_hours": 1,
        }
    ).sort([("name", 1), ("inventory_name", 1)]).to_list(length=5000)

    for d in file_docs:
        display_name = d.get("name") or d.get("inventory_name") or "(unnamed)"
        
        # 두 가지 API URL 생성
        api_url = _build_api_example(d, lat=lat, lon=lon, buffer_km=buffer_km)
        api_url_corners = _build_api_example_corners(d, lat=lat, lon=lon, buffer_km=buffer_km)
        api_url_file = _build_api_example_file(d)

        entries.append({
            "name": display_name,
            "is_dir": False,
            "path": None,
            "api_url": api_url,
            "api_url_corners": api_url_corners,
            "api_url_file": api_url_file,        # ✅ 추가
            "file_id": d.get("natural_key"),
            "last_modified": _fmt_lm(d.get("created_at")),
            "size_human": _human_size(d.get("size_bytes")),
        })

    # -----------------------------
    # 3) ✅ S-100 파일 목록: s100assets_metadata에서 조회 (s3.key prefix 매칭)
    # -----------------------------
    if prefix_dir and _is_s100_path(prefix_dir):
        s100_coll = await get_s100_assets_collection()
        if prefix_dir.startswith("s102/"):
            # s102/YYYY/ → gebco/s102/YYYY/Split/ (파일이 Split/ 안에 있음)
            parts = prefix_dir.rstrip("/").split("/")
            s3_prefix = f"gebco/s102/{parts[1]}/Split/" if len(parts) == 2 else f"gebco/{prefix_dir}"
        else:
            s3_prefix = prefix_dir
        pattern = f"^{re.escape(s3_prefix)}[^/]+$"
        s100_docs = await s100_coll.find(
            {"s3.key": {"$regex": pattern}},
            {
                "natural_key": 1,
                "product": 1,
                "run_time_utc": 1,
                "tile": 1,
                "steps": 1,
                "variables": 1,
                "size_bytes": 1,
                "created_at": 1,
                "s3": 1,
            }
        ).sort([("s3.key", 1)]).to_list(length=5000)

        for d in s100_docs:
            s3_key = (d.get("s3") or {}).get("key", "")
            filename = s3_key.split("/")[-1] if s3_key else "(unnamed)"
            tile = d.get("tile", {})
            api_url = _build_s100_tile_api_url(d)
            entries.append({
                "name": filename,
                "is_dir": False,
                "is_s100": True,
                "path": None,
                "api_url": api_url,
                "api_url_corners": api_url,
                "api_url_file": api_url,
                "file_id": d.get("natural_key"),
                "last_modified": _fmt_lm(d.get("created_at")),
                "size_human": _human_size(d.get("size_bytes")),
                "product": d.get("product", ""),
                "tile_idx": int(tile["idx"]) if tile.get("idx") is not None else None,
                "steps_count": (d.get("steps") or {}).get("count"),
                "variables": (d.get("variables") or {}).get("stored", []),
            })

    entries.sort(key=lambda x: (0 if x["is_dir"] else 1, x["name"]))

    return templates.TemplateResponse(
        "inventory.html",
        {
            "request": request,
            "active_nav": "inventory",
            "current_path": current_path,
            "parent_path": parent_path,
            "entries": entries,
            "source_nav": source_nav,
            "description": None,
        },
    )


# =========================================================
# 파일 상세 보기: s3.key 기반 (assets_metadata)
# =========================================================

@app.get("/inventory/file", response_class=HTMLResponse, include_in_schema=False)
async def inventory_file(request: Request, key: str = Query(..., description="S3 key")):
    assets = await get_assets_collection()

    doc = await assets.find_one({"s3.key": key}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail=f"Not found: {key}")

    preferred_order = [
        ("s3.key", None),
        ("source", None),
        ("dataset_code", None),
        ("model", None),
        ("type", None),
        ("stream", None),
        ("variable", None),
        ("name", None),
        ("name_en", None),
        ("unit", None),
        ("format", None),
        ("content_type", None),
        ("size_bytes", None),
        ("resolution", None),
        ("run_time_utc", None),
        ("step_hours", None),
        ("valid_time_utc", None),
        ("natural_key", None),
        ("valid_key", None),
        ("created_at", None),
        ("s3", None),
    ]

    def get_by_path(d: Dict[str, Any], path: str):
        cur: Any = d
        for part in path.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return None
            cur = cur[part]
        return cur

    def fmt(v: Any) -> str:
        if v is None:
            return ""
        if isinstance(v, datetime):
            return v.isoformat()
        if isinstance(v, (dict, list)):
            return json.dumps(v, ensure_ascii=False, indent=2)
        return str(v)

    rows = []
    used = set()

    for field, _ in preferred_order:
        val = get_by_path(doc, field) if "." in field else doc.get(field)
        if val is not None:
            rows.append({"k": field, "v": fmt(val), "is_json": isinstance(val, (dict, list))})
            used.add(field.split(".")[0])

    other = []
    for k, v in doc.items():
        if k in used:
            continue
        other.append({"k": k, "v": fmt(v), "is_json": isinstance(v, (dict, list))})
        
    nk = doc.get("natural_key", "")
    display_name = doc.get("name") or doc.get("inventory_name") or ""
    inventory_directory = doc.get("inventory_directory", "")
    s3_key = (doc.get("s3") or {}).get("key", "")

    return templates.TemplateResponse(
        "inventory_file.html",
        {
            "request": request,
            "active_nav": "inventory",
            "key": key,
            "nk": nk,
            "display_name": display_name,
            "inventory_directory": inventory_directory,
            "s3_key": s3_key,
            "rows": rows,
            "other": other,
        },
    )



@app.get("/robots.txt", include_in_schema=False)
async def robots_txt():
    return PlainTextResponse(
        "User-agent: *\n"
        "Disallow: /inventory\n"
        "Disallow: /ingestion\n"
        "Disallow: /api/\n"
    )