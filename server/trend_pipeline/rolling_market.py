"""Persist rolling information summaries without model or network requests."""
from copy import deepcopy
from datetime import timedelta
import fcntl
from pathlib import Path

from .storage import DEFAULT_DATA_DIR, INDUSTRIES, latest_path, now_kst, read_json, write_json
from .visibility import is_excluded, load_exclusions
from .signals import INFORMATION_WINDOW_DAYS, SIGNAL_WINDOW_DAYS, RISING_COUNT, STEADY_COUNT
from .topics import coalesce_topics

RULES = {"version": "rolling-information-v1", "window_days": SIGNAL_WINDOW_DAYS,
         "rising_min": RISING_COUNT, "steady_min": STEADY_COUNT, "rising_min_days": 2,
         "date_basis": "published_at", "zero_information": "retain_watch"}


def append_information(data_dir, industry, day, documents):
    """Keep each day's collected batch; repeated URLs never grow that batch."""
    from .corpus import merge_documents
    path = Path(data_dir) / "information" / day.isoformat() / (industry + ".json")
    prior = read_json(path, {})
    merged = merge_documents(prior.get("documents", []) + documents)
    write_json(path, {"collection_date": day.isoformat(), "industry": industry,
                      "documents": merged})


def apply_signal_snapshot(state, industry, data_dir, day, documents=None):
    from .signals import classify_signal, load_information_documents
    snapshot = deepcopy(state)
    if documents is None:
        documents = load_information_documents(industry, data_dir, day)
    exclusions = load_exclusions(data_dir, industry)
    hidden = [row for row in snapshot.get("records", []) if is_excluded(row, exclusions)]
    visible = [row for row in snapshot.get("records", []) if not is_excluded(row, exclusions)]
    snapshot["records"] = coalesce_topics(visible, industry) + hidden
    counts = {"rising": 0, "steady": 0, "watch": 0}
    for record in snapshot.get("records", []):
        if record.get("status") == "archived" or is_excluded(record, exclusions):
            continue
        signal = classify_signal(record, industry, data_dir, day, documents=documents)
        basis = signal["signal_basis"]
        history = [entry for entry in record.get("signal_history", [])
                   if entry.get("date", "") < day.isoformat()]
        history.append({"date": day.isoformat(), "signal_status": signal["signal_status"],
                        "signal_reason": signal["signal_reason"],
                        "information_count": basis["information_count"],
                        "appearance_days": basis["appearance_days"],
                        "window_start": basis["window_start"], "window_end": basis["window_end"]})
        record.update(signal, signal_history=history)
        counts[signal["signal_status"]] += 1
    snapshot.update(signal_rules=dict(RULES), signal_analysis_date=day.isoformat(),
                    information_summary={"window_days": INFORMATION_WINDOW_DAYS,
                                         "window_start": (day - timedelta(days=INFORMATION_WINDOW_DAYS - 1)).isoformat(),
                                         "window_end": day.isoformat()},
                    signals_evaluated_at=now_kst().isoformat(),
                    signal_summary={"counts": counts, "window_start": (day - timedelta(days=SIGNAL_WINDOW_DAYS - 1)).isoformat(),
                                    "window_end": day.isoformat()})
    return snapshot


def refresh_saved_signals(day=None, data_dir=DEFAULT_DATA_DIR, industries=None):
    """Recount saved documents only, including a newly rolled date window."""
    day = day or now_kst().date()
    if day > now_kst().date():
        raise ValueError("미래 날짜는 집계할 수 없습니다.")
    root = Path(data_dir)
    root.mkdir(parents=True, exist_ok=True)
    industries = list(industries or INDUSTRIES)
    if any(industry not in INDUSTRIES for industry in industries):
        raise ValueError("지원하지 않는 업종입니다.")
    report = {"analysis_date": day.isoformat(), "mode": "saved_information_only",
              "network_requests": 0, "industries": {}}
    with (root / ".run.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "already_running"}
        for industry in industries:
            state = read_json(latest_path(root, industry), {})
            if not state:
                report["industries"][industry] = {"status": "not_run"}
                continue
            if max(state.get("analysis_date") or "", state.get("signal_analysis_date") or "") > day.isoformat():
                raise ValueError("과거 집계는 별도 data-dir을 사용하세요.")
            snapshot = apply_signal_snapshot(state, industry, root, day)
            write_json(latest_path(root, industry), snapshot)
            write_json(root / "history" / day.isoformat() / (industry + ".json"), snapshot)
            report["industries"][industry] = {"status": "counted", **snapshot["signal_summary"]}
    return report
