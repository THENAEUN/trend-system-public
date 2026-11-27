"""Corpus-backed discovery, targeted research and evidence-grounded decisions.

The daily budget includes legacy attempts. Each paid stage is reserved before
network access and cached by its actual input, independently of publication.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
from datetime import date, timedelta
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import unicodedata

from .storage import DEFAULT_DATA_DIR, INDUSTRIES, SERVER_DIR, latest_path, now_kst, read_json, write_json
from .lifecycle import evaluate_industry
from .provider import canonical_url
from .visibility import load_exclusions, visible_records, is_excluded

VERSION = "market-research-v3"
VALIDATION_VERSION = "collector-validation-v2-title-disclosure"
SIGNALS = {"consumer", "adoption", "demand", "media", "official"}


def key(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(text or "")).casefold())


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class ResearchBudgetError(RuntimeError):
    pass


def provider_payload(stage, payload):
    """Hash exactly the fields submitted to the provider, never lifecycle state."""
    from . import research_provider as provider
    if stage == "discover" and isinstance(payload, list):
        return provider._documents(payload)
    if stage in {"judge", "judge_followup"} and isinstance(payload, dict) and {"candidates", "documents"} <= set(payload):
        return {"candidates": provider._candidates(payload["candidates"], provider.MAX_REVIEW_CANDIDATES),
                "documents": provider._documents(payload["documents"])}
    if stage in {"targeted_web", "blind_web"} and isinstance(payload, list):
        return provider._candidates(payload, provider.MAX_RESEARCH_CANDIDATES)
    return payload


def stage_config(stage, config):
    selected = dict(config)
    if stage in {"judge", "judge_followup", "judge_audit"} and config.get("review_model"):
        selected["model"] = config["review_model"]
        selected["reasoning_effort"] = config.get("review_reasoning_effort", "medium")
    return selected


def failure_metadata(value):
    """Keep bounded diagnostic structure, never arbitrary provider error text."""
    if not isinstance(value, dict):
        return {}
    reason = value.get("incomplete_reason")
    result = {"incomplete_reason": reason if isinstance(reason, str) and reason in {"max_output_tokens", "content_filter", "unknown"} else "unknown", "usage": {}}
    usage = value.get("usage")
    if isinstance(usage, dict):
        for field in ("input_tokens", "output_tokens", "total_tokens"):
            count = usage.get(field)
            if isinstance(count, int) and not isinstance(count, bool) and 0 <= count <= 2 ** 53 - 1:
                result["usage"][field] = count
        for parent, field in (("input_tokens_details", "cached_tokens"), ("output_tokens_details", "reasoning_tokens")):
            nested = usage.get(parent)
            count = nested.get(field) if isinstance(nested, dict) else None
            if isinstance(count, int) and not isinstance(count, bool) and 0 <= count <= 2 ** 53 - 1:
                result["usage"][parent] = {field: count}
    response_id = value.get("response_id")
    if isinstance(response_id, str) and re.fullmatch(r"resp_[a-f0-9]{16,128}", response_id):
        result["response_id"] = response_id
    return result


class PaidStages:
    def __init__(self, data_dir, day, config, max_requests):
        self.data_dir, self.day, self.config = Path(data_dir), day, config
        self.max_requests = max_requests
        self.request_ceiling = max_requests
        self.path = self.data_dir / "runs" / (day.isoformat() + ".json")
        self.ledger = read_json(self.path, {"analysis_date": day.isoformat(), "attempts": []})
        self.cache_hits = 0

    def call(self, industry, stage, payload, function, reserve_after=0):
        from . import research_provider as provider
        selected_config = stage_config(stage, self.config)
        # Limits affect the actual request and must distinguish a deliberate
        # retry with a larger output budget from the previous truncated request.
        output_cap = 12000 if stage in {"judge", "judge_followup", "judge_audit"} else 6000
        request_config = {"max_output_tokens": max(1000, min(output_cap, int(self.config.get("max_output_tokens", 6000))))}
        request_config["reasoning_effort"] = selected_config.get("reasoning_effort", "low")
        if stage in {"targeted_web", "blind_web"}:
            request_config["max_tool_calls"] = max(1, min(8, int(self.config.get("max_tool_calls", 8))))
        identity = {"version": VERSION, "industry": industry, "stage": stage,
                    "day": self.day.isoformat(), "model": selected_config.get("model") or os.getenv("TREND_RESEARCH_MODEL", provider.DEFAULT_MODEL)}
        fingerprint = digest(dict(identity, payload=provider_payload(stage, payload),
                                  provider_schema=provider.SCHEMA_VERSION,
                                  output_contract=getattr(provider, "OUTPUT_CONTRACT", ""), request_config=request_config))
        cache_path = self.data_dir / "stages" / fingerprint[:2] / (fingerprint + ".json")
        cached = read_json(cache_path)
        if cached is None and request_config["reasoning_effort"] == "low" and selected_config.get("model") == self.config.get("model"):
            # Existing runs did not record normalized inputs. Reuse only an
            # exact old input match; never infer equality from a candidate name.
            old_key = digest(dict(identity, model=self.config.get("model"), payload=payload))
            cached = read_json(self.data_dir / "stages" / old_key[:2] / (old_key + ".json"))
            if (not isinstance(cached, dict) or cached.get("schema_version") != provider.SCHEMA_VERSION
                    or cached.get("output_contract", "") != getattr(provider, "OUTPUT_CONTRACT", "")):
                cached = None
            if cached is not None:
                write_json(cache_path, cached)
        if cached is not None:
            self.cache_hits += 1
            return cached
        if len(self.ledger["attempts"]) >= self.max_requests:
            raise ResearchBudgetError("daily_request_limit")
        if len(self.ledger["attempts"]) + 1 + reserve_after > self.request_ceiling:
            raise ResearchBudgetError("remaining_industry_budget_reserved")
        attempt = {"industry": industry, "stage": stage, "fingerprint": fingerprint,
                   "started_at": now_kst().isoformat(), "status": "started"}
        self.ledger["attempts"].append(attempt)
        write_json(self.path, self.ledger)
        try:
            result = function()
            if not isinstance(result, dict):
                raise ValueError("invalid_stage_result")
            write_json(cache_path, result)
            attempt.update(status="success", usage=result.get("usage", {}))
            return result
        except Exception as exc:
            # Provider exceptions expose only fixed credential-free reasons.
            attempt.update(status="failed", error=type(exc).__name__)
            if hasattr(exc, "safe_reason"):
                attempt["detail"] = str(exc.safe_reason)[:300]
            metadata = failure_metadata(getattr(exc, "safe_metadata", None))
            if metadata:
                attempt["safe_metadata"] = metadata
                attempt["usage"] = metadata["usage"]
            raise
        finally:
            attempt["finished_at"] = now_kst().isoformat()
            write_json(self.path, self.ledger)


def valid_day(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def candidate_names(candidate):
    names = [candidate.get("name", "")]
    if isinstance(candidate.get("aliases"), list):
        names += candidate["aliases"]
    return {key(name) for name in names if isinstance(name, str) and 2 <= len(key(name)) <= 40}


def merge_candidates(rows):
    groups = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("name"), str) or not row["name"].strip():
            continue
        if len(row["name"]) > 60:
            continue
        names = candidate_names(row)
        matched = next((g for g in groups if names & candidate_names(g)), None)
        if matched is None:
            groups.append(dict(row, aliases=list(row.get("aliases", [])), evidence=list(row.get("evidence", []))))
        else:
            if row.get("aliases_reviewed") is True:
                matched["aliases"] = list(row.get("aliases", []))
                matched["aliases_reviewed"] = True
            elif matched.get("aliases_reviewed") is not True:
                matched["aliases"] = list(dict.fromkeys(matched["aliases"] + list(row.get("aliases", [])) + [row["name"]]))
            matched["evidence"].extend(row.get("evidence", []))
            if (row.get("review_assessment") and row.get("review_assessed_at", "")
                    >= matched.get("review_assessed_at", "")):
                for field in ("review_assessment", "review_assessed_at", "summary"):
                    if field in row:
                        matched[field] = row[field]
    return groups


def select_documents(documents, day, limit=100, names=None):
    def rank(doc):
        published = valid_day(doc.get("published_at"))
        recent = published is not None and 0 <= (day - published).days <= 30
        text = doc.get("title", "") + " " + doc.get("text", "")
        signals = len(re.findall(r"유행|인기|품절|웨이팅|확산|신메뉴|판매|예약|직접|방문|먹어", text))
        return (recent, published or date.min, min(signals, 4), doc.get("id", ""))
    rows = [d for d in documents if not names or any(name in key(d.get("title", "") + " " + d.get("text", "")) for name in names)]
    # Round-robin sources/authors rather than letting a prolific blog dominate.
    rows.sort(key=rank, reverse=True)
    selected, pending, authors = [], [], Counter()
    for doc in rows:
        author = doc.get("publisher_id") or doc.get("publisher") or doc.get("url")
        if authors[author] >= (3 if names else 2):
            pending.append(doc)
            continue
        selected.append(doc)
        authors[author] += 1
        if len(selected) >= limit:
            return selected
    return (selected + pending)[:limit]


def select_judge_documents(documents, day, names, limit=12):
    """Sample real dates/types/authors so one busy day cannot hide persistence.

    All current (0–30 day) material precedes comparison/undated material.
    Diversity is a sampling aid, never a substitute for semantic evidence.
    """
    if limit <= 0 or not names:
        return []
    pool = []
    for document in documents:
        text = document.get("title", "") + " " + document.get("text", "")
        if not any(name in key(text) for name in names):
            continue
        published = valid_day(document.get("published_at"))
        if published and published > day:
            continue
        age = (day - published).days if published else None
        current = age is not None and age <= 30
        pool.append({"document": document, "date": published,
                     "bucket": age // 7 if current else "comparison" if published else "undated",
                     "current": current,
                     "author": document.get("publisher_id") or document.get("publisher") or document.get("url"),
                     "type": document.get("source_type") or "unknown",
                     "signals": min(4, len(re.findall(r"유행|인기|품절|웨이팅|확산|신메뉴|판매|예약|직접|방문|먹어", text)))})
    selected, identities = [], set()
    authors, dates, buckets, types = Counter(), Counter(), Counter(), Counter()
    while len(selected) < limit:
        eligible = [row for row in pool if row["document"]["id"] not in identities and authors[row["author"]] < 3]
        if not eligible:
            break
        def rank(row):
            return (row["current"], buckets[row["bucket"]] == 0, dates[row["date"]] == 0,
                    types[row["type"]] == 0, authors[row["author"]] == 0,
                    -buckets[row["bucket"]], -dates[row["date"]], -types[row["type"]],
                    -authors[row["author"]], row["signals"], row["date"] or date.min,
                    row["document"]["id"])
        chosen = max(eligible, key=rank)
        selected.append(chosen["document"])
        identities.add(chosen["document"]["id"])
        for counts, field in ((authors, "author"), (dates, "date"), (buckets, "bucket"), (types, "type")):
            counts[chosen[field]] += 1
    return selected


def judge_documents(candidates, documents, day, per_candidate=12):
    selected = {}
    for candidate in candidates:
        for doc in select_judge_documents(documents, day, candidate_names(candidate), per_candidate):
            selected[doc["id"]] = doc
    return list(selected.values())


def prioritize_candidates(candidates, previous, documents, day, limit, mode):
    """Reserve daily discovery space and rotate the least recently checked topics."""
    def count(row):
        return len(select_documents(documents, day, 30, candidate_names(row)))
    ranked = sorted(candidates, key=lambda row: (-count(row), key(row.get("name"))))
    if mode != "daily":
        return ranked[:limit]
    tracked, new = [], []
    for row in ranked:
        old = next((old for old in previous if candidate_names(old) & candidate_names(row)), None)
        if old:
            tracked.append((row, old))
        else:
            new.append(row)
    def review_age(pair):
        metrics = pair[1].get("metrics") if isinstance(pair[1].get("metrics"), dict) else {}
        return (metrics.get("last_successful_evaluation_at") or "", key(pair[0]["name"]))
    tracked.sort(key=review_age)
    reserved_new = new[:min(4, limit)]
    tracked_limit = limit - len(reserved_new)
    established = [pair for pair in tracked if pair[1].get("status") in {"trend", "weakening"}]
    chosen = [pair[0] for pair in established[:min(4, tracked_limit)]]
    chosen_names = {key(row["name"]) for row in chosen}
    chosen += [pair[0] for pair in tracked if key(pair[0]["name"]) not in chosen_names][:tracked_limit - len(chosen)]
    chosen += reserved_new
    return (chosen + new[len(reserved_new):])[:limit]


def saved_documents(data_dir, industry, day):
    """The newest corpus snapshot already carries forward earlier web material."""
    paths = sorted((Path(data_dir) / "corpus").glob("*/" + industry + ".json"), reverse=True)
    for path in paths:
        stored_day = valid_day(path.parent.name)
        if not stored_day or not day - timedelta(days=180) <= stored_day <= day:
            continue
        snapshot = read_json(path, {})
        documents = snapshot.get("documents", []) if isinstance(snapshot, dict) else []
        if not isinstance(documents, list):
            continue
        return [d for d in documents if isinstance(d, dict)
                and (not valid_day(d.get("published_at")) or 0 <= (day - valid_day(d["published_at"])).days <= 180)]
    return []


def previous_for_contract(state, contract, day):
    """A changed meaning-review contract cannot inherit old semantic approval."""
    records = deepcopy(state.get("records", []))
    reset_count = 0
    if state.get("provider_schema_version") == contract:
        return records, reset_count
    for row in records:
        reset = False
        for evidence in row.get("evidence", []):
            if evidence.get("verification_scope") == "collector_document" and evidence.get("verified") is True:
                evidence.update(verified=False, verification_error="semantic_contract_review_pending")
                reset = True
        if reset:
            reset_count += 1
            # This is a change of validation method, not a market decline.
            if row.get("status") in {"trend", "weakening"}:
                row.update(status="candidate", stage="watch")
            row.update(review_assessment="insufficient", review_assessed_at=day.isoformat())
            metrics = row.setdefault("metrics", {})
            metrics.update(qualification_streak=0, last_qualified_at=None, last_successful_evaluation_at=None)
    return records, reset_count


def grounded_reviews(reviews, candidates, documents, day):
    """Only collector-assigned identity/date and a real quote may enter a verdict."""
    from .research_provider import SCHEMA_VERSION, is_title_only_excerpt
    from .corpus import _promotional_flag
    by_id = {d["id"]: d for d in documents}
    output, reviewed_names = [], set()
    for review in reviews:
        if not isinstance(review, dict):
            continue
        match = next((c for c in candidates if candidate_names(c) & candidate_names(review)), None)
        if match is None:
            continue
        row = {"name": match["name"], "aliases": [], "aliases_reviewed": True,
               "summary": str(review.get("summary") or match.get("summary") or ""), "evidence": []}
        assessment = review.get("current_assessment", "insufficient")
        if assessment not in {"current", "emerging", "insufficient", "not_trend"}:
            assessment = "insufficient"
        # A previously broad/incorrect alias must not make an unrelated source
        # relevant after the new semantic review has removed that alias.
        reviewed_terms = candidate_names({"name": match["name"], "aliases": review.get("aliases", [])})
        for evidence in review.get("evidence", []):
            if not isinstance(evidence, dict):
                continue
            doc = by_id.get(evidence.get("document_id"))
            excerpt = evidence.get("supporting_excerpt", "")
            if not doc or not isinstance(excerpt, str) or len(key(excerpt)) < 8:
                continue
            source_text = doc.get("title", "") + " " + doc.get("text", "")
            if key(excerpt) not in key(source_text) or not any(n in key(source_text) for n in reviewed_terms):
                continue
            published = valid_day(doc.get("published_at"))
            dated = bool(published and published <= day and doc.get("date_source"))
            kinds = [s for s in evidence.get("signal_types", []) if s in SIGNALS]
            polarity = evidence.get("polarity", "neutral")
            if (polarity == "positive" and set(kinds) & {"consumer", "adoption", "demand"}
                    and is_title_only_excerpt(doc, excerpt)):
                continue
            if assessment in ("insufficient", "not_trend") and polarity == "positive":
                polarity = "neutral"
            promotional = (evidence.get("is_promotional") is not False
                           or _promotional_flag(doc.get("is_promotional"), source_text) is True)
            trusted = doc.get("provenance") in {"naver_search_archive", "naver_search_live", "page_fetch"}
            row["evidence"].append({
                "url": doc["url"], "title": doc["title"], "excerpt": excerpt[:500],
                "published_at": published.isoformat() if published else "",
                "publisher": doc.get("publisher", ""), "publisher_id": doc.get("publisher_id", ""),
                "signal_type": kinds[0] if kinds else "media", "signal_types": kinds,
                "signal_scope": "market", "polarity": polarity,
                "is_promotional": promotional, "verified": bool(trusted and dated),
                "claim_verified": bool(trusted), "date_verified": bool(trusted and dated),
                "verification_scope": "collector_document", "verified_at": now_kst().isoformat(),
                "verification_error": None if trusted and dated else "publication_date_unconfirmed",
                "provenance": doc.get("provenance"), "document_id": doc["id"],
                "date_source": doc.get("date_source"), "source_files": doc.get("source_files", []),
                "content_scope": doc.get("content_scope", "unknown"),
                "semantic_version": SCHEMA_VERSION,
                "validation_version": VALIDATION_VERSION,
            })
        row["review_assessment"] = assessment
        row["review_assessed_at"] = day.isoformat()
        cited_text = " ".join(by_id[e["document_id"]].get("text", "") for e in row["evidence"])
        for alias in review.get("aliases", []) if isinstance(review.get("aliases"), list) else []:
            if (isinstance(alias, str) and 2 <= len(key(alias)) <= 30 and key(alias) in key(cited_text)
                    and alias != row["name"] and alias not in row["aliases"]):
                row["aliases"].append(alias)
        reviewed_names.update(candidate_names(row))
        output.append(row)
    return output, reviewed_names


def web_documents(candidates):
    from .corpus import _publisher
    documents = []
    for candidate in candidates:
        for e in candidate.get("evidence", []):
            # A fetched literal passage remains useful when its publication
            # date is unknown. It cannot become dated lifecycle proof.
            if e.get("claim_verified") is not True:
                continue
            documents.append({"id": "web:" + digest(e["url"])[:20], "url": e["url"], "title": e["title"],
                              "text": e.get("excerpt", ""),
                              "published_at": e.get("published_at", "") if e.get("date_verified") is True else "",
                              "date_source": e.get("publication_date_source", "page_metadata") if e.get("date_verified") is True else "",
                              "publisher": e.get("publisher", ""),
                              "publisher_id": _publisher({}, canonical_url(e["url"])), "provenance": "page_fetch",
                              "source_type": "unknown", "is_promotional": e.get("is_promotional"),
                              "content_scope": "page_excerpt", "source_files": []})
    return documents


def web_references(candidates):
    """Keep inspectable discovered URLs even when page/date checks are pending."""
    rows = []
    for candidate in candidates:
        row = {"name": candidate["name"], "aliases": list(candidate.get("aliases", [])), "evidence": []}
        for source in candidate.get("evidence", []):
            if not canonical_url(source.get("url")):
                continue
            evidence = dict(source)
            evidence.update(verified=False, verification_scope="research_reference_only",
                            verification_error=source.get("verification_error") or "grounded_review_pending")
            row["evidence"].append(evidence)
        rows.append(row)
    return rows


def quality_report(documents, day, candidates, records, reviewed_names, query_report, errors):
    recent = [d for d in documents if valid_day(d.get("published_at")) and 0 <= (day - valid_day(d["published_at"])).days <= 30]
    authors = {d.get("publisher_id") or d.get("publisher") or d["url"] for d in recent}
    active = [r for r in records if r.get("status") != "archived"]
    reviewed = sum(bool(candidate_names(r) & reviewed_names) for r in active)
    evidence = {e["url"] for r in records for e in r.get("evidence", []) if e.get("verified") is True}
    reasons = []
    # These are operational coverage floors, not sufficient conditions for a trend.
    if len(recent) < 40:
        reasons.append("최근 30일 자료가 적어 추가 수집이 필요합니다.")
    if len(authors) < 10:
        reasons.append("독립 작성자·발행처의 범위가 부족합니다.")
    if not candidates:
        reasons.append("구체적인 시장 항목을 발굴하지 못해 추가 조사가 필요합니다.")
    if not evidence:
        reasons.append("판정에 사용할 내용·날짜 근거가 확보되지 않았습니다.")
    if errors:
        reasons.append("조사 단계 일부가 완료되지 않았습니다.")
    candidate_reviewed = sum(bool(candidate_names(c) & reviewed_names) for c in candidates)
    baseline_ready = not reasons and candidate_reviewed == len(candidates)
    if active and reviewed < len(active):
        reasons.append("일부 항목의 최신 재검토가 완료되지 않았습니다.")
    return {"status": "sufficient" if not reasons else "insufficient", "reasons": reasons,
            "document_count": len(documents), "recent_document_count": len(recent),
            "independent_source_count": len(authors), "verified_evidence_count": len(evidence),
            "reviewed_count": reviewed, "tracked_count": len(active),
            "discovered_count": len(candidates), "assessed_candidate_count": candidate_reviewed,
            "baseline_status": "sufficient" if baseline_ready else "insufficient",
            "fresh_document_count": sum(d.get("provenance") == "naver_search_live" for d in documents),
            "query_count": len(query_report), "successful_queries": sum(q.get("status") in ("ok", "success", "cached") for q in query_report),
            "errors": errors}


def run_market_research(day=None, data_dir=DEFAULT_DATA_DIR, industries=None, mode="auto",
                        max_requests=24, offline=False, fresh=True, config=None, server_dir=SERVER_DIR):
    from .corpus import load_corpus, merge_documents, collect_fresh, select_discovery_sample
    from . import research_provider as provider
    from .evidence import EvidenceVerifier
    from .rolling_market import apply_signal_snapshot, append_information
    from .signals import load_information_documents
    day = day or now_kst().date()
    if day > now_kst().date():
        raise ValueError("미래 날짜는 조사할 수 없습니다.")
    config = dict(config or {})
    config.setdefault("api_key", os.getenv("OPENAI_API_KEY", ""))
    config.setdefault("model", os.getenv("TREND_RESEARCH_MODEL", "gpt-5.4-mini"))
    config.setdefault("review_model", os.getenv("TREND_REVIEW_MODEL", "gpt-5.4"))
    config.setdefault("review_reasoning_effort", "medium")
    config.setdefault("max_output_tokens", 8000)
    config.setdefault("max_tool_calls", 8)
    review_config = stage_config("judge", config)
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    industries = list(industries or INDUSTRIES)
    if any(i not in INDUSTRIES for i in industries):
        raise ValueError("지원하지 않는 업종입니다.")
    result = {"analysis_date": day.isoformat(), "industries": {}}
    with (data_dir / ".run.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "already_running"}
        budget = PaidStages(data_dir, day, config, max_requests)
        for industry_index, industry in enumerate(industries):
            state = read_json(latest_path(data_dir, industry), {})
            if state.get("analysis_date", "") > day.isoformat():
                raise ValueError("과거 분석은 별도 data-dir을 사용하세요.")
            if (state.get("engine_version") == VERSION and state.get("analysis_date") == day.isoformat()
                    and state.get("provider_schema_version") == provider.SCHEMA_VERSION
                    and state.get("run", {}).get("model") == config["model"]
                    and state.get("run", {}).get("review_model") == config["review_model"]
                    and not state.get("run", {}).get("offline") and not config.get("reassess")):
                refreshed = apply_signal_snapshot(state, industry, data_dir, day)
                write_json(latest_path(data_dir, industry), refreshed)
                write_json(data_dir / "history" / day.isoformat() / (industry + ".json"), refreshed)
                result["industries"][industry] = "cached"
                continue
            active_mode = ("daily" if state.get("engine_version") == VERSION and state.get("baseline_completed") else "bootstrap") if mode == "auto" else mode
            # Reserve ordinary discovery + three review batches where possible,
            # and at least discovery + one review for every remaining industry.
            # Cached stages still pass before this ceiling and spend nothing.
            remaining_industries = len(industries) - industry_index
            available = max(0, max_requests - len(budget.ledger["attempts"]))
            per_remaining = next((minimum for minimum in (4, 2, 1)
                                  if available >= minimum * remaining_industries), 0)
            budget.request_ceiling = max_requests - per_remaining * (remaining_industries - 1)
            saved = saved_documents(data_dir, industry, day)
            # Existing cumulative documents are the baseline after bootstrap.
            # Daily runs add one new batch instead of importing/researching a
            # moving seven-day archive from scratch.
            accumulated = saved + load_information_documents(industry, data_dir, day)
            documents = merge_documents(accumulated or load_corpus(industry, day, server_dir=server_dir))
            fresh_result = {"documents": [], "queries": [], "errors": []}
            errors = []
            if fresh and not offline:
                fresh_result = collect_fresh(industry, day, {"mode": active_mode, "max_queries": 8 if active_mode == "bootstrap" else 4,
                                                           "per_query_limit": 100}, data_dir / "search_cache")
                documents = merge_documents(documents + fresh_result.get("documents", []))
                errors.extend(fresh_result.get("errors", []))
                append_information(data_dir, industry, day, fresh_result.get("documents", []))
            write_json(data_dir / "corpus" / day.isoformat() / (industry + ".json"),
                       {"documents": documents, "queries": fresh_result.get("queries", []), "analysis_date": day.isoformat()})
            previous, contract_reset_count = previous_for_contract(state, provider.SCHEMA_VERSION, day)
            exclusions = load_exclusions(data_dir, industry)
            hidden_records = [row for row in previous if is_excluded(row, exclusions)]
            previous = visible_records(previous, exclusions)
            candidates, discoveries, references, reviewed_names = [], [], [], set()
            research_calls_before = len(budget.ledger["attempts"])
            if not offline:
                try:
                    sample = select_discovery_sample(documents, day, 80)
                    recent_count = sum(bool(valid_day(d.get("published_at"))
                                            and 0 <= (day - valid_day(d["published_at"])).days <= 30) for d in documents)
                    queries = fresh_result.get("queries", [])
                    collection_failed = bool(queries) and not any(q.get("status") in {"ok", "cached", "success"} for q in queries)
                    if sample and recent_count >= 10 and not collection_failed:
                        found = budget.call(industry, "discover", sample,
                                            lambda: provider.discover(industry, day, sample, config))
                    else:
                        found = budget.call(industry, "blind_web", [],
                                            lambda: provider.deep_research(industry, day, [], config))
                        checked = EvidenceVerifier(data_dir / "source_checks", day, max_fetches=32).verify_candidates(found.get("candidates", []))
                        documents = merge_documents(documents + web_documents(checked))
                        references.extend(web_references(checked))
                    candidates = merge_candidates(visible_records(found.get("candidates", []), exclusions))
                    references = visible_records(references, exclusions)
                    # Review established tracked topics with supporting material,
                    # while preserving unreviewed old entries as pending.
                    supported_old = [{"name": r["name"], "aliases": list(r.get("aliases", [])),
                                      "summary": r.get("summary", "")} for r in previous if r.get("status") != "archived"
                                     and select_documents(documents, day, 1, candidate_names(r))]
                    candidates = merge_candidates(candidates + supported_old)
                    candidates = prioritize_candidates(candidates, previous, documents, day,
                                                       16 if active_mode == "bootstrap" else 12, active_mode)
                    for start in range(0, len(candidates), 4):
                        batch = candidates[start:start + 4]
                        selected = judge_documents(batch, documents, day)
                        if not selected:
                            continue
                        judged = budget.call(industry, "judge", {"candidates": batch, "documents": selected},
                                             lambda b=batch, d=selected: provider.judge(industry, day, b, d, review_config))
                        rows, covered = grounded_reviews(judged.get("reviews", []), batch, selected, day)
                        discoveries.extend(rows)
                        reviewed_names.update(covered)
                    # A single targeted follow-up is distinct from the blind
                    # discovery; do not endlessly ask the same broad question.
                    def evidence_count(candidate):
                        return len({e["url"] for row in discoveries if candidate_names(row) & candidate_names(candidate)
                                    for e in row.get("evidence", []) if e.get("verified") is True
                                    and e.get("polarity") == "positive" and e.get("is_promotional") is False})
                    lacking = [c for c in candidates if evidence_count(c) < 3][:3]
                    if lacking:
                        expanded = budget.call(industry, "targeted_web", lacking,
                                               lambda: provider.deep_research(industry, day, lacking, config), reserve_after=1)
                        checked = EvidenceVerifier(data_dir / "source_checks", day, max_fetches=32).verify_candidates(expanded.get("candidates", []))
                        extra_docs = web_documents(checked)
                        documents = merge_documents(documents + extra_docs)
                        references.extend(web_references(checked))
                        selected = judge_documents(lacking, documents, day)
                        if selected:
                            judged = budget.call(industry, "judge_followup", {"candidates": lacking, "documents": selected},
                                                 lambda: provider.judge(industry, day, lacking, selected, review_config))
                            rows, covered = grounded_reviews(judged.get("reviews", []), lacking, selected, day)
                            discoveries.extend(rows)
                            reviewed_names.update(covered)
                except Exception as exc:
                    errors.append(getattr(exc, "safe_reason", str(exc) if isinstance(exc, ResearchBudgetError) else type(exc).__name__))
            else:
                errors.append("offline_corpus_inspection")
            # Newly discovered items remain visible even if a review is pending.
            discoveries = merge_candidates(discoveries + references + [dict(c, evidence=[]) for c in candidates if not candidate_names(c) & reviewed_names])
            checked_ids = {r["id"] for r in previous if candidate_names(r) & reviewed_names}
            from .run_daily import _evaluate
            assessed = [row for row in discoveries if candidate_names(row) & reviewed_names]
            pending = [row for row in discoveries if not candidate_names(row) & reviewed_names]
            records = _evaluate(industry, day, assessed, previous, checked_ids, bool(reviewed_names), retain_observations=True)
            # Unchecked references/labels must not make _evaluate consider an
            # old topic reviewed and expire or promote it without a verdict.
            if pending:
                pending_names = set().union(*(candidate_names(row) for row in pending))
                pending_old = [row for row in records if candidate_names(row) & pending_names]
                records = [row for row in records if not candidate_names(row) & pending_names]
                records += evaluate_industry(industry, day, pending, pending_old, collection_ok=False)
                records.sort(key=lambda row: (row["name"], row["id"]))
            records = visible_records(records, exclusions)
            quality = quality_report(documents, day, candidates, records, reviewed_names, fresh_result.get("queries", []), errors)
            status = "success" if quality["status"] == "sufficient" else "partial" if documents else "unavailable"
            timestamp = now_kst().isoformat()
            snapshot = {"schema_version": 2, "engine_version": VERSION,
                        "provider_schema_version": provider.SCHEMA_VERSION, "industry": industry,
                        "analysis_date": day.isoformat(), "evaluated_at": timestamp, "records": records + hidden_records,
                        "collection_status": status, "quality": quality, "research_mode": active_mode,
                        "baseline_completed": bool(state.get("baseline_completed") or quality["baseline_status"] == "sufficient"),
                        "last_success_at": timestamp if status == "success" else state.get("last_success_at"),
                        "last_success_date": day.isoformat() if status == "success" else state.get("last_success_date"),
                        "run": {"error": errors[0] if errors else None, "model": config["model"],
                                "review_model": config["review_model"], "review_reasoning_effort": config["review_reasoning_effort"],
                                "daily_requests_used": len(budget.ledger["attempts"]), "daily_request_limit": max_requests,
                                "requests_this_industry": len(budget.ledger["attempts"]) - research_calls_before,
                                "checked_count": quality["reviewed_count"], "unchecked_count": quality["tracked_count"] - quality["reviewed_count"],
                                "contract_reset_count": contract_reset_count,
                                "offline": offline}}
            # Include fetched web passages and carry-forward documents in the
            # durable corpus, not just the initial NAVER collection snapshot.
            write_json(data_dir / "corpus" / day.isoformat() / (industry + ".json"),
                       {"documents": documents, "queries": fresh_result.get("queries", []), "analysis_date": day.isoformat()})
            write_json(data_dir / "assessments" / day.isoformat() / (industry + ".json"),
                       {"version": VERSION, "candidates": candidates, "assessed": discoveries,
                        "reviewed_names": sorted(reviewed_names), "quality": quality})
            snapshot = apply_signal_snapshot(snapshot, industry, data_dir, day, documents)
            write_json(data_dir / "history" / day.isoformat() / (industry + ".json"), snapshot)
            write_json(latest_path(data_dir, industry), snapshot)
            result["industries"][industry] = {"status": status, "documents": len(documents),
                                            "recent_documents": quality["recent_document_count"],
                                            "trends": sum(r["status"] == "trend" for r in records),
                                            "candidates": sum(r["status"] == "candidate" for r in records),
                                            "verified_sources": quality["verified_evidence_count"], "errors": errors}
        result["requests_used"] = len(budget.ledger["attempts"])
        result["cache_hits"] = budget.cache_hits
    return result


def _replay_row(row, documents, day, semantic_version):
    """Recheck recorded claims without requesting a new semantic judgment."""
    by_id = {doc["id"]: doc for doc in documents}
    original = row.get("evidence", [])
    def approved(source):
        return (bool(semantic_version) and source.get("semantic_version") == semantic_version
                and source.get("verification_error") != "semantic_contract_review_pending")
    review = {"name": row["name"], "aliases": list(row.get("aliases", [])), "summary": row.get("summary", ""),
              "current_assessment": row.get("review_assessment", "current"), "evidence": []}
    for source in original:
        if source.get("verification_scope") != "collector_document" or not approved(source):
            continue
        review["evidence"].append({"document_id": source.get("document_id"),
                                   "supporting_excerpt": source.get("excerpt", ""),
                                   "signal_types": source.get("signal_types", [source.get("signal_type", "media")]),
                                   "polarity": source.get("polarity", "neutral"),
                                   "is_promotional": source.get("is_promotional")})
    grounded = grounded_reviews([review], [row], documents, day)[0] if review["evidence"] else []
    checked = {(source["document_id"], key(source["excerpt"])): source
               for item in grounded for source in item.get("evidence", [])}
    result = deepcopy(row)
    result["evidence"] = []
    changes = 0
    for source in original:
        updated = deepcopy(source)
        if source.get("verification_scope") == "collector_document":
            if not approved(source):
                # A literal/date match proves attribution only. Neither a new
                # record-level verdict nor a replay may grant semantic approval
                # to an old or explicitly quarantined source.
                updated.update(verified=False, verification_error="semantic_contract_review_pending")
                if source.get("verified") is True:
                    changes += 1
                result["evidence"].append(updated)
                continue
            replacement = checked.get((source.get("document_id"), key(source.get("excerpt"))))
            if replacement:
                updated.update(replacement)
                updated["semantic_version"] = source["semantic_version"]
            else:
                updated.update(verified=False, claim_verified=False,
                               verification_error="deterministic_validation_rejected")
                doc = by_id.get(source.get("document_id"))
                if doc and doc.get("is_promotional") is True:
                    updated["is_promotional"] = True
            updated["validation_version"] = VALIDATION_VERSION
        # Pure research references retain their unverified state. Replaying
        # them must never replace actual page collection or a semantic review.
        elif source.get("verified") is True:
            updated.update(verified=False, verification_error="saved_document_review_required",
                           validation_version=VALIDATION_VERSION)
        fields = ("verified", "claim_verified", "date_verified", "is_promotional", "polarity", "published_at", "signal_types")
        if any(updated.get(field) != source.get(field) for field in fields):
            changes += 1
        result["evidence"].append(updated)
    if row.get("aliases_reviewed") is True and grounded:
        result["aliases"] = grounded[0]["aliases"]
    return result, changes


def replay_market_research(day=None, data_dir=DEFAULT_DATA_DIR, industries=None):
    """Replay exact saved inputs with local validation; no API or network calls.

    This corrects source validation, not the model's recorded semantic opinion.
    Coverage and collection errors remain those of the original investigation.
    """
    from .corpus import _promotional_flag
    from .run_daily import _evaluate
    day = day or now_kst().date()
    if not isinstance(day, date) or day > now_kst().date():
        raise ValueError("저장 자료 재검증 날짜가 올바르지 않습니다.")
    data_dir = Path(data_dir)
    industries = list(industries or INDUSTRIES)
    if any(industry not in INDUSTRIES for industry in industries):
        raise ValueError("지원하지 않는 업종입니다.")
    if not data_dir.is_dir():
        raise ValueError("재검증할 저장 자료 디렉터리가 없습니다.")
    report = {"analysis_date": day.isoformat(), "replay": True, "requests_this_run": 0,
              "validation_version": VALIDATION_VERSION, "industries": {}}
    with (data_dir / ".run.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "already_running"}
        inputs = {}
        # Validate every requested industry before publishing any corrections.
        for industry in industries:
            paths = {"assessment": data_dir / "assessments" / day.isoformat() / (industry + ".json"),
                     "corpus": data_dir / "corpus" / day.isoformat() / (industry + ".json"),
                     "snapshot": data_dir / "history" / day.isoformat() / (industry + ".json")}
            if any(not path.is_file() for path in paths.values()):
                raise ValueError("{}의 해당 날짜 assessments/corpus/history 저장 자료가 모두 필요합니다.".format(industry))
            values = {name: read_json(path) for name, path in paths.items()}
            assessment, corpus, snapshot = values["assessment"], values["corpus"], values["snapshot"]
            if not all(isinstance(value, dict) for value in values.values()):
                raise ValueError("저장된 재검증 입력 형식이 올바르지 않습니다.")
            if (corpus.get("analysis_date") != day.isoformat() or snapshot.get("analysis_date") != day.isoformat()
                    or not all(isinstance(assessment.get(name), list) for name in ("assessed", "candidates", "reviewed_names"))
                    or not isinstance(assessment.get("quality"), dict) or not isinstance(snapshot.get("records"), list)
                    or not isinstance(corpus.get("documents"), list) or not isinstance(corpus.get("queries"), list)):
                raise ValueError("저장 자료의 날짜 또는 필수 재검증 필드가 올바르지 않습니다.")
            latest = read_json(latest_path(data_dir, industry), {})
            if latest.get("analysis_date", "") > day.isoformat():
                raise ValueError("과거 재검증으로 최신 결과를 덮어쓸 수 없습니다.")
            documents = corpus["documents"]
            if (any(not isinstance(doc, dict) or not isinstance(doc.get("id"), str) or not doc.get("id")
                    or not isinstance(doc.get("text"), str) for doc in documents)
                    or len({doc["id"] for doc in documents}) != len(documents)):
                raise ValueError("저장 원문의 고유 ID 또는 본문이 올바르지 않습니다.")
            inputs[industry] = (paths, values)
        for industry in industries:
            paths, values = inputs[industry]
            assessment, corpus, snapshot = (deepcopy(values[name]) for name in ("assessment", "corpus", "snapshot"))
            documents = corpus["documents"]
            for doc in documents:
                doc["is_promotional"] = _promotional_flag(doc.get("is_promotional"), doc.get("title", "") + " " + doc["text"])
            semantic_version = snapshot.get("provider_schema_version", "")
            discoveries, corrected_source_count = [], 0
            for row in assessment["assessed"]:
                corrected, changes = _replay_row(row, documents, day, semantic_version)
                discoveries.append(corrected)
                corrected_source_count += changes
            previous, corrected_records = [], {}
            for row in snapshot["records"]:
                corrected, changes = _replay_row(row, documents, day, semantic_version)
                if changes:
                    corrected_records[row["id"]] = {"previous_status": row.get("status"), "source_count": changes}
                    # Remove the approval inherited from invalid evidence before
                    # lifecycle merging, so an old same-URL positive cannot win.
                    if row.get("status") in {"trend", "weakening"}:
                        corrected.update(status="candidate", stage="watch")
                        corrected.setdefault("metrics", {}).update(qualification_streak=0, last_qualified_at=None)
                previous.append(corrected)
            reviewed_names = set(assessment["reviewed_names"])
            reviewed = [row for row in discoveries if candidate_names(row) & reviewed_names]
            pending = [row for row in discoveries if not candidate_names(row) & reviewed_names]
            checked_ids = {row["id"] for row in previous if candidate_names(row) & reviewed_names}
            records = _evaluate(industry, day, reviewed, previous, checked_ids, bool(reviewed_names), retain_observations=True)
            if pending:
                pending_names = set().union(*(candidate_names(row) for row in pending))
                pending_old = [row for row in records if candidate_names(row) & pending_names]
                records = [row for row in records if not candidate_names(row) & pending_names]
                records += evaluate_industry(industry, day, pending, pending_old, collection_ok=False)
            original_records = {row["id"]: row for row in snapshot["records"]}
            for row in records:
                correction = corrected_records.get(row["id"])
                prior_correction = original_records.get(row["id"], {}).get("validation_correction")
                if (row["status"] == "candidate" and ((correction and correction["previous_status"] in {"trend", "weakening"})
                                                        or (prior_correction and prior_correction.get("previous_status") in {"trend", "weakening"}))):
                    row["reason"] = "근거 검증을 정정해 트렌드 판정을 재검토 중입니다. 시장 수요 감소를 뜻하지 않습니다."
                    for event in row.get("history", []):
                        if event.get("date") == day.isoformat() and event.get("record_id") == row["id"]:
                            event["reason"] = row["reason"]
                if correction:
                    row["validation_correction"] = dict(correction, version=VALIDATION_VERSION)
                elif prior_correction:
                    row["validation_correction"] = deepcopy(prior_correction)
            records.sort(key=lambda row: (row["name"], row["id"]))
            original_quality = assessment["quality"]
            errors = deepcopy(original_quality.get("errors", []))
            quality = quality_report(documents, day, assessment["candidates"], records, reviewed_names, corpus["queries"], errors)
            # No search or semantic review took place: preserve the original
            # coverage claims, backlog and query failures exactly.
            for field in ("document_count", "recent_document_count", "independent_source_count", "fresh_document_count",
                          "query_count", "successful_queries", "reviewed_count", "tracked_count", "discovered_count",
                          "assessed_candidate_count", "baseline_status"):
                if field in original_quality:
                    quality[field] = deepcopy(original_quality[field])
            quality["reasons"] = list(dict.fromkeys(original_quality.get("reasons", []) + quality["reasons"]))
            quality["status"] = "insufficient" if quality["reasons"] or original_quality.get("status") == "insufficient" else "sufficient"
            timestamp = now_kst().isoformat()
            replay = {"version": VALIDATION_VERSION, "replayed_at": timestamp, "requests_used": 0,
                      "corrected_source_count": corrected_source_count, "corrected_record_count": len(corrected_records)}
            assessment.update(assessed=discoveries, quality=quality, validation_replay=replay)
            corpus["validation_version"] = VALIDATION_VERSION
            snapshot.update(records=records, evaluated_at=timestamp, quality=quality, validation_replay=replay,
                            collection_status="success" if quality["status"] == "sufficient" else "partial" if documents else "unavailable")
            snapshot.setdefault("run", {}).update(replay=True, requests_on_replay=0)
            write_json(paths["corpus"], corpus)
            write_json(paths["assessment"], assessment)
            write_json(paths["snapshot"], snapshot)
            write_json(latest_path(data_dir, industry), snapshot)
            report["industries"][industry] = {"status": snapshot["collection_status"],
                                               "trends": sum(row["status"] == "trend" for row in records),
                                               "candidates": sum(row["status"] == "candidate" for row in records),
                                               "verified_sources": quality["verified_evidence_count"],
                                               "corrected_records": len(corrected_records), "errors": errors}
        ledger = read_json(data_dir / "runs" / (day.isoformat() + ".json"), {})
        report["requests_used"] = len(ledger.get("attempts", []))
    return report
