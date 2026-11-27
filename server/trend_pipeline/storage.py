"""Atomic, inspectable daily state; only the runner writes these files."""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))
SERVER_DIR = Path(__file__).resolve().parents[1]
DEFAULT_DATA_DIR = SERVER_DIR / "data" / "daily_market"
INDUSTRIES = {
    "cafe-dessert": "카페(음료·디저트)",
    "restaurant": "요식업",
    "accommodation": "숙박업",
    "experience": "체험·관광업",
    "festival": "축제",
}


def now_kst():
    return datetime.now(KST)


def read_json(path, default=None):
    try:
        with Path(path).open(encoding="utf-8") as stream:
            return json.load(stream)
    except FileNotFoundError:
        return default


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".writing-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def latest_path(data_dir, industry):
    if industry not in INDUSTRIES:
        raise ValueError("지원하지 않는 업종입니다.")
    return Path(data_dir) / "latest" / (industry + ".json")


def market_payload(industry, data_dir=DEFAULT_DATA_DIR, now=None):
    from .signals import INFORMATION_WINDOW_DAYS, SIGNAL_WINDOW_DAYS, classify_signal, load_information_documents
    from .visibility import load_exclusions, visible_records
    from .topics import coalesce_topics

    now = now or now_kst()
    now = now.replace(tzinfo=KST) if now.tzinfo is None else now.astimezone(KST)
    state = read_json(latest_path(data_dir, industry), {})
    all_records = state.get("records", [])
    records = visible_records(all_records, load_exclusions(data_dir, industry))
    hidden_count = len(all_records) - len(records)
    records = coalesce_topics(records, industry)
    trends = [r for r in records if r.get("status") in ("trend", "weakening")]
    candidates = [r for r in records if r.get("status") == "candidate"]
    documents = load_information_documents(industry, data_dir, now.date())
    items = [dict(r, **classify_signal(r, industry, data_dir, now.date(), documents=documents)) for r in records
             if r.get("status") in ("candidate", "trend", "weakening")]
    signal_counts = {status: sum(r["signal_status"] == status for r in items)
                     for status in ("rising", "steady", "watch")}
    expected = (now - timedelta(days=1)).date() if now.hour < 7 else now.date()
    success_date = str(state.get("last_success_date") or "")
    run = dict(state.get("run", {}))
    ledger = read_json(Path(data_dir) / "runs" / (now.date().isoformat() + ".json"), {})
    run["daily_requests_used"] = len(ledger.get("attempts", []))
    return {
        "industry": industry,
        "label": INDUSTRIES[industry],
        "market": "대한민국",
        "analysis_date": state.get("analysis_date"),
        "updated_at": state.get("last_success_at"),
        "evaluated_at": state.get("evaluated_at"),
        "signal_analysis_date": now.date().isoformat(),
        "signals_evaluated_at": state.get("signals_evaluated_at"),
        "quality": state.get("quality", {"status": "insufficient", "reasons": ["기존 분석 결과를 재검증해야 합니다."]}),
        "research_mode": state.get("research_mode", "bootstrap"),
        "collection_status": state.get("collection_status", "not_run"),
        "stale": success_date < expected.isoformat(),
        "trends": trends,
        "candidates": candidates,
        "display_mode": "signals",
        "items": items,
        "hidden_count": hidden_count,
        "archived_count": sum(r.get("status") == "archived" for r in records),
        "run": run,
        "summary": {
            "information_window_start": (now.date() - timedelta(days=INFORMATION_WINDOW_DAYS - 1)).isoformat(),
            "information_window_end": now.date().isoformat(),
            "signal_window_start": (now.date() - timedelta(days=SIGNAL_WINDOW_DAYS - 1)).isoformat(),
            "signal_window_end": now.date().isoformat(),
            "item_count": len(items),
            "signal_counts": signal_counts,
            "trend_count": len(trends),
            "candidate_count": len(candidates),
            "weakening_count": sum(r.get("status") == "weakening" for r in trends),
            "schedule": "매일 07:00 Asia/Seoul",
            "verification": "수집 문서의 내용·게시일과 독립적인 소비·도입 근거를 함께 확인합니다.",
        },
    }
