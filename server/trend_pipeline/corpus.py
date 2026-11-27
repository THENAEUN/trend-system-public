"""Reusable search documents, with provenance and no inferred trend verdicts.

NAVER Search returns titles/descriptions, not article bodies. These documents are
discovery material; independent claims still require the evidence verifier.
API HUB endpoints and headers follow the official migration/search reference:
https://guide.ncloud-docs.com/docs/apihub-migration
https://api.ncloud-docs.com/docs/en/naver-api-hub-search-blog
https://api.ncloud-docs.com/docs/en/naver-api-hub-search-news
"""
from __future__ import annotations

import fcntl
import hashlib
import html
import json
import os
import re
from collections import Counter
from datetime import date, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen

from .provider import canonical_url
from .storage import INDUSTRIES, KST, SERVER_DIR, now_kst, write_json

MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_REQUESTS = 16
BACKGROUND_DAYS = 180
CURRENT_DAYS = 30
PROMOTIONAL_DISCLOSURE = re.compile(
    r"협찬|유료\s*광고|원고료|대가를\s*받|보도자료|"
    r"제휴\s*링크|쿠팡\s*파트너스|파트너스\s*활동|"
    r"(?:수수료|커미션)\s*(?:를|가|는)?\s*(?:지급|제공|받|발생)|"
    r"소정의\s*(?:수수료|대가)|제품\s*(?:을\s*)?제공|"
    r"서비스\s*(?:를\s*)?제공\s*받",
    re.I,
)
QUERIES = {
    "cafe-dessert": ["요즘 인기 디저트", "카페 음료 신메뉴 후기", "디저트 소비 트렌드", "베이커리 인기 메뉴"],
    "restaurant": ["요즘 인기 음식", "외식 메뉴 트렌드", "신상 음식 맛집 후기", "외식 소비 변화"],
    "accommodation": ["숙박 여행 트렌드", "호텔 체험 숙박 후기", "숙소 인기 서비스", "여행 숙박 소비 변화"],
    "experience": ["인기 여행 체험", "관광 체험 트렌드", "새로운 여행 프로그램 후기", "여행 참여 활동 인기"],
    "festival": ["축제 체험 프로그램 인기", "축제 방문 후기", "축제 콘텐츠 트렌드", "야간 축제 프로그램"],
}


def _clean(value):
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", value))).strip()


def _promotional_flag(value, text):
    # Visible affiliate/sponsorship disclosures override a self-paid hashtag or
    # an older false verdict. Absence of a disclosure is not proof of neutrality.
    if value is True or PROMOTIONAL_DISCLOSURE.search(text):
        return True
    if value is False or "내돈내산" in text:
        return False
    return None


def _day(value):
    if isinstance(value, datetime):
        return value.astimezone(KST).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    try:
        if re.fullmatch(r"\d{8}", value):
            return datetime.strptime(value, "%Y%m%d").date()
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(KST).date() if parsed.tzinfo else parsed.date()
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value)
            return parsed.astimezone(KST).date() if parsed.tzinfo else parsed.date()
        except (TypeError, ValueError, OverflowError):
            return None


def _validate(industry, analysis_date):
    if industry not in INDUSTRIES:
        raise ValueError("지원하지 않는 업종입니다.")
    result = _day(analysis_date)
    if result is None:
        raise ValueError("분석 기준일 형식이 올바르지 않습니다.")
    return result


def _url(value):
    url = canonical_url(value)
    if not url:
        return ""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if host in ("blog.naver.com", "m.blog.naver.com"):
        params = parse_qs(parts.query)
        account = params.get("blogId", [""])[0]
        post = params.get("logNo", [""])[0]
        if not account or not post:
            match = re.fullmatch(r"/([A-Za-z0-9_-]+)/(\d+)/?", parts.path)
            if match:
                account, post = match.groups()
        if re.fullmatch(r"[A-Za-z0-9_-]+", account or "") and re.fullmatch(r"\d+", post or ""):
            return "https://blog.naver.com/{}/{}".format(account.lower(), post)
    # Fragments are page positions and do not identify independent documents.
    return url.split("#", 1)[0]


