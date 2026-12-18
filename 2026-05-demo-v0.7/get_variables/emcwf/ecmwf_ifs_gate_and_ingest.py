#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ecmwf_ifs_gate_and_ingest.py

from __future__ import annotations
import argparse
import os
import shlex
import signal
import time
import sys
import ecmwf_runtime as runtime
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from ecmwf.opendata import Client

UTC = timezone.utc
MODEL = "ifs"
RESOL = "0p25"
TYPE_CODE = "fc"

# gate로 볼 대표 조합 (최소 1개 or 2개)
GATES = [
    ("oper", "10u", 0),
    ("oper", "10v", 0),
    ("wave", "swh", 0),
    ("wave", "mwp", 0),
    ("wave", "mwd", 0),
]

def utc_now() -> datetime:
    return datetime.now(UTC)

def iso_z(dt: datetime) -> str:
    return dt.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")

def floor_to_6h(dt: datetime) -> datetime:
    h = (dt.hour // 6) * 6
    return dt.replace(hour=h, minute=0, second=0, microsecond=0)

def build_run_candidates(now: datetime, lookback_runs: int, delay_hours: int) -> list[datetime]:
    base = floor_to_6h(now - timedelta(hours=delay_hours))
    return [base - timedelta(hours=6*i) for i in range(lookback_runs)]

def try_gate(client: Client, run_dt: datetime, stream: str, var: str, step: int, work: Path, sleep: float = 0.1) -> bool:
    try:
        tmp = work / f"{stream}_{var}_{run_dt:%Y%m%d%H}_s{step:03}.grib2"
        try:
            client.retrieve(
                date=run_dt.date(),
                type=TYPE_CODE,
                stream=stream,
                time=f"{run_dt:%H}",
                step=int(step),
                param=var,
                target=str(tmp),
            )
            return tmp.exists() and tmp.stat().st_size > 0
        finally:
            tmp.unlink(missing_ok=True)
    except Exception as exc:
        print(f"gate unavailable run={iso_z(run_dt)} var={var} error={type(exc).__name__} http={getattr(getattr(exc, 'response', None), 'status_code', '-')}")
        return False
    finally:
        time.sleep(sleep)

def find_latest_available_run(client: Client, candidates: list[datetime], require_all_gates: bool, work: Path) -> Optional[datetime]:
    for run_dt in candidates:
        results = []
        for stream, var, step in GATES:
            ok = try_gate(client, run_dt, stream, var, step, work)
            results.append(ok)
            if (require_all_gates and not ok) or (not require_all_gates and ok):
                break
        if require_all_gates:
            if all(results):
                return run_dt
        else:
            if any(results):
                return run_dt
    return None

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--lookback_runs", type=int, default=3)
    ap.add_argument("--delay_hours", type=int, default=6, help="런 생성 대비 공개 지연(대략값)")
    ap.add_argument("--require_all_gates", action="store_true", help="oper/wave 둘 다 열려야 ingest 시작")
    runtime.add_source_args(ap, "aws")
    ap.add_argument("--ingest_script", required=True, help="ingest 스크립트 경로")
    ap.add_argument("--python", default="python3", help="python 실행 파일")
    ap.add_argument("--extra_args", default="", help="ingest에 추가로 넘길 인자 문자열")
    ap.add_argument("--gate_timeout_seconds", type=runtime.positive, default=600,
                    help="공개 확인 전체 제한(초)")
    args = ap.parse_args()
    extra = shlex.split(args.extra_args)
    if any(a.split("=", 1)[0] == "--source_real" for a in extra):
        ap.error("--source_real은 gate에서 한 번만 지정하세요.")


    now = utc_now()
    candidates = build_run_candidates(now, args.lookback_runs, args.delay_hours)

    def gate_expired(signum, frame):
        raise SystemExit("gate timeout: 공개 확인 시간 초과, ingest 미시작")

    def stopped(sig, frame):
        print(f"gate interrupted {signal.Signals(sig).name}", file=sys.stderr)
        raise SystemExit(128 + sig)

    os.environ["ECMWF_GATE_STARTED_MONOTONIC"] = str(time.monotonic())
    signal.signal(signal.SIGTERM, stopped)
    signal.signal(signal.SIGALRM, gate_expired)
    signal.alarm(args.gate_timeout_seconds)
    try:
        with runtime.workspace("gate") as work:
            client = runtime.make_client(Client, args, MODEL, RESOL)
            run_dt = find_latest_available_run(client, candidates, args.require_all_gates, work)
    finally:
        signal.alarm(0)
    # Emit the selected UTC run to the scheduler. No MongoDB dependency in Gate.
    if metrics_dir := os.getenv("WEATHER_METRIC_DIR"):
        try:
            (Path(metrics_dir) / "gate").write_text(iso_z(run_dt) if run_dt else "-")
        except OSError:
            pass
    if not run_dt:
        print(f"⏳ gate not opened yet. now={iso_z(now)} candidates={[iso_z(x) for x in candidates]}")
        return

    run_utc = iso_z(run_dt)
    print(f"✅ latest available run={run_utc} source={args.source_real} → call ingest", flush=True)

    # 동일 PID로 교체해 timeout이 종료 신호와 종료 코드를 직접 처리하게 한다.
    cmd = [args.python, "-u", args.ingest_script, run_utc, *extra,
           "--source_real", args.source_real, "--max_retries", str(args.max_retries),
           "--retry_after", str(args.retry_after)]
    os.execvp(args.python, cmd)


if __name__ == "__main__":
    main()
