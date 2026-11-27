"""Deterministic, conservative lifecycle rules; no network or model calls.

Source counts describe the collected evidence, never market growth. A verified
flag is a trust boundary: callers must set it only after checking the cited
source, not by copying a model's self-reported confidence.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta
import ipaddress
import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import NAMESPACE_URL, uuid5


RECENT_DAYS = 30
INDUSTRY_RECENT_DAYS = {"accommodation": 60, "experience-tourism": 60, "experience": 60, "festival": 90}
CANDIDATE_STALE_DAYS = 60
TREND_STALE_DAYS = 90
SIGNAL_TYPES = {"consumer", "adoption", "demand", "media", "official"}
STATUSES = {"candidate", "trend", "weakening", "archived"}
_TRACKING_PARAMS = {
    "fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid", "igshid",
    "ref", "referrer", "source", "campaign", "spm", "yclid", "si",
}
_MULTIPART_SUFFIXES = {
    "co.kr", "or.kr", "go.kr", "ac.kr", "ne.kr", "re.kr", "pe.kr",
    "co.uk", "org.uk", "gov.uk", "ac.uk", "com.au", "net.au", "org.au",
    "co.jp", "or.jp", "ac.jp", "co.nz", "com.cn", "com.tw", "com.sg",
    "co.in", "com.br", "com.hk", "co.za", "com.mx", "com.tr",
}


def _text(value: object, limit: int = 1000) -> str:
    return str(value).strip()[:limit] if isinstance(value, (str, int, float)) else ""


def _normal(value: object) -> str:
    return " ".join(unicodedata.normalize("NFKC", _text(value)).casefold().split())


def _title_key(value: str) -> str:
    return "".join(char for char in _normal(value) if char.isalnum())


def _date(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def canonical_url(value: object) -> str | None:
    """Return a safe public HTTP(S) URL with tracking parameters removed.

    This validates literal hosts; callers fetching URLs must additionally check
    resolved addresses and redirects to protect against DNS rebinding.
    """
    if not isinstance(value, str) or len(value) > 4096:
        return None
    value = value.strip()
    if not value or any(ord(char) < 33 for char in value) or "\\" in value:
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in {"http", "https"} or parsed.username or parsed.password:
            return None
        host = (parsed.hostname or "").rstrip(".").encode("idna").decode("ascii").lower()
        if not host or "." not in host or host.endswith((".localhost", ".local", ".internal", ".test", ".invalid")):
            return None
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if address is not None:
            if not address.is_global:
                return None
        else:
            if not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part) for part in host.split(".")):
                return None
            # Reject legacy numeric/hex IP spellings that URL clients may
            # interpret as a local address (e.g. 127.1 or 0x7f.0.0.1).
            if not re.search(r"[a-z]", host.split(".")[-1]):
                return None
        if host.startswith("www."):
            host = host[4:]
        port = parsed.port
        if port not in {None, 80, 443}:
            return None
        query = sorted((key, val) for key, val in parse_qsl(parsed.query, keep_blank_values=True)
                       if not key.lower().startswith("utm_") and key.lower() not in _TRACKING_PARAMS)
        # HTTP and HTTPS citations of the same article count as one source.
        return urlunsplit((parsed.scheme.lower(), host, parsed.path or "/", urlencode(query), ""))
    except (UnicodeError, ValueError):
        return None


def _url_key(url: str) -> str:
    parsed = urlsplit(url)
    return urlunsplit(("", parsed.netloc, parsed.path.rstrip("/") or "/", parsed.query, ""))


def _publisher_host(url: str) -> str:
    """Group subdomains together unless an independently checked author exists."""
    host = urlsplit(url).hostname or ""
    parts = host.split(".")
    width = 3 if ".".join(parts[-2:]) in _MULTIPART_SUFFIXES else 2
    return ".".join(parts[-width:])


def _collector_publisher_id(item: dict, url: str) -> str | None:
    """Only collector-attributed Naver blog accounts may bypass portal grouping.

    A model-supplied publisher label is insufficient: the account must also
    match the actual source URL. Copies still share their original publisher.
    """
    if item.get("verification_scope") != "collector_document":
        return None
    publisher_id = item.get("publisher_id")
    if not isinstance(publisher_id, str) or not re.fullmatch(r"naver-blog:[a-z0-9_-]{2,64}", publisher_id):
        return None
    parsed = urlsplit(url)
    if parsed.hostname not in {"blog.naver.com", "m.blog.naver.com"}:
        return None
    account = dict(parse_qsl(parsed.query)).get("blogId", "")
    if not account:
        account = parsed.path.strip("/").split("/")[0]
    return publisher_id if publisher_id == "naver-blog:" + account.lower() else None


def _clean_evidence(items: list, today: date, observed: date) -> list[dict]:
    result = []
    for item in items:
        if not isinstance(item, dict):
            continue
        url = canonical_url(item.get("url"))
        title = _text(item.get("title"), 500)
        if not url or not title:
            continue
        published = _date(item.get("published_at"))
        if published and published > today:
            continue
        first_observed = _date(item.get("first_observed_at")) or observed
        if first_observed > today:
            first_observed = today
        origin = canonical_url(item.get("origin_url"))
        evidence = {
            "url": url,
            "title": title,
            "published_at": published.isoformat() if published else None,
            "publisher": _text(item.get("publisher"), 200) or _publisher_host(origin or url),
            "signal_type": item.get("signal_type") if isinstance(item.get("signal_type"), str)
            and item.get("signal_type") in SIGNAL_TYPES else "media",
            # Unknown promotional status must never silently count as organic.
            "is_promotional": item.get("is_promotional") is not False,
            "excerpt": _text(item.get("excerpt"), 600),
            "verified": item.get("verified") is True,
            "polarity": _polarity(item),
            "first_observed_at": first_observed.isoformat(),
        }
        if origin:
            evidence["origin_url"] = origin
        publisher_id = _collector_publisher_id(item, origin or url)
        if publisher_id:
            evidence["publisher_id"] = publisher_id
        signal_types = item.get("signal_types", [])
        evidence["signal_types"] = sorted({evidence["signal_type"]} | {
            signal for signal in signal_types if isinstance(signal, str) and signal in SIGNAL_TYPES
        }) if isinstance(signal_types, list) else [evidence["signal_type"]]
        evidence["signal_scope"] = "individual_event" if item.get("signal_scope") == "individual_event" else "market"
        for key in ("verification_scope", "claim_verified", "date_verified"):
            if key in item:
                evidence[key] = item[key]
        for key in ("verification_error", "verified_at", "publication_date_source", "document_id", "date_source", "content_scope",
                    "semantic_version", "validation_version"):
            if key in item:
                evidence[key] = _text(item[key], 300)
        for key in ("source_files", "provenance"):
            if isinstance(item.get(key), (dict, list, str)):
                evidence[key] = deepcopy(item[key])
        result.append(evidence)
    return result


def _merge_source(existing: dict, item: dict) -> dict:
    """Refresh diagnostics without letting an unverified date replace proof."""
    first_observed = min(existing["first_observed_at"], item["first_observed_at"])

    def quality(row):
        return (_confirmed(row), row.get("date_verified") is True,
                row.get("claim_verified") is True)

    old_quality, new_quality = quality(existing), quality(item)
    if new_quality != old_quality:
        result = deepcopy(item if new_quality > old_quality else existing)
        result["first_observed_at"] = first_observed
        return result
    # Two unsuccessful checks may still differ materially: a later check can
    # verify the excerpt even when its date is unresolved. Preserve that result
    # and its timestamp instead of keeping yesterday's unknown-date error.
    use_new = _text(item.get("verified_at")) >= _text(existing.get("verified_at"))
    result = deepcopy(item if use_new else existing)
    result["first_observed_at"] = first_observed
    if _confirmed(existing) and _confirmed(item):
        dated = [row["published_at"] for row in (existing, item) if row["published_at"]]
        result["published_at"] = min(dated) if dated else None
        result["is_promotional"] = existing["is_promotional"] or item["is_promotional"]
        result["signal_types"] = sorted(set(existing["signal_types"]) | set(item["signal_types"]))
        if existing["signal_type"] != item["signal_type"]:
            result["signal_type"] = "media"
        if existing["polarity"] != item["polarity"]:
            result["polarity"] = "neutral"
    return result


def _dedupe_evidence(items: list[dict]) -> list[dict]:
    """Keep conservative attributes when the same article is cited repeatedly."""
    by_url: dict[str, dict] = {}
    for item in items:
        key = _url_key(item.get("origin_url") or item["url"])
        if key not in by_url:
            by_url[key] = deepcopy(item)
            continue
        by_url[key] = _merge_source(by_url[key], item)
    # Copies with identical normalized headlines are one evidentiary item even
    # when syndication omits an origin URL. Promotion never counts copies twice.
    by_title: dict[str, dict] = {}
    for item in by_url.values():
        key = _title_key(item["title"]) or _url_key(item["url"])
        if key not in by_title:
            by_title[key] = item
            continue
        by_title[key] = _merge_source(by_title[key], item)
    return sorted(by_title.values(), key=lambda item: (item["published_at"] or "", item["url"]), reverse=True)


def _independent_groups(items: list[dict]) -> int:
    groups: list[set[str]] = []
    for item in items:
        publisher_id = _collector_publisher_id(item, item.get("origin_url") or item["url"])
        if publisher_id:
            identities = {"account:" + publisher_id}
        else:
            identities = {"host:" + _publisher_host(item["url"]), "publisher:" + _normal(item["publisher"])}
            if item.get("origin_url"):
                identities.add("host:" + _publisher_host(item["origin_url"]))
        touching = [group for group in groups if group & identities]
        for group in touching:
            identities |= group
            groups.remove(group)
        groups.append(identities)
    return len(groups)


def _confirmed(item: dict) -> bool:
    if item.get("verified") is not True:
        return False
    if item.get("verification_scope") == "tool_source_only":
        return False
    if "verification_scope" in item:
        return (item.get("verification_scope") in {"tool_source_and_page", "page_excerpt_and_date", "collector_document"}
                and item.get("claim_verified") is True and item.get("date_verified") is True)
    return item.get("claim_verified", True) is True and item.get("date_verified", True) is True


def _polarity(item: dict) -> str:
    value = item.get("polarity")
    if isinstance(value, str) and value in {"positive", "negative", "neutral"}:
        return value
    # Legacy trusted fixtures predate polarity. Provider-scoped evidence has
    # no such exemption: a source's existence alone says nothing about demand.
    return "positive" if "polarity" not in item and "verification_scope" not in item else "neutral"


def _metrics(evidence: list[dict], today: date, industry: str = "") -> dict:
    recent_days = INDUSTRY_RECENT_DAYS.get(industry, RECENT_DAYS)
    organic = [item for item in evidence if item["published_at"]
               and not item["is_promotional"] and _confirmed(item)]
    recent_organic = [item for item in organic
                      if 0 <= (today - _date(item["published_at"])).days <= recent_days]
    recent = [item for item in recent_organic if item["polarity"] == "positive"]
    negatives = [item for item in recent_organic if item["polarity"] == "negative"
                 and item.get("signal_scope") != "individual_event"]
    signals = sorted({signal for item in recent for signal in item["signal_types"]})
    current_count = sum((today - _date(item["published_at"])).days <= RECENT_DAYS for item in recent)
    publishers = _independent_groups(recent)
    dates = sorted(_date(item["published_at"]) for item in recent)
    all_organic_dates = [_date(item["published_at"]) for item in organic]
    positive_dates = [_date(item["published_at"]) for item in organic if item["polarity"] == "positive"]
    negative_dates = [_date(item["published_at"]) for item in negatives]
    latest_positive = max(positive_dates) if positive_dates else None
    latest_negative = max(negative_dates) if negative_dates else None
    negative_publishers = _independent_groups(negatives)
    corroborated_negative = bool(len(negatives) >= 2 and negative_publishers >= 2
                                  and (latest_positive is None or latest_negative >= latest_positive))
    qualifies = (len(recent) >= 3 and publishers >= 3 and current_count >= 1 and len(signals) >= 2
                 and bool(set(signals) & {"consumer", "demand"})
                 and bool(set(signals) & {"adoption", "official"})
                 and not corroborated_negative)
    return {
        "recent_source_count": len(recent),
        "current_source_count": current_count,
        "independent_publisher_count": publishers,
        "signal_types": signals,
        "qualifies": qualifies,
        "evidence_span_days": (dates[-1] - dates[0]).days if dates else 0,
        "latest_evidence_at": max(all_organic_dates).isoformat() if all_organic_dates else None,
        "latest_positive_evidence_at": latest_positive.isoformat() if latest_positive else None,
        "latest_negative_evidence_at": latest_negative.isoformat() if latest_negative else None,
        "negative_source_count": len(negatives),
        "negative_independent_publisher_count": negative_publishers,
        "corroborated_negative": corroborated_negative,
        "market_momentum": "weakening" if corroborated_negative else "not_measured",
        "new_evidence_count": sum(item["first_observed_at"] == today.isoformat() for item in recent),
        "freshness_window_days": recent_days,
    }


def _names(item: dict) -> list[str]:
    values = [item.get("name")]
    if isinstance(item.get("aliases"), list):
        values.extend(item["aliases"])
    return list(dict.fromkeys(_text(value, 200) for value in values if _text(value, 200)))


def _cluster(previous: list[dict], discoveries: list[dict]) -> list[dict]:
    """Only exact normalized names or explicitly supplied aliases may merge."""
    groups: list[dict] = []
    for previous_item, items in ((True, previous), (False, discoveries)):
        for item in items:
            if not isinstance(item, dict) or not _text(item.get("name"), 200):
                continue
            keys = {_normal(name) for name in _names(item)}
            matching = [group for group in groups if group["keys"] & keys]
            merged = {"keys": keys, "previous": [], "discoveries": []}
            for group in matching:
                merged["keys"] |= group["keys"]
                merged["previous"].extend(group["previous"])
                merged["discoveries"].extend(group["discoveries"])
                groups.remove(group)
            merged["previous" if previous_item else "discoveries"].append(item)
            groups.append(merged)
    return groups


def _history(previous: list[dict], record: dict, today: date) -> list[dict]:
    entries: list[dict] = []
    for item in previous:
        for event in item.get("history", []) if isinstance(item.get("history"), list) else []:
            if not isinstance(event, dict):
                continue
            entry = deepcopy(event)
            entry.setdefault("record_id", item.get("id", record["id"]))
            if entry.get("date") == today.isoformat() and entry["record_id"] == record["id"]:
                continue
            if entry not in entries:
                entries.append(entry)
    entries.append({
        "date": today.isoformat(), "record_id": record["id"],
        "status": record["status"], "stage": record["stage"], "reason": record["reason"],
        "recent_source_count": record["metrics"]["recent_source_count"],
        "independent_publisher_count": record["metrics"]["independent_publisher_count"],
        "negative_source_count": record["metrics"]["negative_source_count"],
        "collection_ok": record["metrics"]["collection_ok"],
    })
    return sorted(entries, key=lambda event: (_text(event.get("date")), _text(event.get("record_id"))))


def evaluate_industry(industry: str, analysis_date: date, discoveries: list[dict],
                      previous_records: list[dict], collection_ok: bool = True,
                      retain_observations: bool = False) -> list[dict]:
    """Reevaluate every known topic and return JSON-serializable daily records.

    Promotion requires three independent dated non-promotional sources and both
    consumer/demand and adoption/official signals. It also requires two
    consecutive successful qualifying evaluation days, or a dated evidence
    span of at least seven days. An outage never advances or reverses status.
    Inputs are not mutated; replaying an evaluation on its date is idempotent.
    """
    today = _date(analysis_date)
    if today is None:
        raise ValueError("analysis_date must be a date or an ISO date string")
    if not isinstance(industry, str) or not industry.strip():
        raise ValueError("industry must be nonempty")
    previous = [deepcopy(item) for item in previous_records if isinstance(item, dict)
                and item.get("industry", industry) == industry]
    # Offline migration and partial failures may contribute candidate labels,
    # while the failed-collection branch freezes all lifecycle judgments.
    incoming = deepcopy(discoveries)
    # A semantic review can correct aliases mistakenly added by an earlier
    # discovery. Prune those before clustering, otherwise an old broad alias
    # would merge unrelated concepts before the corrected list takes effect.
    for reviewed in incoming:
        if (not isinstance(reviewed, dict) or reviewed.get("aliases_reviewed") is not True
                or not isinstance(reviewed.get("aliases"), list)):
            continue
        for record in previous:
            if ((reviewed.get("id") and reviewed.get("id") == record.get("id"))
                    or _normal(reviewed.get("name")) == _normal(record.get("name"))):
                record["aliases"] = list(reviewed["aliases"])
    results = []
    for group in _cluster(previous, incoming):
        old = sorted(group["previous"], key=lambda item: (_text(item.get("first_seen")) or today.isoformat(),
                                                         _text(item.get("id"))))
        discovered = group["discoveries"]
        base = old[0] if old else discovered[0]
        first_seen = min([_date(item.get("first_seen")) or today for item in old] or [today])
        first_seen = min(first_seen, today)
        name = _text(base["name"], 200)
        record_id = _text(base.get("id"), 200) if old else ""
        record_id = record_id or str(uuid5(NAMESPACE_URL, "trend:" + industry + ":" + _normal(name)))
        names = list(dict.fromkeys(value for item in old + discovered for value in _names(item)))
        collected = []
        for item in old:
            collected.extend(_clean_evidence(item.get("evidence", []) if isinstance(item.get("evidence"), list) else [],
                                             today, _date(item.get("first_seen")) or first_seen))
        for item in discovered:
            collected.extend(_clean_evidence(item.get("evidence", []) if isinstance(item.get("evidence"), list) else [],
                                             today, today))
        evidence = _dedupe_evidence(collected)
        metrics = _metrics(evidence, today, industry)
        assessment_row = next((item for item in reversed(old + discovered)
                               if item.get("review_assessment") in {"current", "emerging", "insufficient", "not_trend"}), {})
        review_assessment = assessment_row.get("review_assessment")
        metrics["evidence_qualifies"] = metrics["qualifies"]
        metrics["semantic_current_supported"] = review_assessment in {None, "current"}
        metrics["qualifies"] = metrics["qualifies"] and metrics["semantic_current_supported"]
        prior_metrics = base.get("metrics", {}) if isinstance(base.get("metrics"), dict) else {}
        prior_statuses = {item.get("status") for item in old}
        # A merge preserves the strongest previously established lifecycle.
        prior_status = next((status for status in ("trend", "weakening", "candidate", "archived")
                             if status in prior_statuses), "candidate")
        qualified_at = _date(prior_metrics.get("last_qualified_at"))
        prior_streak = prior_metrics.get("qualification_streak", 0)
        prior_streak = prior_streak if isinstance(prior_streak, int) and prior_streak >= 0 else 0
        if not collection_ok:
            streak = prior_streak
        elif not metrics["qualifies"]:
            streak = 0
        elif qualified_at == today:
            streak = max(prior_streak, 1)
        elif qualified_at == today - timedelta(days=1):
            streak = prior_streak + 1
        else:
            streak = 1
        merged_ids = set()
        for item in old:
            if item.get("id") and item["id"] != record_id:
                merged_ids.add(item["id"])
            item_metrics = item.get("metrics") if isinstance(item.get("metrics"), dict) else {}
            merged_ids.update(value for value in item_metrics.get("merged_record_ids", []) if isinstance(value, str))
        metrics.update({
            "qualification_streak": streak,
            "last_qualified_at": today.isoformat() if collection_ok and metrics["qualifies"] else prior_metrics.get("last_qualified_at"),
            "last_successful_evaluation_at": today.isoformat() if collection_ok else prior_metrics.get("last_successful_evaluation_at"),
            "collection_ok": bool(collection_ok),
            "targeted_review_completed": bool(collection_ok),
            "verification_pending": not collection_ok or not metrics["qualifies"],
            "merged_record_ids": sorted(merged_ids),
        })
        # An individual festival's closing date does not end a recurring format.
        topic_scope = "individual_event" if any(item.get("topic_scope") == "individual_event"
                                                for item in old + discovered) else "market"
        ends = [_date(item.get("ends_at")) for item in old + discovered
                if topic_scope == "individual_event" and item.get("ends_at_verified") is True
                and _date(item.get("ends_at"))]
        ends_at = max(ends) if ends else None
        latest_evidence = _date(metrics["latest_positive_evidence_at"]) or first_seen
        stale_days = max(0, (today - latest_evidence).days)
        established = prior_status in {"trend", "weakening"}
        archive_days = TREND_STALE_DAYS if established else CANDIDATE_STALE_DAYS
        status, stage = "candidate", "new" if first_seen == today else "watch"
        reason = "최신 독립 출처와 소비·도입 근거를 추가 확인하는 후보입니다."
        if not collection_ok:
            status = prior_status
            stage = "verification_pending" if status in {"trend", "weakening"} else ("archived" if status == "archived" else "watch")
            reason = "조사 범위가 부족하거나 수집에 실패해 이전 판정을 보존했습니다. 최신 근거 재검증이 필요합니다."
        elif (ends_at and ends_at < today) or (not retain_observations and stale_days >= archive_days and not metrics["recent_source_count"]):
            status, stage = "archived", "archived"
            reason = "확인된 개별 행사의 종료일이 지나 종료 처리했습니다." if ends_at and ends_at < today else f"해당 항목을 재조사했으나 {archive_days}일 이상 소비·도입의 최신 긍정 근거를 확인하지 못해 보관 처리했습니다. 시장 수요의 소멸을 뜻하지 않습니다."
        elif prior_status == "archived" and not discovered:
            status, stage = "archived", "archived"
            reason = "새로운 검증 근거가 없어 보관 상태를 유지합니다."
        elif established:
            if metrics["corroborated_negative"]:
                status, stage = "weakening", "weakening"
                reason = "최근 독립 출처 2곳 이상에서 기존 긍정 근거보다 최신인 감소·약화 신호를 확인했습니다."
            elif metrics["qualifies"]:
                status, stage = "trend", "maintained"
                reason = "최신 독립 출처와 소비·도입 근거가 유지되어 트렌드 판정을 유지합니다."
            else:
                status, stage = prior_status, "verification_pending"
                reason = "최신 검증 근거가 부족해 재검증이 필요합니다. 확인된 감소 근거가 없어 이전 판정을 보존합니다."
        elif metrics["corroborated_negative"]:
            stage = "watch"
            reason = "최신 독립 출처의 감소·약화 신호가 함께 확인되어 트렌드 승격을 보류합니다."
        elif review_assessment in {"emerging", "insufficient", "not_trend"}:
            stage = "evidence_updated" if first_seen < today and metrics["new_evidence_count"] else "watch"
            reason = ("실제 초기 소비 신호는 있으나 여러 사업자·소비자로의 확산이 확인되지 않아 후보로 유지합니다."
                      if review_assessment == "emerging" else "수집 문서의 의미 검토에서 현재 시장 확산이 확인되지 않아 승격을 보류합니다.")
        elif metrics["qualifies"] and (streak >= 2 or metrics["evidence_span_days"] >= 7):
            status, stage = "trend", "promoted"
            reason = "독립 출처 3곳 이상에서 소비·도입 신호와 지속성을 확인해 트렌드로 승격했습니다."
        elif metrics["qualifies"]:
            stage = ("evidence_updated" if metrics["new_evidence_count"] else "watch") if first_seen < today else "new"
            reason = "출처·신호 기준을 충족했으며 다음 날 재평가로 지속성을 확인합니다."
        elif first_seen < today and metrics["new_evidence_count"] and metrics["independent_publisher_count"] >= 2:
            stage = "evidence_updated"
            reason = "새로운 검증 근거가 추가되었습니다. 시장 성장률이 아닌 근거의 증가를 뜻합니다."
        # Keep a same-day promotion visible and stable on retries.
        if collection_ok and status == "trend" and base.get("last_evaluated") == today.isoformat() and base.get("stage") == "promoted":
            stage = "promoted"
            reason = base.get("reason") or reason
        record = {
            "id": record_id, "industry": industry, "name": name,
            "aliases": [alias for alias in names if alias != name],
            "summary": next((_text(item.get("summary"), 1200) for item in reversed(old + discovered)
                              if _text(item.get("summary"), 1200)), ""),
            "status": status, "stage": stage, "reason": reason,
            "topic_scope": topic_scope,
            "first_seen": first_seen.isoformat(),
            "last_seen": today.isoformat() if discovered else (base.get("last_seen") or first_seen.isoformat()),
            "last_evaluated": today.isoformat(), "evidence": evidence, "metrics": metrics,
        }
        if ends_at:
            record["ends_at"] = ends_at.isoformat()
            record["ends_at_verified"] = True
        if review_assessment:
            record["review_assessment"] = review_assessment
            assessed_at = _date(assessment_row.get("review_assessed_at"))
            if assessed_at and assessed_at <= today:
                record["review_assessed_at"] = assessed_at.isoformat()
        if any(item.get("aliases_reviewed") is True for item in discovered):
            record["aliases_reviewed"] = True
        record["history"] = _history(old, record, today)
        # Rolling count history belongs to this stable keyword. A semantic
        # re-evaluation must not erase its prior daily observations.
        if isinstance(base.get("signal_history"), list):
            record["signal_history"] = deepcopy(base["signal_history"])
        for field in ("topic_identity_names", "merged_topic_ids", "merged_topic_history"):
            if field in base:
                record[field] = deepcopy(base[field])
        results.append(record)
    return sorted(results, key=lambda item: (item["name"], item["id"]))