def _publisher(row, url):
    host = urlsplit(url).hostname or ""
    if host.startswith("www."):
        host = host[4:]
    if host in ("blog.naver.com", "m.blog.naver.com"):
        for candidate in (url, _url(row.get("bloggerLink") or row.get("bloggerlink", ""))):
            parts = urlsplit(candidate)
            account = parse_qs(parts.query).get("blogId", [""])[0]
            if not account:
                account = parts.path.strip("/").split("/", 1)[0]
            if account and re.fullmatch(r"[A-Za-z0-9_-]+", account):
                return "naver-blog:" + account.lower()
        return "naver-blog:unresolved"
    if host.endswith(".tistory.com"):
        return "blog:" + host
    if host in ("n.news.naver.com", "news.naver.com"):
        oid = parse_qs(urlsplit(url).query).get("oid", [""])[0]
        match = re.search(r"/article/(\d+)/", urlsplit(url).path)
        if match:
            oid = match.group(1)
        return "naver-news:" + oid if oid else "naver-news:unresolved"
    return host


def _normalise(row, analysis_day, source_file, provenance, source="", collected=""):
    if not isinstance(row, dict):
        return None
    url = _url(row.get("originallink") or row.get("originalLink") or row.get("url") or row.get("link"))
    if not url:
        return None
    collected = row.get("collected_at") or row.get("collectedAt") or collected
    collected_day = _day(collected)
    if collected_day and collected_day > analysis_day:
        return None
    published, date_source = None, "unavailable"
    for key, label in (("postDate", "naver_postdate"), ("postdate", "naver_postdate"),
                       ("pubDate", "naver_pubdate"), ("published_at", "archived_published_at")):
        parsed = _day(row.get(key))
        if parsed:
            published, date_source = parsed, label
            break
    age = (analysis_day - published).days if published else None
    if age is not None and (age < 0 or age > BACKGROUND_DAYS):
        return None
    title = _clean(row.get("title") or row.get("cleanTitle"))
    snippet = _clean(row.get("description") or row.get("cleanDescription") or row.get("text") or row.get("analysisText"))
    if not title and not snippet:
        return None
    text = title + (". " + snippet if snippet and not snippet.startswith(title) else snippet[len(title):])
    publisher_id = _publisher(row, url)
    source = str(row.get("source") or source).lower()
    host = urlsplit(url).hostname or ""
    source_type = "unknown"
    if "news" in source or row.get("pubDate") or row.get("originallink"):
        source_type = "news"
    elif "blog" in source or publisher_id.startswith(("naver-blog:", "blog:")):
        source_type = "consumer"
    if host.endswith((".go.kr", ".gov", ".or.kr")):
        # An .or.kr organization is not necessarily an official public source.
        if not host.endswith(".or.kr"):
            source_type = "official"
    publisher = _clean(row.get("publisher") or row.get("bloggerName") or row.get("bloggername")) or publisher_id
    if source_type == "consumer" and re.search(r"공식\s*(?:블로그|채널)|official", publisher, re.I):
        source_type = "merchant"
    promotional = _promotional_flag(row.get("is_promotional"), text)
    queries = row.get("discoveryQueries", [])
    queries = list(queries) if isinstance(queries, list) else []
    if row.get("discoveryQuery"):
        queries.append(row["discoveryQuery"])
    return {
        "id": "doc_" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:20],
        "url": url, "title": title, "text": text[:12000],
        "published_at": published.isoformat() if published else "",
        "date_source": date_source, "source_type": source_type,
        "publisher_id": publisher_id, "publisher": publisher,
        "provenance": provenance, "collected_at": str(collected or ""),
        "collected_date": collected_day.isoformat() if collected_day else "",
        "is_promotional": promotional, "source_files": [str(source_file)],
        "freshness": "undated" if age is None else "current" if age <= CURRENT_DAYS else "background",
        "age_days": age, "is_current": age is not None and age <= CURRENT_DAYS,
        "discovery_queries": sorted(set(str(query) for query in queries)),
        "content_scope": "search_snippet", "verified": False,
    }


def _title_key(document):
    if document.get("source_type") != "news":
        return ""
    title = re.sub(r"[^\w가-힣]", "", str(document.get("title", ""))).lower()
    # Short generic headings are not reliable syndication identifiers.
    return title if len(title) >= 20 else ""


