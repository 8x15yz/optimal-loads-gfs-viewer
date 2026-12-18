"""Read-only summary. Without MONGO_URI, read the scheduler JSON lines in both cron logs."""

import argparse
import json
import os
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))
TAG = "SCHEDULER_JSON "


def stamp(t):
    if isinstance(t, str):
        t = datetime.fromisoformat(t)
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def local(t):
    return stamp(t).astimezone(KST).strftime("%m-%d %H:%M")


def logs(paths, since):
    rows = {}
    for path in paths:
        if not path.is_file():
            print(f"로그 없음 · {path}", file=sys.stderr)
            continue
        with path.open(errors="replace") as fp:
            for line in fp:
                if TAG not in line:
                    continue
                try:
                    d = json.loads(line.split(TAG, 1)[1])
                    if stamp(d["started_at"]) >= since:
                        rows[d["_id"]] = d
                except (ValueError, TypeError, KeyError):
                    continue
    return list(rows.values())


def mongo(since):
    from pymongo import MongoClient

    with MongoClient(
        os.environ["MONGO_URI"], tz_aware=True, serverSelectionTimeoutMS=3000, timeoutMS=8000
    ) as client:
        col = client[os.getenv("MONGO_DB", "optimal_loads")]["ingestion_scheduler_runs"]
        return list(col.find({"started_at": {"$gte": since}}))


def mean_seconds(values):
    return f"{sum(values) / len(values):.1f}초" if values else "자료 없음"


