"""One bounded daily run. python3 -m trend_pipeline.run_daily [--offline]."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import unicodedata
from datetime import date
from pathlib import Path

from .lifecycle import evaluate_industry
from .seeds import legacy_seeds
from .storage import (DEFAULT_DATA_DIR, INDUSTRIES, SERVER_DIR, latest_path,
                      now_kst, read_json, write_json)


def load_environment(path=SERVER_DIR / ".env"):
    # Load literal values only; never execute shell expansions from a .env file.
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:]
        key, sep, value = line.partition("=")
        if sep and key.strip().replace("_", "").isalnum():
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            else:
                value = value.split(" #", 1)[0].strip()
            os.environ.setdefault(key.strip(), value)


def positive_int(name, default, maximum):
    value = int(os.getenv(name, str(default)))
    if not 1 <= value <= maximum:
        raise ValueError(name + " 설정 범위를 확인하세요.")
    return value


def provider_config():
    return {
        "api_key": os.getenv("OPENAI_API_KEY", ""),
        "model": os.getenv("TREND_MODEL", "gpt-5-mini"),
        "max_tool_calls": positive_int("TREND_MAX_TOOL_CALLS", 4, 20),
        "max_output_tokens": positive_int("TREND_MAX_OUTPUT_TOKENS", 6000, 16000),
    }


def _evaluate(industry, day, new, previous, checked_ids, collection_ok, retain_observations=False):
    # Every old record is reconsidered, but lack of research is not negative evidence.
    if not collection_ok:
        return evaluate_industry(industry, day, new, previous, collection_ok=False, retain_observations=retain_observations)
    covered = set(checked_ids) | {r["id"] for r in new if r.get("id")}
    def names(row):
        values = [row.get("name", "")] + (row.get("aliases", []) if isinstance(row.get("aliases"), list) else [])
        return {" ".join(unicodedata.normalize("NFKC", value).casefold().split())
                for value in values if isinstance(value, str) and value.strip()}
    researched_names = set().union(*(names(row) for row in new))
    covered.update(row["id"] for row in previous if names(row) & researched_names)
    unchecked = [r for r in previous if r["id"] not in covered and r.get("status") != "archived"]
    # A reviewed alias may merge several old records. Preserve that entire
    # group's new evidence/history; freeze only groups without research coverage.
    evaluated = evaluate_industry(industry, day, new, previous, collection_ok=True, retain_observations=retain_observations)
    frozen = {r["id"]: r for r in evaluate_industry(industry, day, [], unchecked, collection_ok=False)}
    output = []
    for record in evaluated:
        members = {record["id"]} | set(record.get("metrics", {}).get("merged_record_ids", []))
        output.append(frozen.get(record["id"], record) if not members & covered else record)
    return output


def quarantine_old_discovery(industry, day, previous, research):
    """Do not silently keep labels from an incompatible research contract."""
    protected = {s["name"] for s in legacy_seeds(industry, day)}
    old_names = {r.get("name") for r in research.get("candidates", []) if isinstance(r, dict)}
    for record in previous:
        if record["name"] in old_names and record["name"] not in protected:
            record.update(status="archived", stage="archived", reason="업종 범위·출처 기준이 바뀌어 이전 발굴 결과를 재검증 대기 상태로 보관했습니다.")
            record.setdefault("history", []).append({
                "date": day.isoformat(), "record_id": record["id"], "status": "archived",
                "stage": "archived", "reason": record["reason"], "collection_ok": False,
            })
    return previous


def run_daily(analysis_date=None, data_dir=DEFAULT_DATA_DIR, offline=False,
              industries=None, collector=None, config=None, max_requests=None, recheck_sources=False):
    day = analysis_date or now_kst().date()
    if day > now_kst().date():
        raise ValueError("미래 날짜를 조사할 수 없습니다.")
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    industries = list(industries or INDUSTRIES)
    if any(industry not in INDUSTRIES for industry in industries):
        raise ValueError("지원하지 않는 업종입니다.")
    config = config if config is not None else provider_config()
    max_requests = max_requests if max_requests is not None else positive_int("TREND_MAX_REQUESTS_PER_DAY", 5, 50)
    report = {"analysis_date": day.isoformat(), "industries": {}}
    with (data_dir / ".run.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "already_running"}
        for industry in industries:
            state = read_json(latest_path(data_dir, industry), {})
            if state.get("engine_version"):
                raise ValueError("새 조사 결과에 구형 실행기를 사용할 수 없습니다. 기본 실행기 또는 별도 --data-dir을 사용하세요.")
            if state.get("analysis_date", "") > day.isoformat():
                raise ValueError("과거 분석으로 최신 결과를 덮어쓸 수 없습니다. 별도 --data-dir을 사용하세요.")
        ledger_path = data_dir / "runs" / (day.isoformat() + ".json")
        ledger = read_json(ledger_path, {"analysis_date": day.isoformat(), "attempts": []})
        for industry in industries:
            state = read_json(latest_path(data_dir, industry), {})
            if not recheck_sources and state.get("analysis_date") == day.isoformat() and state.get("collection_status") == "success":
                report["industries"][industry] = "cached"
                continue
            previous = state.get("records", [])
            seeds = legacy_seeds(industry, day) if not previous else []
            if seeds:
                previous = evaluate_industry(industry, day, seeds, [], collection_ok=False)
            cache_path = data_dir / "research" / day.isoformat() / (industry + ".json")
            error = None
            try:
                research = None if offline else read_json(cache_path)
                if research is not None and (
                    not isinstance(research, dict)
                    or not isinstance(research.get("candidates"), list)
                    or any(not isinstance(row, dict) or not isinstance(row.get("name"), str)
                           for row in research["candidates"])
                    or not isinstance(research.get("checked_ids"), list)
                    or any(not isinstance(value, str) for value in research["checked_ids"])
                ):
                    raise ValueError("invalid_cache")
                if research is not None and collector is None and research.get("schema_version") != "daily-market-v2":
                    previous = quarantine_old_discovery(industry, day, previous, research)
                    research = None
                    error = "incompatible_research_cache"
            except (ValueError, OSError):
                research = None
                error = "invalid_research_cache"
            if offline:
                error = "offline_seed_only"
            elif recheck_sources and research is None and error is None:
                error = "missing_research_cache"
            elif research is None and error is None:
                if not config.get("api_key") and collector is None:
                    error = "missing_api_key"
                elif len(ledger["attempts"]) >= max_requests:
                    error = "daily_request_limit"
                else:
                    attempt = {"industry": industry, "started_at": now_kst().isoformat(),
                               "status": "started", "max_tool_calls": config.get("max_tool_calls", 4),
                               "max_output_tokens": config.get("max_output_tokens", 6000)}
                    ledger["attempts"].append(attempt)
                    # Reserve before the request: even timeout/crash attempts consume budget.
                    write_json(ledger_path, ledger)
                    try:
                        if collector is None:
                            from .provider import collect
                            active_collector = collect
                        else:
                            active_collector = collector
                        research = active_collector(industry, day, previous, config)
                        if not isinstance(research, dict) or not isinstance(research.get("candidates"), list):
                            raise ValueError("invalid research result")
                        write_json(cache_path, research)
                        attempt.update(status="success", usage=research.get("usage", {}))
                    except Exception as exc:
                        # Never print response bodies, credentials, request URLs or headers.
                        error = "provider_error:" + type(exc).__name__
                        attempt.update(status="failed", error=error)
                    attempt["finished_at"] = now_kst().isoformat()
                    write_json(ledger_path, ledger)
            success = research is not None and error is None
            checked_ids = set(research.get("checked_ids", [])) if success else set()
            discoveries = research["candidates"] if success else []
            if success and collector is None:
                from .evidence import EvidenceVerifier
                verifier = EvidenceVerifier(data_dir / "source_checks", day)
                discoveries = verifier.verify_candidates(discoveries)
            records = _evaluate(industry, day, discoveries,
                                previous, checked_ids, success)
            unchecked_count = sum(not r.get("metrics", {}).get("collection_ok") and r.get("status") != "archived" for r in records)
            status = ("partial" if unchecked_count else "success") if success else ("not_run" if offline else "unavailable")
            timestamp = now_kst().isoformat()
            snapshot = {
                "schema_version": 1, "industry": industry, "analysis_date": day.isoformat(),
                "evaluated_at": timestamp, "collection_status": status, "records": records,
                "last_success_at": timestamp if success else state.get("last_success_at"),
                "last_success_date": day.isoformat() if success else state.get("last_success_date"),
                "run": {"error": error, "unchecked_count": unchecked_count,
                        "checked_count": len(checked_ids), "offline": offline,
                        "model": research.get("model") if success else None,
                        "usage": research.get("usage", {}) if success else {},
                        "daily_requests_used": len(ledger["attempts"]),
                        "daily_request_limit": max_requests},
            }
            write_json(data_dir / "history" / day.isoformat() / (industry + ".json"), snapshot)
            write_json(latest_path(data_dir, industry), snapshot)
            report["industries"][industry] = status
        report["requests_used"] = len(ledger["attempts"])
    return report


def main():
    load_environment()
    parser = argparse.ArgumentParser(description="5개 업종의 일일 트렌드 재평가")
    parser.add_argument("--date", type=date.fromisoformat)
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--industry", choices=list(INDUSTRIES), action="append")
    parser.add_argument("--offline", action="store_true", help="API 호출 없이 저장 문서의 수집 범위를 점검합니다. 별도 --data-dir 사용을 권장합니다.")
    parser.add_argument("--recheck-sources", action="store_true", help="구형 조사 결과 전용 원문 재확인. 새 조사 결과에는 사용할 수 없습니다.")
    parser.add_argument("--mode", choices=["auto", "bootstrap", "daily"], default="auto", help="초기 시장 조사와 일일 변경 추적을 구분합니다.")
    parser.add_argument("--max-requests", type=int, default=None, help="오늘 전체 유료 요청 상한(기존 실행 포함)")
    parser.add_argument("--no-fresh", action="store_true", help="신규 검색 수집 없이 기존 문서를 사용합니다.")
    parser.add_argument("--reassess", action="store_true", help="오늘 다시 평가합니다. 동일 단계 입력은 재사용하며 변경된 입력은 요청 한도 내에서 조사합니다.")
    review_mode = parser.add_mutually_exclusive_group()
    review_mode.add_argument("--refresh-signals", action="store_true", help="저장 자료의 최근 30일 근거와 7일 상태를 재집계합니다. API·네트워크 호출이 없습니다.")
    review_mode.add_argument("--replay", action="store_true", help="해당 날짜의 저장 자료만 재검증합니다. API·네트워크 호출이 없습니다.")
    review_mode.add_argument("--audit", action="store_true", help="저장 자료로 현재 트렌드를 정밀 재심합니다. AI 요청 한도를 공유합니다.")
    review_mode.add_argument("--rediscover", choices=list(INDUSTRIES), help="저장 자료의 균형 표본으로 한 업종을 다시 발굴·판정합니다.")
    parser.add_argument("--audit-topic", action="append", help="정밀 재심에 추가할 저장된 항목(업종:이름)")
    parser.add_argument("--legacy", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.audit_topic and not args.audit:
        parser.error("--audit-topic은 --audit과 함께 사용하세요.")
    if (args.refresh_signals or args.replay or args.audit or args.rediscover) and (args.offline or args.legacy or args.recheck_sources):
        parser.error("재검증/재심과 구형 실행·오프라인 옵션을 함께 사용할 수 없습니다.")
    try:
        if args.refresh_signals:
            from .rolling_market import refresh_saved_signals
            report = refresh_saved_signals(args.date, args.data_dir, args.industry)
        elif args.replay:
            from .market_research import replay_market_research
            report = replay_market_research(args.date, args.data_dir, args.industry)
        elif args.audit or args.rediscover:
            from .saved_review import review_saved_markets
            limit = args.max_requests if args.max_requests is not None else int(os.getenv("TREND_RESEARCH_MAX_REQUESTS", "24"))
            if not 1 <= limit <= 60:
                raise ValueError("요청 상한은 1~60 범위여야 합니다.")
            report = review_saved_markets(args.date, args.data_dir, limit, args.audit_topic, args.rediscover)
        elif args.legacy or args.recheck_sources:
            report = run_daily(args.date, args.data_dir, args.offline, args.industry, recheck_sources=args.recheck_sources)
        else:
            from .market_research import run_market_research
            limit = args.max_requests if args.max_requests is not None else int(os.getenv("TREND_RESEARCH_MAX_REQUESTS", "24"))
            if not 1 <= limit <= 60:
                raise ValueError("요청 상한은 1~60 범위여야 합니다.")
            report = run_market_research(args.date, args.data_dir, args.industry, args.mode,
                                         max_requests=limit, offline=args.offline, fresh=not args.no_fresh,
                                         config={"reassess": args.reassess})
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(json.dumps({"status": "failed", "error": type(exc).__name__}, ensure_ascii=False))
        raise SystemExit(1)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if any((status.get("status") if isinstance(status, dict) else status) == "unavailable" for status in report.get("industries", {}).values()):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