def merge_documents(docs):
    """Deduplicate URL/reprinted news; preserve distinct blog accounts.

    News with an identical substantial title are conservatively one story, with
    alternate URLs/publishers retained for audit rather than independent votes.
    """
    result, urls, titles = [], {}, {}
    for incoming in docs:
        if not isinstance(incoming, dict):
            continue
        url = _url(incoming.get("url"))
        if not url:
            continue
        document = dict(incoming, url=url)
        # Recheck stored normalized corpora too: they may contain false flags
        # produced before the disclosure recognizer was corrected.
        document["is_promotional"] = _promotional_flag(
            incoming.get("is_promotional"), str(incoming.get("title", "")) + " " + str(incoming.get("text", "")))
        title_key = _title_key(document)
        existing = urls.get(url)
        if existing is None and title_key:
            existing = titles.get(title_key)
        if existing is None:
            document["id"] = "doc_" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:20]
            document["source_files"] = sorted(set(document.get("source_files", [])))
            result.append(document)
            existing = document
        else:
            for key in ("source_files", "discovery_queries"):
                existing[key] = sorted(set(existing.get(key, []) + document.get(key, [])))
            if existing.get("url") != url:
                existing["syndicated_urls"] = sorted(set(existing.get("syndicated_urls", []) + [url]))
                existing["syndicated_publishers"] = sorted(set(existing.get("syndicated_publishers", []) + [document.get("publisher_id", "")]))
            # Raw input is passed first. Prepared data only fills missing fields.
            for key in ("title", "text", "published_at", "publisher", "publisher_id", "collected_at"):
                if not existing.get(key) and document.get(key):
                    existing[key] = document[key]
            if not existing.get("published_at") or existing.get("date_source") == "unavailable":
                if document.get("published_at"):
                    for key in ("published_at", "date_source", "age_days", "freshness", "is_current"):
                        existing[key] = document.get(key)
            if document.get("is_promotional") is True:
                existing["is_promotional"] = True
        urls[url] = existing
        if title_key:
            titles[title_key] = existing
    return sorted(result, key=lambda doc: (doc.get("published_at", ""), doc["id"]), reverse=True)


