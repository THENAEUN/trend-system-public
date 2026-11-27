"""Stored 30-day evidence and seven-day signals, without paid requests.

A counted item is a related, dated stored document after URL/origin, copied-news
and independent-story grouping. News similarity is a conservative text heuristic,
not proof that every syndicated press release has been identified. Counts are
information activity, not measured search volume, sales or market growth.
"""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from functools import lru_cache
import json
from pathlib import Path
import re
import unicodedata
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

INDUSTRIES = {"cafe-dessert", "restaurant", "accommodation", "experience", "festival"}
SCHEMA = "rolling-information-v1"
KST = timezone(timedelta(hours=9))
RISING_COUNT = 7
STEADY_COUNT = 3
SIGNAL_WINDOW_DAYS = 7
INFORMATION_WINDOW_DAYS = 30

# These are explicit names in the document, never inferred from a news publisher.
# Structured business fields and quoted cafe/hotel names work without this list.
KNOWN_BUSINESSES = (
    "스타벅스", "투썸플레이스", "투썸", "이디야커피", "이디야", "메가MGC커피", "메가커피",
    "컴포즈커피", "빽다방", "텐퍼센트", "더벤티", "커피빈", "공차", "폴바셋", "할리스",
    "파리바게뜨", "파리바게트", "뚜레쥬르", "설빙", "배스킨라빈스", "던킨", "팀홀튼",
    "백억커피", "매머드커피", "GS25", "CU", "세븐일레븐", "이마트24", "요거트월드", "요아정",
    "롯데리아", "맥도날드", "버거킹", "맘스터치", "교촌치킨", "굽네치킨", "BBQ", "BHC",
    "신라호텔", "롯데호텔", "조선호텔", "그랜드하얏트", "파라다이스시티", "소노캄", "소노벨",
    "에버랜드", "롯데월드", "서울랜드", "레고랜드",
)
BUSINESS_ALIASES = {"투썸": "투썸플레이스", "이디야": "이디야커피", "메가MGC커피": "메가커피",
                    "파리바게트": "파리바게뜨"}
GENERIC_BUSINESSES = {"브랜드", "카페", "호텔", "매장", "업체", "기업", "소비자", "고객", "메뉴", "음료",
                      "디저트", "신제품", "신메뉴", "제품", "국내", "전국", "여러", "인기", "신상", "맛집",
                      "이곳", "저희", "우리", "요즘", "음식", "관광", "체험", "여행", "축제", "베이커리"}
DISCLOSURE = re.compile(r"협찬|유료\s*광고|원고료|제휴\s*링크|쿠팡\s*파트너스|소정의\s*(?:수수료|대가)|제공\s*받")
FIRSTHAND = re.compile(
    r"먹어\s*봤|먹어\s*본|먹었|맛봤|마셔\s*봤|마셨|주문했|주문해\s*봤|구매했|구입했|"
    r"다녀왔|다녀온|방문했|방문해\s*봤|묵었|숙박했|투숙했|참여했|체험했|즐겼|"
    r"내돈내산|직접\s*(?:먹|마시|방문|구매|체험|이용)|"
    r"(?:먹고|마시고|묵고)\s*(?:왔|나니)|(?:먹어보니|마셔보니|가보니)"
)
ANNOUNCEMENT = re.compile(r"출시|신제품|신메뉴|신상품|론칭|런칭|선보|공개했|개최한다고|모집한다고|보도자료")


def _day(value):
    if isinstance(value, datetime):
        return value.astimezone(KST).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return parsed.astimezone(KST).date() if parsed.tzinfo else parsed.date()
    except ValueError:
        return None


def _name(value):
    return _normalized_name(str(value or ""))


@lru_cache(maxsize=8192)
def _normalized_name(value):
    # Many topics examine the same stored text in both windows. Cache only this
    # pure string conversion, never counts or decisions that can become stale.
    return "".join(c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum())


