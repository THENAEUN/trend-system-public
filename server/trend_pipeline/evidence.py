"""Check source attribution without another paid model call.

Matching literal text verifies attribution, not the truth of the publisher's
claim. Missing/blocked pages and unknown dates never become promotion evidence.
"""
from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import re
import socket
from datetime import date, timedelta
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from .storage import now_kst, read_json, write_json
from .provider import canonical_url


def normalized(text):
    return re.sub(r"\s+", "", str(text or "")).casefold()


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text = []
        self.article_text = []
        self.dates = set()
        self.visible_dates = set()
        self.hidden = 0
        self.ld = False
        self.ld_text = []
        self.contexts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        marker = " ".join((attrs.get("id", ""), attrs.get("class", ""))).lower()
        excluded = tag in {"nav", "aside", "footer"} or bool(re.search(r"(?:comment|reply|review|댓글)", marker))
        publication = (attrs.get("itemprop", "").lower() == "datepublished"
                       or "pubdate" in attrs
                       or bool(re.search(r"(?:publish(?:ed|date|_date)|post[_-]?(?:date|adddate)|article[_-]?date|date[_-]?published)", marker)))
        article = tag in {"article", "main"} or attrs.get("itemprop", "").lower() == "articlebody"
        if tag not in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}:
            self.contexts.append((tag, excluded, publication, article))
        if tag in ("script", "style", "noscript"):
            self.hidden += 1
            self.ld = tag == "script" and attrs.get("type", "").lower() == "application/ld+json"
        if tag == "meta" and not any(context[1] for context in self.contexts):
            key = (attrs.get("property") or attrs.get("name") or attrs.get("itemprop") or "").lower()
            if key in ("article:published_time", "datepublished", "pubdate", "date", "dcterms.created", "og:published_time"):
                self.add_date(attrs.get("content", ""))
        if publication and not any(context[1] for context in self.contexts):
            self.add_date(attrs.get("datetime") or attrs.get("content", ""))

    def add_date(self, value, visible=False):
        matched = re.search(r"(?<!\d)(\d{4})\s*(?:[-./]|년)\s*(\d{1,2})\s*(?:[-./]|월)\s*(\d{1,2})(?:일)?(?!\d)", str(value))
        if not matched:
            return
        try:
            parsed = date(*(int(part) for part in matched.groups())).isoformat()
            self.dates.add(parsed)
            if visible:
                self.visible_dates.add(parsed)
        except ValueError:
            pass

    def handle_data(self, data):
        if self.ld:
            self.ld_text.append(data)
        if not self.hidden and not any(context[1] for context in self.contexts):
            self.text.append(data)
            if any(context[3] for context in self.contexts):
                self.article_text.append(data)
            explicit_publication = re.search(r"(?:입력|기사입력|등록일|작성일|게시일|발행일|Published|Posted)\s*[:：]?\s*\d{4}", data, re.I)
            if any(context[2] for context in self.contexts) or explicit_publication:
                self.add_date(data[explicit_publication.start():] if explicit_publication else data, visible=True)

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript"):
            if self.ld:
                try:
                    self.read_ld(json.loads("".join(self.ld_text)))
                except (ValueError, TypeError):
                    pass
                self.ld_text = []
            self.hidden = max(0, self.hidden - 1)
            self.ld = False
        for index in range(len(self.contexts) - 1, -1, -1):
            if self.contexts[index][0] == tag:
                del self.contexts[index:]
                break

    def read_ld(self, item):
        if isinstance(item, dict):
            # Comments/reviews have their own dates: do not borrow those as the
            # publication date of the page under examination.
            types = item.get("@type", [])
            types = types if isinstance(types, list) else [types]
            if any(t in ("Article", "NewsArticle", "BlogPosting", "WebPage", "ReportageNewsArticle") for t in types):
                self.add_date(item.get("datePublished", ""))
            for key in ("@graph", "mainEntity"):
                if key in item:
                    self.read_ld(item[key])
        elif isinstance(item, list):
            for child in item:
                self.read_ld(child)


def fetch_page(url, redirects=3):
    """Resolve and pin public addresses for each hop; no arbitrary local fetches."""
    for _ in range(redirects + 1):
        parsed = urlsplit(url)
        if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("unsafe_url")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if port != (443 if parsed.scheme == "https" else 80):
            raise ValueError("unsafe_port")
        addresses = {a[4][0] for a in socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)}
        if not addresses or not all(ipaddress.ip_address(ip).is_global for ip in addresses):
            raise ValueError("non_public_address")
        address = sorted(addresses)[0]
        connection_type = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        connection = connection_type(parsed.hostname, port=port, timeout=8)
        connection._create_connection = lambda _target, timeout, source_address=None: socket.create_connection((address, port), timeout, source_address)
        try:
            path = parsed.path or "/"
            if parsed.query:
                path += "?" + parsed.query
            connection.request("GET", path, headers={"User-Agent": "TourismTrendEvidence/1.0", "Accept": "text/html,application/xhtml+xml", "Accept-Encoding": "identity"})
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader("Location")
                if not location:
                    raise ValueError("redirect_missing")
                url = urljoin(url, location)
                continue
            if response.status != 200:
                raise ValueError("source_unavailable")
            content_type = response.getheader("Content-Type", "").lower()
            if "html" not in content_type:
                raise ValueError("unsupported_source")
            body = response.read(1_000_001)
            if len(body) > 1_000_000:
                raise ValueError("source_too_large")
            charset = re.search(r"charset=([\w-]+)", content_type)
            return body.decode(charset.group(1) if charset else "utf-8", errors="replace")
        finally:
            connection.close()
    raise ValueError("too_many_redirects")