def select_discovery_sample(documents, analysis_date, limit=80):
    """Stratify the actual discovery input within the provider's 80-doc cap.

    Current dated material comes first. Within it, rotate source channels,
    publication weeks/days, archive/live provenance and discovery queries.
    Known advertising and policy-only announcements have lower priority; these
    preferences do not assign a trend verdict or manufacture missing coverage.
    """
    analysis_day = _day(analysis_date)
    if analysis_day is None:
        raise ValueError("분석 기준일 형식이 올바르지 않습니다.")
    limit = _bounded_int(limit, 80, 0, 80)
    if not limit:
        return []
    pool, urls = [], set()
    signals = re.compile(r"후기|직접|다녀|먹었|마셨|투숙|구매|판매량|예약률|만족|불만|매출|재방문|이용객|참여자|방문객")
    policy = re.compile(r"정책|지원\s*사업|업무\s*협약|공모\s*사업|예산|지자체|정부|국회|선거|의원|청사진|대전환")
    for document in documents:
        if not isinstance(document, dict) or not document.get("id") or not isinstance(document.get("text"), str):
            continue
        url = _url(document.get("url"))
        if not url or url in urls or not document["text"].strip():
            continue
        published, collected = _day(document.get("published_at")), _day(document.get("collected_at"))
        age = (analysis_day - published).days if published else None
        if (age is not None and (age < 0 or age > BACKGROUND_DAYS)) or (collected and collected > analysis_day):
            continue
        urls.add(url)
        text = str(document.get("title", "")) + " " + document["text"]
        signal_count = len(signals.findall(text))
        promotional = _promotional_flag(document.get("is_promotional"), text) is True
        policy_only = bool(policy.search(text)) and signal_count == 0
        kind = document.get("source_type", "unknown")
        source = "consumer" if kind == "consumer" else "news" if kind == "news" else "merchant" if kind == "merchant" else "other"
        queries = document.get("discovery_queries", [])
        queries = sorted(set(q for q in queries if isinstance(q, str) and q)) if isinstance(queries, list) else []
        pool.append({
            "document": document, "published": published,
            "freshness": 2 if age is not None and age <= CURRENT_DAYS else 1 if age is not None else 0,
            "week": min(age // 7, 3) if age is not None and age <= CURRENT_DAYS else "background" if age is not None else "undated",
            "source": source, "origin": "archive" if "archive" in str(document.get("provenance", "")) else "live_or_page",
            "queries": queries or ["unrecorded"],
            "author": document.get("publisher_id") or document.get("publisher") or _publisher(document, url),
            "quality": 2 - int(promotional) - int(policy_only), "signals": min(signal_count, 4),
        })
    counts = {name: Counter() for name in ("source", "week", "origin", "query", "date", "author")}
    selected, identities = [], set()
    while len(selected) < limit:
        eligible = [row for row in pool if row["document"]["id"] not in identities and counts["author"][row["author"]] < 2]
        if not eligible:
            break

        def rank(row):
            diversity = (3.0 / (1 + counts["source"][row["source"]])
                         + 3.0 / (1 + counts["week"][row["week"]])
                         + 2.0 / (1 + counts["origin"][row["origin"]])
                         + 1.0 / (1 + min(counts["query"][query] for query in row["queries"]))
                         + 1.0 / (1 + counts["date"][row["published"]]))
            return (row["freshness"], row["quality"], diversity, row["signals"],
                    row["published"] or date.min, str(row["document"]["id"]))

        chosen = max(eligible, key=rank)
        selected.append(chosen["document"])
        identities.add(chosen["document"]["id"])
        for dimension in ("source", "week", "origin", "author"):
            counts[dimension][chosen[dimension]] += 1
        counts["date"][chosen["published"]] += 1
        for query in chosen["queries"]:
            counts["query"][query] += 1
    return selected


def _read(path):
    try:
        with Path(path).open(encoding="utf-8") as stream:
            value = json.load(stream)
        return value if isinstance(value, dict) else {}
    except (OSError, UnicodeError, ValueError):
        return {}


def load_corpus(industry, analysis_date, server_dir=SERVER_DIR):
    """Read all eligible raw archives and use prepared documents as fallback."""
    analysis_day = _validate(industry, analysis_date)
    server_dir = Path(server_dir)
    raw_files = sorted((server_dir / "data" / "raw" / industry).glob("*/*.json"), reverse=True)
    prepared_files = sorted((server_dir / "data" / "prepared").glob(industry + "_*.json"), reverse=True)
    documents = []
    for path in raw_files + prepared_files:
        prepared = path.parent.name == "prepared"
        artifact_day = _day(path.stem[len(industry) + 1:]) if prepared else _day(path.parent.name)
        if artifact_day and artifact_day > analysis_day:
            continue
        payload = _read(path)
        artifact_collected = payload.get("preparedAt") if prepared else payload.get("collectedAt")
        if _day(artifact_collected) and _day(artifact_collected) > analysis_day:
            continue
        rows = payload.get("documents" if prepared else "items", [])
        if not isinstance(rows, list):
            continue
        provenance = "naver_prepared_archive" if prepared else "naver_search_archive"
        source_file = str(path.relative_to(server_dir))
        for row in rows:
            doc = _normalise(row, analysis_day, source_file, provenance,
                             payload.get("source", ""), payload.get("collectedAt") or (artifact_day.isoformat() if artifact_day else ""))
            if doc:
                documents.append(doc)
    return merge_documents(documents)


def _bounded_int(value, default, low, high):
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError, OverflowError):
        return default