def _url(value):
    if not isinstance(value, str):
        return ""
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    host = parsed.hostname.lower()
    if host.startswith("www."):
        host = host[4:]
    query = parse_qs(parsed.query)
    if host in ("blog.naver.com", "m.blog.naver.com"):
        account = query.get("blogId", [""])[0]
        post = query.get("logNo", [""])[0]
        match = re.fullmatch(r"/([A-Za-z0-9_-]+)/(\d+)/?", parsed.path)
        if match:
            account, post = match.groups()
        if account and post:
            return "https://blog.naver.com/{}/{}".format(account.lower(), post)
    query = {key: values for key, values in query.items()
             if not key.lower().startswith("utm_") and key.lower() not in ("fbclid", "gclid", "nclick", "ref")}
    return urlunsplit(("https", host, parsed.path.rstrip("/") or "/", urlencode(sorted(query.items()), doseq=True), ""))


def _publisher(document):
    url = _url(document.get("url"))
    parts = urlsplit(url)
    if parts.hostname == "blog.naver.com":
        account = parts.path.strip("/").split("/", 1)[0]
        return "naver-blog:" + account if account else "naver-blog:unresolved"
    if parts.hostname in ("news.naver.com", "n.news.naver.com"):
        match = re.search(r"/article/(\d+)/", parts.path)
        oid = parse_qs(parts.query).get("oid", [""])[0]
        if match or oid:
            return "naver-news:" + (match.group(1) if match else oid)
    value = str(document.get("publisher_id") or "").strip().casefold()
    return value or parts.hostname or "unresolved"


def load_information_documents(industry, data_dir, today):
    """Read this industry's latest cumulative corpus and 30 daily journals.

    The helper is intended to run once per industry/API response. The classifier
    accepts its result through ``documents`` and performs no further file reads.
    Original publication dates are preserved; collection dates are never dates
    of publication. A journal uses information/YYYY-MM-DD/industry.json.
    """
    today = _day(today)
    if industry not in INDUSTRIES or today is None:
        return []
    root = Path(data_dir)
    paths = []
    for path in (root / "corpus").glob("*/" + industry + ".json"):
        snapshot_day = _day(path.parent.name)
        if snapshot_day and snapshot_day <= today:
            paths.append((snapshot_day, path))
    selected = [max(paths, key=lambda item: item[0])[1]] if paths else []
    selected.extend(root / "information" / (today - timedelta(days=i)).isoformat() / (industry + ".json")
                    for i in range(INFORMATION_WINDOW_DAYS - 1, -1, -1))
    documents = []
    for path in selected:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(payload, dict):
            if payload.get("industry", industry) != industry:
                continue
            payload = payload.get("documents", [])
        if isinstance(payload, list):
            documents.extend(item for item in payload if isinstance(item, dict))
    # Remove repeated cumulative/journal copies here, without collapsing authors.
    # Prefer the earliest known publication, so recollection cannot refresh age.
    result = {}
    for doc in documents:
        identity = _url(doc.get("originallink") or doc.get("original_url") or doc.get("url"))
        if not identity:
            continue
        old = result.get(identity)
        if old is None:
            result[identity] = dict(doc)
        else:
            incoming_day, old_day = _day(doc.get("published_at")), _day(old.get("published_at"))
            if incoming_day and (not old_day or incoming_day < old_day):
                old["published_at"] = incoming_day.isoformat()
            for field in ("title", "text", "publisher", "publisher_id"):
                if not old.get(field) and doc.get(field):
                    old[field] = doc[field]
            if doc.get("is_promotional") is True:
                old["is_promotional"] = True
    return list(result.values())


def _term_matches(term, text):
    name = _name(term)
    if len(name) < 2:
        return False
    # A topic used only as a company's category descriptor is not information
    # about that product: "과일 찹쌀떡 브랜드" in a yogurt product launch.
    text = re.sub(r"\s*".join(re.escape(c) for c in name)
                  + r"\s*(?:전문\s*)?(?:브랜드|제조업체)", "", text, flags=re.I)
    if re.fullmatch(r"[a-z0-9]+", name):
        return bool(re.search(r"(?<![a-z0-9])" + re.escape(str(term).casefold())
                              + r"(?![a-z0-9])", text.casefold()))
    if len(name) >= 3:
        return name in _name(text)
    return bool(re.search(r"(?<![가-힣A-Za-z0-9])" + r"\s*".join(re.escape(c) for c in name)
                          + r"(?=$|[^가-힣A-Za-z0-9]|[을를은는이가와과의에])", text))