def summary(rows):
    if not rows:
        return "조회 구간에 기록이 없습니다. 배포 시점과 크론 로그 경로를 확인하세요."
    final = [r for r in rows if r.get("finished_at")]
    if not final:
        return f"호출 {len(rows)}건 · 모두 실행 중이거나 종료 기록이 없습니다."
    lock_busy = [r for r in final if r.get("skip_reason") == "shared_lock_busy"]
    # Count only overlaps confirmed by timestamps. No attribution for missing/in-flight runs.
    phases = Counter()
    intervals = sorted(
        (stamp(stage["started_at"]), stamp(stage["finished_at"]), name)
        for r in final
        for name in ("regular_ingestion", "backfill")
        for stage in (r[name],)
        if stage.get("started_at") and stage.get("finished_at")
    )
    i = 0
    for at in sorted(stamp(r["lock"]["checked_at"]) for r in lock_busy):
        while i < len(intervals) and intervals[i][1] < at:
            i += 1
        phases[intervals[i][2] if i < len(intervals) and intervals[i][0] <= at else "unknown"] += 1
    windows = [r["backfill"] for r in final if r["backfill"].get("started_at")]
    jobs = [b for b in windows if b.get("jobs_started")]
    available = sum(b["available_seconds"] for b in windows)
    total = sum(b["actual_seconds"] for b in windows)
    job_seconds = sum(b.get("job_seconds", 0) for b in windows)
    ratio = f"{100 * job_seconds / available:.1f}%" if available else "자료 없음"
    warnings = sum(
        bool(r.get("warnings")) or r["backfill"].get("incomplete_events", False) for r in final
    )
    counts = Counter(r["backfill"].get("stop_reason", "unobserved") for r in final)
    observed = [r["queue"] for r in final if "waiting_after" in r["queue"]]
    observed.sort(key=lambda q: stamp(q["sampled_after"]))
    waiting = [q["waiting_after"] for q in observed]
    lines = [
        f"관측 구간 KST · {local(rows[0]['started_at'])} ~ {local(rows[-1]['started_at'])}",
        f"호출 {len(rows)} · 종료 {len(final)} · 미종료 {len(rows) - len(final)} · 기록 경고 {warnings}",
        f"공용 락 충돌 {len(lock_busy)} · 시간 부족 생략 {counts['no_budget']} · 정기수집 오류 생략 {counts['regular_exit']}",
    ]
    if lock_busy:
        lines.append(
            f"공용 락 충돌 시각과 겹친 단계 · 정기수집 {phases['regular_ingestion']} · 백필 {phases['backfill']} · 미확인 {phases['unknown']}"
        )
    for model in ("ifs", "gfs"):
        group = [r for r in final if r["model"] == model]
        values = [
            r["regular_ingestion"]["duration_seconds"]
            for r in group
            if "duration_seconds" in r["regular_ingestion"]
        ]
        lines.append(
            f"{model.upper()} · 종료 {len(group)}회 · 정기수집 {len(values)}회 · Gate 포함 평균 {mean_seconds(values)}"
        )

    def total_field(k):
        return sum(b.get(k, 0) for b in windows)

    lines.extend(
        [
            f"워커 실행 {len(windows)}회 · 실제 작업을 선점한 실행 {len(jobs)}회",
            f"워커 실행 시 평균 가용 {mean_seconds([b['available_seconds'] for b in windows])} · 전체 종료 건당 평균 가용 {available / len(final):.1f}초",
            f"총 가용 {available:.1f}초 · 워커 경과 {total:.1f}초 · 작업 처리 {job_seconds:.1f}초 · 가용시간 대비 작업 처리 {ratio}",
            f"선점 {total_field('jobs_started')}건 · 재선점 {total_field('jobs_resumed')}건 · 완료 {total_field('jobs_completed')}건 (P1 {total_field('p1_completed')}, P2 {total_field('p2_completed')})",
            f"자동 완료 {total_field('auto_completed')}건 · 수동 완료 {total_field('manual_completed')}건 · 추가 복구 불필요 {total_field('already_complete')}건",
            f"복구 Step {total_field('steps_recovered')}개 · 실패 시도 {total_field('steps_failed')}개 · 마감 양보 {sum(b.get('stops', {}).get('deadline', 0) for b in windows)}건",
            "종료·생략 사유 · " + ", ".join(f"{k} {v}" for k, v in counts.most_common()),
        ]
    )
    if waiting:
        oldest = max(q.get("oldest_wait_seconds_after") or 0 for q in observed)
        lines.append(
            f"대기열 관측 {len(waiting)}회 · 최근 {waiting[-1]}건 · 최대 {max(waiting)}건 · 평균 {sum(waiting) / len(waiting):.1f}건 · 최장 관측 대기 {oldest / 60:.1f}분"
        )
    else:
        lines.append("대기열 관측 자료 없음")
    for model in ("ifs", "gfs"):
        cycles = {}
        for r in rows:
            reg = r["regular_ingestion"]
            if r["model"] == model and reg.get("run_time_utc") and reg.get("gate_checked_at"):
                run = reg["run_time_utc"]
                cycles.setdefault(run, reg["gate_checked_at"])
        if cycles:
            run = max(cycles)
            lines.append(
                f"{model.upper()} 최근 선택 회차 {run} · 조회 구간 첫 관측 KST {local(cycles[run])}"
            )
    if warnings:
        lines.append(
            "기록 일부가 누락될 수 있습니다. --json의 warnings와 incomplete_events를 확인하세요."
        )
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--hours", type=int, default=120)
    ap.add_argument("--logs", nargs="*", type=Path, help="Read cron logs instead of MongoDB")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--last", type=int, default=12)
    args = ap.parse_args()
    if not 1 <= args.hours <= 8760 or args.last < 0:
        ap.error("hours 1..8760, last >= 0")
    since = datetime.now(UTC) - timedelta(hours=args.hours)
    source = "MongoDB"
    rows = None
    if args.logs is None and os.getenv("MONGO_URI"):
        try:
            rows = mongo(since)
        except Exception as err:  # noqa: BLE001 - offline journal fallback
            print("MongoDB 조회 불가 · " + type(err).__name__, file=sys.stderr)
    if not rows:
        source = "EC2 로그"
        rows = logs(
            args.logs
            or [
                Path.home() / name for name in ("ecmwf_gate_and_ingest.log", "noaa_gate_and_ingest.log")
            ],
            since,
        )
    rows.sort(key=lambda x: stamp(x["started_at"]))
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2, default=str))
        return
    print(f"{source} · 최근 {args.hours}시간")
    print(summary(rows))
    if rows and args.last:
        print("\n예정(KST)     모델   정기(초)  가용(초)  워커(초) 대기 전→후   처리 결과")
        for d in rows[-args.last :]:
            q = d["queue"]
            b = d["backfill"]
            print(
                local(d["scheduled_at"]),
                d["model"].upper(),
                str(d["regular_ingestion"].get("duration_seconds", "-")).rjust(9),
                str(b.get("available_seconds", "-")).rjust(9),
                str(b.get("actual_seconds", "-")).rjust(9),
                (str(q.get("waiting_before", "-")) + "→" + str(q.get("waiting_after", "-"))).rjust(8),
                b.get("stop_reason", d["status"]),
            )


if __name__ == "__main__":
    main()