def _http_error_details(error):
    """Classify documented errors without persisting remote text or secrets.

    A bare 401 does not prove expiry or an invalid key: API HUB also uses it
    for missing headers and application permissions. Preserve that uncertainty.
    """
    status = error.code if isinstance(error.code, int) else 0
    kind = {400: "invalid_request", 401: "authentication_rejected",
            403: "permission_denied", 404: "endpoint_not_found",
            429: "rate_limited"}.get(status, "upstream_error")
    try:
        raw = error.read(16384) or b""
        payload = json.loads(raw.decode("utf-8"))
        body = payload.get("error", payload) if isinstance(payload, dict) else {}
        message = " ".join(str(body.get(field, "")) for field in (
            "message", "details", "errorMessage")) if isinstance(body, dict) else ""
        message = message.lower()
        if status in (401, 403):
            if "authentication information are missing" in message or "missing client" in message:
                kind = "authentication_headers_missing"
            elif "not existed client id" in message or "invalid client id" in message:
                kind = "client_id_rejected"
            elif "invalid client secret" in message or "incorrect client secret" in message:
                kind = "client_secret_rejected"
            elif "api key is invalid" in message or "invalid api key" in message:
                kind = "api_key_rejected"
            elif "permission" in message or "not subscribed" in message or "not registered api" in message:
                kind = "api_permission_missing"
    except (OSError, UnicodeError, ValueError, TypeError, AttributeError, KeyError):
        pass
    reasons = {
        "authentication_rejected": "NAVER 인증이 거부되었습니다. 현재 응답만으로 인증정보 오류와 검색 API 권한 문제를 구분할 수 없습니다.",
        "authentication_headers_missing": "NAVER에서 인증 헤더가 누락되었다고 응답했습니다.",
        "client_id_rejected": "NAVER에서 Client ID를 유효하지 않은 값으로 판정했습니다.",
        "client_secret_rejected": "NAVER에서 Client Secret을 유효하지 않은 값으로 판정했습니다.",
        "api_key_rejected": "NAVER에서 API 인증정보를 유효하지 않은 값으로 판정했습니다.",
        "api_permission_missing": "NAVER 검색 API의 애플리케이션 이용 권한을 확인해야 합니다.",
        "rate_limited": "NAVER 검색 호출 한도를 초과했습니다.",
    }
    return {"http_status": status, "error_kind": kind,
            "reason": reasons.get(kind, "NAVER 검색 HTTP 오류 ({})".format(status))}


def _daily_result(directory, reused=False):
    """Read the immutable daily batch, including an interrupted reservation."""
    manifest = _read(directory / "manifest.json")
    batch = _read(directory / "daily_batch.json")
    reports = [dict(row) for row in batch.get("queries", []) if isinstance(row, dict)]
    errors = [dict(row) for row in batch.get("errors", []) if isinstance(row, dict)]
    if not batch or manifest.get("status") == "collecting":
        completed = {(row.get("query"), row.get("source")) for row in reports}
        for row in manifest.get("plan", []):
            if (row.get("query"), row.get("source")) not in completed:
                failure = dict(row, status="failed", returned=0, accepted=0,
                               error_kind="interrupted_daily_batch",
                               reason="오늘 수집이 중단되어 추가 요청 없이 저장 자료를 사용합니다.")
                reports.append(failure)
                errors.append(dict(failure))
        if not batch and not errors:
            errors.append({"status": "failed", "error_kind": "daily_batch_unavailable",
                           "reason": "오늘 수집 기록을 읽을 수 없어 자동 재수집하지 않았습니다."})
    if reused:
        for report in reports:
            if report.get("status") in ("ok", "cached"):
                report["status"] = "cached"
    return {"documents": batch.get("documents", []), "queries": reports, "errors": errors,
            "collection_date": manifest.get("collection_date", directory.parent.name),
            "batch_reused": reused, "batch_status": "partial" if errors else "complete",
            "manifest_path": str(directory / "manifest.json")}


def _save_daily(directory, industry, analysis_day, plan, documents, reports, errors,
                status, imported=False):
    batch = {"schema_version": "daily-search-batch-v1", "industry": industry,
             "collection_date": analysis_day.isoformat(),
             "documents": merge_documents(documents), "queries": reports, "errors": errors}
    write_json(directory / "daily_batch.json", batch)
    write_json(directory / "manifest.json", {
        "schema_version": "daily-search-manifest-v1", "industry": industry,
        "collection_date": analysis_day.isoformat(), "status": status,
        "imported_legacy_cache": imported, "plan": plan,
        "batch_file": "daily_batch.json", "document_count": len(batch["documents"]),
        "completed_requests": len(reports), "error_count": len(errors),
        "request_files": sorted(path.name for path in directory.glob("*.json")
                                if path.name.startswith(("blog_", "news_"))),
    })