def _terms(record):
    aliases = record.get("aliases", [])
    identities = record.get("topic_identity_names", [])
    values = [record.get("name")] + (aliases if isinstance(aliases, list) else [])
    values += identities if isinstance(identities, list) else []
    return list(dict.fromkeys(value for value in values
                             if isinstance(value, str) and len(_name(value)) >= 2))


def _related(document, record):
    # Stored evidence IDs are linkage, not proof of relevance. Old semantic
    # verdicts may be wrong, so every counted document must contain this topic.
    text = _text(document)
    if record.get("industry") == "festival" and not re.search(r"축제|페스티벌|박람회|엑스포|드론쇼|불꽃놀이", text):
        return False
    return any(_term_matches(term, text) for term in _terms(record))


def _text(document):
    return str(document.get("title") or "") + " " + str(document.get("text") or document.get("description") or "")


def _topic_text(document, record):
    """Use the body clauses around the topic, not unrelated roundup headlines."""
    title = str(document.get("title") or "")
    body = str(document.get("text") or document.get("description") or "")
    if body.startswith(title):
        body = body[len(title):]
    fragments = re.split(r"[.!?。…]+|[\n;]", body)
    related = [fragment for fragment in fragments if any(_term_matches(term, fragment) for term in _terms(record))]
    return " ".join(related) if related else title


def _event_names(text):
    names = set()
    # Named festivals and venues can demonstrate deployment in these industries.
    # Generic event categories are excluded; extracted names remain auditable.
    generic = {"야간축제", "가을축제", "여름축제", "겨울축제", "봄축제", "체험형축제", "지역축제",
               "문화축제", "전통축제", "관광축제", "음악축제", "대표축제", "상설드론쇼", "야간드론쇼"}
    quoted = re.findall(r"['‘\"“]([^'’\"”]{3,50})['’\"”]", text)
    tokens = re.findall(r"[가-힣A-Za-z0-9·]{2,35}(?:축제|엑스포|박람회|페스티벌|해수욕장|관광지|기념관|정원)", text)
    for value in quoted + tokens:
        if not re.search(r"축제|엑스포|박람회|페스티벌|해수욕장|관광지|기념관|정원", value):
            continue
        name = re.sub(r"^(?:20\d{2}\s*|제\d+회\s*)+", "", value).strip()
        name = re.sub(r"^(?:경남|경북|충남|충북|전남|전북|경기도)\s*", "", name)
        name = _name(name).replace("세계엑스포", "엑스포")
        if len(name) >= 5 and name not in generic and not name.startswith(("체험형", "교육", "영상문화", "대표", "다양한")):
            names.add(name)
    # A full event name and its suffix in the same document are one entity.
    names = {name for name in names if not any(name != other and name in other for other in names)}
    events = {name for name in names if re.search(r"축제|엑스포|박람회|페스티벌", name)}
    return events or names


def _businesses(document, record=None):
    result = set()
    for key in ("business_names", "businesses", "brand_names", "brands", "store_names", "venue_names",
                "business_name", "brand_name", "store_name", "venue_name"):
        values = document.get(key, [])
        values = values if isinstance(values, list) else [values]
        for value in values:
            if isinstance(value, str) and _name(value) and value not in GENERIC_BUSINESSES:
                result.add(_name(BUSINESS_ALIASES.get(value, value)))
    body = _topic_text(document, record) if record else _text(document)
    for name in KNOWN_BUSINESSES:
        pattern = re.escape(name)
        if re.fullmatch(r"[A-Za-z0-9]+", name):
            pattern = r"(?<![A-Za-z0-9])" + pattern + r"(?![A-Za-z0-9])"
        if re.search(pattern, body, re.I):
            result.add(_name(BUSINESS_ALIASES.get(name, name)))
    for match in re.finditer(r"(?:카페|호텔|숙소|음식점|식당|매장)\s*['‘\"“]([^'’\"”]{2,24})['’\"”]", body):
        name = match.group(1).strip()
        if name not in GENERIC_BUSINESSES:
            result.add(_name(name))
    if record and record.get("industry") in ("festival", "experience", "accommodation"):
        result.update(_event_names(body))
        # Topic-containing titles can explicitly identify the event adopting it.
        if any(_term_matches(term, str(document.get("title", ""))) for term in _terms(record)):
            result.update(_event_names(str(document.get("title", ""))))
    return result