class EvidenceVerifier:
    def __init__(self, cache_dir, analysis_date, max_fetches=24, fetcher=fetch_page):
        self.cache_dir = cache_dir
        self.day = analysis_date
        self.max_fetches = max_fetches
        self.fetches = 0
        self.fetcher = fetcher
        self.pages = {}

    def verify(self, evidence, candidate_names=None):
        if not isinstance(evidence, dict):
            return {"verified": False, "claim_verified": False, "date_verified": False,
                    "verification_scope": "unverified", "verification_error": "invalid_source"}
        item = dict(evidence)
        tool_verified = item.get("verified") is True
        item.update(verified=False, claim_verified=False, date_verified=False,
                    verification_scope="unverified")
        if not canonical_url(item.get("url")):
            item["verification_error"] = "invalid_url"
            return item
        excerpt = str(item.get("excerpt", "")).strip()[:600]
        supplied_date = item.get("published_at", "")
        published = None
        # Only a missing date may be recovered. A malformed or conflicting
        # explicit assertion must not silently turn into a different date.
        if supplied_date not in (None, ""):
            try:
                if not isinstance(supplied_date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", supplied_date):
                    raise ValueError("invalid_date")
                published = date.fromisoformat(supplied_date)
            except (ValueError, TypeError):
                item["verification_error"] = "invalid_date"
                return item
        if not tool_verified or (published is not None and published > self.day) or len(normalized(excerpt)) < 12:
            item["verification_error"] = "insufficient_attribution"
            return item
        names = [normalized(name) for name in candidate_names or []
                 if isinstance(name, str) and len(normalized(name)) >= 2]
        url = item.get("url", "")
        # The key uses the original attribution (blank for an unknown date);
        # the cached result carries any date independently recovered below.
        key = hashlib.sha256(json.dumps([url, excerpt, published.isoformat() if published else "",
                                        sorted(names), "article_context_v2"], ensure_ascii=False).encode()).hexdigest()
        cache_path = self.cache_dir / (key + ".json")
        try:
            cache = read_json(cache_path, {})
        except (ValueError, OSError):
            cache = {}
        if (not isinstance(cache, dict) or not isinstance(cache.get("result"), dict)
                or not isinstance(cache.get("checked_on"), str)):
            cache = {}
        if published is None and cache:
            try:
                cached_date = date.fromisoformat(cache["result"].get("published_at", ""))
                if cached_date > self.day or cache["result"].get("claim_verified") is not True or cache["result"].get("date_verified") is not True:
                    cache = {}
            except (TypeError, ValueError):
                cache = {}
        if cache.get("checked_on", "") >= (self.day - timedelta(days=7)).isoformat() and cache.get("checked_on", "") <= self.day.isoformat() and cache.get("verified") is True:
            item.update(cache["result"])
            return item
        if url not in self.pages:
            if self.fetches >= self.max_fetches:
                item["verification_error"] = "verification_budget"
                return item
            self.fetches += 1
            try:
                parser = PageParser()
                parser.feed(self.fetcher(url))
                self.pages[url] = parser
            except (OSError, ValueError, http.client.HTTPException, LookupError):
                self.pages[url] = None
        parser = self.pages[url]
        if parser is None:
            item["verification_error"] = "source_unavailable"
            return item
        article_text = normalized(" ".join(parser.article_text or parser.text))
        relevant = candidate_names is None or any(name in article_text for name in names)
        claim_verified = normalized(excerpt) in article_text and relevant
        recovered = False
        if published is None and claim_verified and len(parser.dates) == 1:
            page_date = date.fromisoformat(next(iter(parser.dates)))
            if page_date <= self.day:
                published = page_date
                recovered = True
        # Conflicting article dates cannot substantiate an exact publication date.
        date_verified = published is not None and parser.dates == {published.isoformat()}
        verified = claim_verified and date_verified
        result = {"verified": verified, "claim_verified": claim_verified,
                  "date_verified": date_verified,
                  "published_at": published.isoformat() if published else "",
                  "publication_date_source": ("page_visible_publication_date" if published and published.isoformat() in parser.visible_dates
                                              else "page_metadata" if recovered else "matched_attribution"),
                  "verification_scope": "tool_source_and_page" if verified else "page_excerpt_only" if claim_verified else "unverified",
                  "verified_at": now_kst().isoformat(),
                  "verification_error": None if verified else "candidate_not_in_article" if not relevant else "date_or_excerpt_unconfirmed"}
        item.update(result)
        write_json(cache_path, {"checked_on": self.day.isoformat(), "verified": verified, "result": result})
        return item

    def verify_candidates(self, candidates):
        candidates = [c for c in candidates if isinstance(c, dict)] if isinstance(candidates, list) else []
        candidates = [dict(c, evidence=c.get("evidence") if isinstance(c.get("evidence"), list) else []) for c in candidates]
        output = []
        # Interleave evidence so the first candidate cannot exhaust the budget.
        for candidate in candidates:
            row = dict(candidate)
            row["evidence"] = []
            output.append(row)
        for index in range(max((len(c.get("evidence", [])) for c in candidates), default=0)):
            for original, row in zip(candidates, output):
                if index < len(original.get("evidence", [])):
                    names = [original.get("name", "")] + (original.get("aliases", []) if isinstance(original.get("aliases"), list) else [])
                    checked = self.verify(original["evidence"][index], candidate_names=names)
                    row["evidence"].append(checked)
        return output