def _accept_search(payload, collected, cache_path, analysis_day, query, source, display):
    items = payload.get("items", [])[:display]
    accepted = []
    for item in items:
        if not isinstance(item, dict):
            continue
        # Acquisition time is ours; publication time is always the source date.
        row = dict(item, discoveryQuery=query, collected_at=collected)
        doc = _normalise(row, analysis_day, str(cache_path), "naver_search_live", "naver-" + source, collected)
        if doc:
            accepted.append(doc)
    return accepted, len(items)


def _import_legacy_daily(directory, industry, analysis_day):
    """Promote any pre-manifest batch without issuing extra searches that day.

    All existing raw query responses are retained, regardless of today's query
    settings. A successful old response wins over that query's earlier failure;
    the failure file itself stays on disk for audit.
    """
    paths = sorted(path for path in directory.glob("*.json")
                   if path.name.startswith(("blog_", "news_")))
    if not paths:
        return False
    documents, reports, errors = [], [], []
    for path in paths:
        if path.name.endswith(".failure.json") and path.with_name(
                path.name.replace(".failure.json", ".json")).exists():
            continue
        cached = _read(path)
        source = cached.get("source") or path.name.split("_", 1)[0]
        query = _clean(cached.get("query"))
        report = {"query": query, "source": source, "api": cached.get("api", "unknown"),
                  "status": "cached", "total": 0, "returned": 0, "cache_file": path.name}
        payload = cached.get("response")
        if cached.get("status") == "ok" and isinstance(payload, dict) and isinstance(payload.get("items"), list):
            accepted, returned = _accept_search(payload, cached.get("collected_at", ""), path,
                                                analysis_day, query, source, 100)
            report.update(total=_bounded_int(payload.get("total"), 0, 0, 10 ** 12),
                          returned=returned, accepted=len(accepted))
            documents.extend(accepted)
        else:
            report.update(status="failed", accepted=0,
                          reason=cached.get("reason", "기존 검색 응답을 읽을 수 없습니다."),
                          error_kind=cached.get("error_kind", "legacy_collection_failed"))
            if isinstance(cached.get("http_status"), int):
                report["http_status"] = cached["http_status"]
            errors.append(dict(report))
        reports.append(report)
    plan = [{key: row[key] for key in ("query", "source", "api")} for row in reports]
    _save_daily(directory, industry, analysis_day, plan, documents, reports, errors, "complete", imported=True)
    return True


def collect_fresh(industry, analysis_date, config, cache_dir):
    """One bounded search batch per industry/day; same-day runs never retry.

    Persist raw responses and normalized daily documents separately. The NAVER
    endpoint sorts recent results but cannot request only today's publications:
    publication dates remain distinct from collection dates and callers select
    their rolling window from the accumulated documents. A new day's batch is
    appended in a new directory; older batches are never overwritten.

    config: max_queries (0..16; default 8 bootstrap/4 daily), per_query_limit
    (1..100), mode, queries, naver_api (ncp/default or legacy), client_id,
    client_secret, timeout_seconds and injectable urlopen. Credentials are never
    saved. max_queries=0 skips without reserving the day. A per-day file lock and
    durable reservation prevent duplicate requests, including after a crash.
    """
    analysis_day = _validate(industry, analysis_date)
    config = config or {}
    directory = Path(cache_dir) / analysis_day.isoformat() / industry
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".collection.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if (directory / "manifest.json").exists():
            return _daily_result(directory, reused=True)
        if _import_legacy_daily(directory, industry, analysis_day):
            return _daily_result(directory, reused=True)
        return _collect_daily(industry, analysis_day, config, directory)