def _consumer_review(document):
    if document.get("source_type") not in ("consumer", "review", "blog"):
        return False
    body = _text(document)
    if document.get("is_promotional") is True or DISCLOSURE.search(body):
        return False
    return bool(FIRSTHAND.search(body))


def _news(document):
    return document.get("source_type") in ("news", "merchant", "official") or bool(re.search(r"보도자료", _text(document)))


def _shingles(value):
    return {value[i:i + 4] for i in range(max(0, len(value) - 3))}


def _product_owners(document, record):
    body = _topic_text(document, record)
    owners = set(re.findall(r"([가-힣A-Za-z0-9]{2,15}?)(?:의\s*대표\s*메뉴|\s+대표\s*메뉴)", body))
    for term in _terms(record):
        pattern = r"['‘\"]([가-힣A-Za-z0-9]{2,15})\s+" + r"\s*".join(re.escape(c) for c in _name(term))
        owners.update(re.findall(pattern, body, re.I))
    return {_name(value) for value in owners if value not in GENERIC_BUSINESSES}


def _same_copy(left, right, record=None):
    """Conservative copied-news detection; common review headings are not copies."""
    left_body, right_body = _name(_text(left)), _name(_text(right))
    if len(left_body) >= 45 and left_body == right_body:
        return True
    if not (_news(left) and _news(right)):
        return False
    # Same named event announcement or named speaker's same-day statement is
    # one origin even when search snippets quote different parts of its release.
    left_day, right_day = _day(left.get("published_at")), _day(right.get("published_at"))
    if left_day and right_day and abs((left_day - right_day).days) <= 1:
        left_events, right_events = _event_names(_text(left)), _event_names(_text(right))
        common_event = any(a == b or (min(len(a), len(b)) >= 6 and (a in b or b in a))
                           for a in left_events for b in right_events)
        event_announcement = r"개최|개막|열리|연다|브리핑|프로그램|운영\s*방향|퍼레이드"
        if common_event and re.search(event_announcement, _text(left)) and re.search(event_announcement, _text(right)):
            return True
        def speakers(value):
            return set(re.findall(r"(?<![가-힣])([가-힣]{2,4})\s+(?:[가-힣]{0,4}(?:시|군|구))?의원", value))
        shared_speakers = speakers(_text(left)) & speakers(_text(right))
        statements = r"강조|촉구|발언|축소|방침|제안|키워야|육성해야"
        if left_day == right_day and shared_speakers and re.search(statements, _text(left)) and re.search(statements, _text(right)):
            return True
        if record:
            left_topic, right_topic = _topic_text(left, record), _topic_text(right, record)
            if (_product_owners(left, record) & _product_owners(right, record)
                    and ANNOUNCEMENT.search(_text(left)) and ANNOUNCEMENT.search(_text(right))):
                return True
            if (_businesses(left, record) & _businesses(right, record)
                    and ANNOUNCEMENT.search(left_topic) and ANNOUNCEMENT.search(right_topic)):
                return True
    left_title, right_title = _name(left.get("title")), _name(right.get("title"))
    if len(left_title) >= 20 and left_title == right_title:
        return True
    a, b = _shingles(left_body), _shingles(right_body)
    shared = len(a & b)
    # Copies with a changed publisher/brand attribution still share most body
    # shingles. Requiring substantial overlap avoids merging a generic headline.
    overlap = shared / max(1, min(len(a), len(b)))
    if shared >= 35 and overlap >= .78:
        return True
    if shared >= 25 and overlap >= .58:
        return SequenceMatcher(None, left_body, right_body, autojunk=False).ratio() >= .78
    return False


def _result(status, reason, basis, information_basis):
    return {"signal_status": status, "signal_label": {"rising": "상승", "steady": "유지", "watch": "관찰"}[status],
            "signal_reason": reason, "signal_basis": basis, "information_basis": information_basis}


def _information_basis(record, industry, today, documents, window_days):
    """Apply the same relevance and copy rules within a publication-date window.

    Windows are grouped independently: older 30-day context must not change
    which items or dates qualify for the existing seven-day classification.
    """
    start = today - timedelta(days=window_days - 1) if today else None
    basis = {"kind": "rolling_information", "schema_version": SCHEMA,
             "label": "최근 {}일 독립 정보 기준".format(window_days),
             "window_start": start.isoformat() if start else "", "window_end": today.isoformat() if today else "",
             "information_count": 0, "appearance_days": 0, "source_count": 0, "consumer_review_count": 0,
             "business_count": 0, "business_names": [], "duplicate_count": 0, "matched_document_count": 0,
             "daily_counts": [{"date": (start + timedelta(days=i)).isoformat(), "count": 0} for i in range(window_days)] if start else [],
             "sources": [], "distribution_reason": "최근 {}일의 독립 정보가 없습니다.".format(window_days),
             "counting_note": "같은 URL·원문과 복제 기사는 묶고, 같은 매체라도 내용이 다른 정보는 각각 계산합니다. 복제 기사 판별은 저장된 제목·본문 일부의 유사도와 같은 행사·발표자·신제품 발표 기준입니다."}
    if (not isinstance(record, dict) or not _name(record.get("name")) or not today or industry not in INDUSTRIES
            or record.get("industry", industry) != industry or record.get("status") == "archived"):
        return basis, False
    matches = []
    for document in documents:
        if not isinstance(document, dict) or document.get("industry", industry) != industry:
            continue
        published = _day(document.get("published_at"))
        collected = _day(document.get("collected_at"))
        if not published or not start <= published <= today or (collected and collected > today):
            continue
        if not _url(document.get("url")) or not _related(document, record):
            continue
        matches.append(dict(document, _publication_day=published, _publisher=_publisher(document)))
    matches.sort(key=lambda item: (item["_publication_day"], _url(item.get("url"))))
    groups = []
    urls = {}
    for document in matches:
        identities = {_url(document.get(key)) for key in ("url", "originallink", "original_url", "origin_url")}
        identities.update(_url(value) for value in document.get("syndicated_urls", []) if isinstance(value, str))
        identities.discard("")
        group = next((urls[value] for value in identities if value in urls), None)
        if group is None:
            group = next((item for item in groups if _same_copy(item[0], document, record)), None)
        if group is None:
            group = [document]
            groups.append(group)
        else:
            group.append(document)
        for value in identities:
            urls[value] = group
    independent = groups
    representatives = [group[0] for group in independent]
    dates = Counter(doc["_publication_day"].isoformat() for doc in representatives)
    businesses = set().union(*(_businesses(doc, record) for doc in representatives)) if representatives else set()
    reviewers = {_publisher(doc) for doc in representatives if _consumer_review(doc)}
    count, days = len(representatives), len(dates)
    all_announcement = bool(representatives) and all(_news(doc) and ANNOUNCEMENT.search(_text(doc)) for doc in representatives)
    one_business_only = len(businesses) == 1 and not reviewers and all_announcement
    if len(businesses) >= 2:
        distribution = "자료에 서로 다른 사업자·행사·장소 {}곳이 명시되어 있습니다.".format(len(businesses))
    elif len(reviewers) >= 2:
        distribution = "독립 작성자 {}명의 직접 소비·방문 후기가 확인됩니다.".format(len(reviewers))
    elif one_business_only:
        distribution = "한 사업자의 신제품·행사 안내에 집중되어 있습니다."
    elif len(reviewers) == 1:
        distribution = "직접 소비·방문 후기 1건이 있으나 여러 사업자·소비자로의 확산 근거는 부족합니다."
    else:
        distribution = "여러 사업자 또는 독립 소비자 후기로의 확산은 아직 확인되지 않았습니다."
    basis.update(information_count=count, appearance_days=days, source_count=len({_publisher(doc) for doc in representatives}),
                 consumer_review_count=len(reviewers), business_count=len(businesses), business_names=sorted(businesses),
                 duplicate_count=len(matches) - count, matched_document_count=len(matches), distribution_reason=distribution,
                 daily_counts=[{"date": (start + timedelta(days=i)).isoformat(), "count": dates.get((start + timedelta(days=i)).isoformat(), 0)} for i in range(window_days)],
                 sources=[{"url": doc.get("url"), "title": doc.get("title", ""),
                           "published_at": doc["_publication_day"].isoformat(),
                           "publisher": doc.get("publisher") or doc["_publisher"], "publisher_id": doc["_publisher"],
                           "document_id": doc.get("id", ""), "source_type": doc.get("source_type", "unknown"),
                           "consumer_review": _consumer_review(doc), "business_names": sorted(_businesses(doc, record)),
                           "grouped_urls": sorted({_url(item.get("url")) for item in group}),
                           "content_scope": doc.get("content_scope", "search_snippet")}
                          for group in independent for doc in group[:1]])
    return basis, one_business_only