def _collect_daily(industry, analysis_day, config, directory):
    max_queries = _bounded_int(config.get("max_queries"), 4 if config.get("mode") == "daily" else 8, 0, MAX_REQUESTS)
    display = _bounded_int(config.get("per_query_limit"), 100, 1, 100)
    timeout = _bounded_int(config.get("timeout_seconds"), 20, 1, 60)
    query_values = config.get("queries")
    query_values = query_values if isinstance(query_values, list) else QUERIES[industry]
    queries = list(dict.fromkeys(_clean(query)[:200] for query in query_values if _clean(query)))
    if config.get("mode") == "daily" and queries:
        offset = analysis_day.toordinal() % len(queries)
        queries = queries[offset:] + queries[:offset]
    api = config.get("naver_api") or os.getenv("NAVER_SEARCH_API", "ncp")
    if api not in ("ncp", "legacy"):
        raise ValueError("NAVER 검색 API 설정이 올바르지 않습니다.")
    plan = [{"query": query, "source": source, "api": api}
            for query in queries for source in ("blog", "news")][:max_queries]
    if not plan:
        return {"documents": [], "queries": [], "errors": [],
                "collection_date": analysis_day.isoformat(), "batch_reused": False,
                "batch_status": "skipped", "manifest_path": ""}
    client_id = config.get("client_id") or os.getenv("NAVER_CLIENT_ID", "")
    secret = config.get("client_secret") or os.getenv("NAVER_CLIENT_SECRET", "")
    opener = config.get("urlopen") or urlopen
    documents, reports, errors = [], [], []
    # Reserve the entire day's batch before the first network request. If a
    # process dies, a rerun reuses saved partial data instead of retrying it.
    _save_daily(directory, industry, analysis_day, plan, documents, reports, errors, "collecting")
    for planned in plan:
        query, source = planned["query"], planned["source"]
        report = dict(planned, status="pending", total=0, returned=0, accepted=0)
        fingerprint = json.dumps([api, source, query, display, "date"], ensure_ascii=False)
        digest = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:24]
        cache_path = directory / (source + "_" + digest + ".json")
        report["cache_file"] = cache_path.name
        if not client_id or not secret:
            report["status"] = "unavailable"
            report["reason"] = "NAVER 검색 인증정보가 없어 새 자료를 수집하지 못했습니다."
        else:
            if api == "ncp":
                endpoint = "https://naverapihub.apigw.ntruss.com/search/v1/" + source
                headers = {"X-NCP-APIGW-API-KEY-ID": client_id, "X-NCP-APIGW-API-KEY": secret}
            else:
                endpoint = "https://openapi.naver.com/v1/search/" + source + ".json"
                headers = {"X-Naver-Client-Id": client_id, "X-Naver-Client-Secret": secret}
            parameters = {"query": query, "display": display, "start": 1, "sort": "date", "format": "json"}
            request = Request(endpoint + "?" + urlencode(parameters), headers=headers)
            try:
                with opener(request, timeout=timeout) as response:
                    raw = response.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise ValueError("response-too-large")
                payload = json.loads(raw.decode("utf-8"))
                if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
                    raise ValueError("invalid-response")
            except HTTPError as exc:
                report["status"] = "failed"
                report.update(_http_error_details(exc))
            except (URLError, OSError, TimeoutError):
                report["status"], report["reason"] = "failed", "NAVER 검색 네트워크 연결 실패"
            except (UnicodeError, ValueError, TypeError):
                report["status"], report["reason"] = "failed", "NAVER 검색 응답 형식 오류"
            if report["status"] != "failed":
                collected = now_kst().isoformat()
                report["status"] = "ok"
                write_json(cache_path, {"status": "ok", "query": query, "source": source, "api": api,
                                        "collected_at": collected, "collection_date": analysis_day.isoformat(),
                                        "response": payload})
                accepted, returned = _accept_search(payload, collected, cache_path, analysis_day, query, source, display)
                report.update(total=_bounded_int(payload.get("total"), 0, 0, 10 ** 12),
                              returned=returned, accepted=len(accepted))
                documents.extend(accepted)
        if report["status"] in ("failed", "unavailable"):
            errors.append(dict(report))
            write_json(cache_path.with_suffix(".failure.json"), dict(report, collected_at=now_kst().isoformat()))
        reports.append(report)
        _save_daily(directory, industry, analysis_day, plan, documents, reports, errors, "collecting")
    _save_daily(directory, industry, analysis_day, plan, documents, reports, errors, "complete")
    return _daily_result(directory)