def classify_signal(record, industry, data_dir, today, documents=None):
    """Show 30 calendar days of evidence; classify using only today-6..today.

    Seven items plus repeated dates and explicit distribution => rising;
    three to six => steady, except concentrated single-business PR coverage;
    all other cases => watch. Neither window issues requests or deletes records.
    """
    today = _day(today)
    valid = (isinstance(record, dict) and _name(record.get("name")) and today and industry in INDUSTRIES
             and record.get("industry", industry) == industry and record.get("status") != "archived")
    if documents is None:
        documents = load_information_documents(industry, data_dir, today) if valid else []
    else:
        documents = list(documents)
    basis, one_business_only = _information_basis(record, industry, today, documents, SIGNAL_WINDOW_DAYS)
    information_basis, _ = _information_basis(record, industry, today, documents, INFORMATION_WINDOW_DAYS)
    signal_urls = {_url(source["url"]) for source in basis["sources"]}
    for source in information_basis["sources"]:
        # A copied group's 30-day representative may differ from its seven-day
        # representative. Tag actual counted URLs, never infer use from age.
        source["used_for_signal"] = _url(source["url"]) in signal_urls
    information_basis["sources"].sort(key=lambda source: (source["published_at"], _url(source["url"])), reverse=True)
    if not valid:
        return _result("watch", "최근 7일 정보를 계산할 수 없어 관찰합니다.", basis, information_basis)
    count, days = basis["information_count"], basis["appearance_days"]
    distribution = basis["distribution_reason"]
    if count == 0:
        return _result("watch", "최근 7일 독립 정보가 0건입니다. 항목을 유지하고 새 정보를 추가 확인합니다.", basis, information_basis)
    prefix = "최근 7일 독립 정보 {}건이 {}일에 걸쳐 확인되었습니다. ".format(count, days)
    if one_business_only:
        return _result("watch", prefix + "한 사업자의 발표에 집중되어 관찰합니다.", basis, information_basis)
    if count >= RISING_COUNT:
        if days < 2:
            return _result("watch", prefix + "하루에 집중되어 여러 날짜에 반복되는지 관찰합니다.", basis, information_basis)
        if basis["business_count"] >= 2 or basis["consumer_review_count"] >= 2:
            return _result("rising", prefix + distribution + " 7건 이상·여러 날짜·확산 근거 기준을 충족했습니다.", basis, information_basis)
        return _result("watch", prefix + "여러 사업자·소비자로의 확산 근거가 부족해 관찰합니다.", basis, information_basis)
    if count >= STEADY_COUNT:
        return _result("steady", prefix + "3~6건의 지속 언급 기준에 따라 유지로 표시합니다.", basis, information_basis)
    return _result("watch", prefix + "1~2건으로 아직 근거가 적어 관찰합니다.", basis, information_basis)
