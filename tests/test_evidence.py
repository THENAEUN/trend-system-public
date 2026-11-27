"""Independent page-verification checks: no real sockets or paid API calls."""
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from server.trend_pipeline import evidence as module
from server.trend_pipeline import run_daily as runner
from server.trend_pipeline.storage import read_json


DAY = date(2026, 9, 7)
QUOTE = "서로 다른 카페에서 우베 라떼를 찾아 구매하는 소비자가 늘었다."
HTML = '<html><head><meta property="article:published_time" content="2026-09-05T08:00:00+09:00"></head><body><p>' + QUOTE + '</p></body></html>'


def source(**overrides):
    row = {"url": "https://publisher.example.org/story", "published_at": "2026-09-05",
           "excerpt": QUOTE, "verified": True, "verification_scope": "tool_source_only",
           "claim_verified": False, "date_verified": False, "publisher": "Publisher",
           "signal_type": "consumer", "is_promotional": False}
    row.update(overrides)
    return row


def addresses(ip):
    return [(2, 1, 6, "", (ip, 443))]


def connection(status=200, headers=None, body=HTML.encode("utf-8")):
    conn = Mock()
    result = Mock(status=status)
    header_map = {"Content-Type": "text/html; charset=utf-8"}
    header_map.update(headers or {})
    result.getheader.side_effect = lambda key, default=None: header_map.get(key, default)
    result.read.return_value = body
    conn.getresponse.return_value = result
    return conn


class VerificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cache = Path(self.temp.name)

    def verifier(self, html=HTML, budget=24):
        fetcher = Mock(return_value=html)
        return module.EvidenceVerifier(self.cache, DAY, max_fetches=budget, fetcher=fetcher), fetcher

    def test_literal_visible_quote_and_exact_publication_date_verify_attribution(self):
        verifier, fetcher = self.verifier()
        item = verifier.verify(source())
        self.assertTrue(item["verified"])
        self.assertTrue(item["claim_verified"])
        self.assertTrue(item["date_verified"])
        self.assertEqual(item["verification_scope"], "tool_source_and_page")
        fetcher.assert_called_once_with(source()["url"])

    def test_date_alone_cannot_verify_a_paraphrased_quote(self):
        verifier, _ = self.verifier()
        item = verifier.verify(source(excerpt="전국 카페에서 우베 메뉴의 판매가 폭발적으로 증가하였다."))
        self.assertFalse(item["verified"])
        self.assertFalse(item["claim_verified"])
        self.assertTrue(item["date_verified"])

    def test_quote_alone_cannot_borrow_a_date_from_body_text(self):
        verifier, _ = self.verifier('<p>2026-09-05</p><p>' + QUOTE + '</p>')
        item = verifier.verify(source())
        self.assertTrue(item["claim_verified"])
        self.assertFalse(item["date_verified"])
        self.assertFalse(item["verified"])

    def test_malformed_or_future_attributed_dates_do_not_fetch(self):
        for value in ["2026-02-31", "2026-09-08", "2026-9-5", 20260905]:
            verifier, fetcher = self.verifier()
            item = verifier.verify(source(published_at=value))
            with self.subTest(value=value):
                self.assertFalse(item["verified"])
                fetcher.assert_not_called()

    def test_missing_dates_recovered_from_unique_nonfuture_article_metadata(self):
        for value in ["", None]:
            verifier, fetcher = self.verifier()
            result = verifier.verify_candidates([{"name": "우베 라떼", "evidence": [source(published_at=value)]}])
            item = result[0]["evidence"][0]
            with self.subTest(value=value):
                self.assertTrue(item["verified"])
                self.assertTrue(item["date_verified"])
                self.assertEqual(item["published_at"], "2026-09-05")
                self.assertEqual(item["publication_date_source"], "page_metadata")
        self.assertEqual(verifier.fetches, 0)  # None and blank share the same safe cache key.

    def test_recovered_publication_date_survives_cache_without_model_date(self):
        verifier, _ = self.verifier()
        recovered = verifier.verify(source(published_at=""), candidate_names=["우베 라떼"])
        self.assertEqual(recovered["published_at"], "2026-09-05")
        fetcher = Mock(side_effect=AssertionError("Recovered date must be restored from cache"))
        next_process = module.EvidenceVerifier(self.cache, DAY + timedelta(days=1), fetcher=fetcher)
        cached = next_process.verify(source(published_at=""), candidate_names=["우베 라떼"])
        self.assertTrue(cached["verified"])
        self.assertEqual(cached["published_at"], "2026-09-05")
        self.assertEqual(cached["publication_date_source"], "page_metadata")
        fetcher.assert_not_called()

    def test_unknown_date_never_recovered_from_missing_conflicting_or_future_metadata(self):
        pages = [
            '<p>2026-09-05</p><p>' + QUOTE + '</p>',
            HTML.replace('</head>', '<meta itemprop="datePublished" content="2026-09-04"></head>'),
            HTML.replace('2026-09-05T08:00:00+09:00', '2026-09-08T08:00:00+09:00'),
        ]
        for html in pages:
            verifier, _ = self.verifier(html)
            with self.subTest(html=html):
                item = verifier.verify(source(published_at=""), candidate_names=["우베 라떼"])
                self.assertFalse(item["verified"])
                self.assertFalse(item["date_verified"])
                self.assertEqual(item["published_at"], "")

    def test_unknown_date_requires_literal_quote_and_candidate_relevance(self):
        verifier, fetcher = self.verifier()
        unrelated = verifier.verify(source(published_at=""), candidate_names=["말차 라떼"])
        self.assertFalse(unrelated["verified"])
        self.assertEqual(unrelated["published_at"], "")
        fetcher.assert_called_once()
        mismatch = verifier.verify(source(published_at="", excerpt="우베 라떼를 전국 모든 카페에서 엄청나게 많이 판매하고 있다."), candidate_names=["우베 라떼"])
        self.assertFalse(mismatch["verified"])
        self.assertFalse(mismatch["date_verified"])
        self.assertEqual(mismatch["published_at"], "")

    def test_explicit_wrong_date_is_not_replaced_by_actual_page_date(self):
        verifier, _ = self.verifier()
        item = verifier.verify(source(published_at="2026-09-04"), candidate_names=["우베 라떼"])
        self.assertFalse(item["verified"])
        self.assertFalse(item["date_verified"])
        self.assertEqual(item["published_at"], "2026-09-04")

    def test_untrusted_tool_provenance_and_short_quotes_do_not_fetch(self):
        for item in [source(verified=False), source(excerpt="우베 인기")]:
            verifier, fetcher = self.verifier()
            self.assertFalse(verifier.verify(item)["verified"])
            fetcher.assert_not_called()

    def test_conflicting_article_dates_reject_exact_date_verification(self):
        html = HTML.replace("</head>", '<meta itemprop="datePublished" content="2026-09-04"></head>')
        verifier, _ = self.verifier(html)
        item = verifier.verify(source())
        self.assertTrue(item["claim_verified"])
        self.assertFalse(item["date_verified"])
        self.assertFalse(item["verified"])

    def test_jsonld_article_date_is_allowed_but_nested_review_date_is_not_borrowed(self):
        review = '<script type="application/ld+json">{"@type":"Product","review":{"@type":"Review","datePublished":"2026-09-05"}}</script>'
        verifier, _ = self.verifier(review + '<p>' + QUOTE + '</p>')
        self.assertFalse(verifier.verify(source())["date_verified"])
        article = '<script type="application/ld+json">{"@graph":[{"@type":"NewsArticle","datePublished":"2026-09-05","review":{"@type":"Review","datePublished":"2026-09-04"}}]}</script>'
        verifier, _ = self.verifier(article + '<p>' + QUOTE + '</p>')
        self.assertTrue(verifier.verify(source())["verified"])

    def test_script_and_jsonld_text_do_not_substitute_for_visible_quote(self):
        html = '<meta property="article:published_time" content="2026-09-05"><script>' + QUOTE + '</script><style>' + QUOTE + '</style>'
        verifier, _ = self.verifier(html)
        item = verifier.verify(source())
        self.assertTrue(item["date_verified"])
        self.assertFalse(item["claim_verified"])

    def test_fetch_budget_counts_unique_pages_and_preserves_cached_page_checks(self):
        verifier, fetcher = self.verifier(budget=1)
        self.assertTrue(verifier.verify(source())["verified"])
        second = verifier.verify(source(url="https://second.example.org/story"))
        self.assertFalse(second["verified"])
        self.assertEqual(second["verification_error"], "verification_budget")
        same_page = verifier.verify(source(excerpt=QUOTE[:-5]))
        self.assertTrue(same_page["verified"])
        self.assertEqual(verifier.fetches, 1)
        fetcher.assert_called_once()

    def test_successful_cache_survives_processes_then_expires(self):
        verifier, _ = self.verifier()
        verifier.verify(source())
        no_fetch = Mock(side_effect=AssertionError("A recent confirmed source must come from cache"))
        tomorrow = module.EvidenceVerifier(self.cache, DAY + timedelta(days=1), fetcher=no_fetch)
        self.assertTrue(tomorrow.verify(source())["verified"])
        self.assertEqual(tomorrow.fetches, 0)
        expired_fetch = Mock(return_value=HTML)
        later = module.EvidenceVerifier(self.cache, DAY + timedelta(days=8), fetcher=expired_fetch)
        self.assertTrue(later.verify(source())["verified"])
        expired_fetch.assert_called_once()

    def test_source_failure_is_unverified_and_not_repeated_in_same_batch(self):
        fetcher = Mock(side_effect=OSError("source denied request"))
        verifier = module.EvidenceVerifier(self.cache, DAY, fetcher=fetcher)
        self.assertFalse(verifier.verify(source())["verified"])
        self.assertFalse(verifier.verify(source(excerpt=QUOTE[:-5]))["verified"])
        fetcher.assert_called_once()

    def test_candidates_share_budget_fairly_across_first_evidence(self):
        verifier, fetcher = self.verifier(budget=2)
        rows = [{"name": "우베", "evidence": [source(), source(url="https://third.example.org/story")]},
                {"name": "우베 라떼", "evidence": [source(url="https://second.example.org/story")]}]
        result = verifier.verify_candidates(rows)
        self.assertTrue(result[0]["evidence"][0]["verified"])
        self.assertTrue(result[1]["evidence"][0]["verified"])
        self.assertEqual(result[0]["evidence"][1]["verification_error"], "verification_budget")
        self.assertEqual(fetcher.call_count, 2)
        self.assertEqual(rows[0]["evidence"][0]["verification_scope"], "tool_source_only")

    def test_unrelated_true_excerpt_cannot_support_a_different_candidate(self):
        verifier, _ = self.verifier()
        result = verifier.verify_candidates([{"name": "말차 라떼", "evidence": [source()]}])
        self.assertFalse(result[0]["evidence"][0]["verified"])
        self.assertEqual(result[0]["evidence"][0]["verification_error"], "candidate_not_in_article")

    def test_candidate_can_be_in_article_heading_outside_the_literal_quote(self):
        quote = "주말에는 이 음료를 주문하려는 고객들의 대기 줄이 이어졌다."
        html = HTML.replace('<p>' + QUOTE + '</p>', '<article><h1>우베 라떼를 찾는 사람들</h1><p>' + quote + '</p></article>')
        verifier, _ = self.verifier(html)
        item = verifier.verify(source(excerpt=quote), candidate_names=["우베 라떼"])
        self.assertTrue(item["verified"])

    def test_candidate_in_unrelated_navigation_cannot_supply_article_relevance(self):
        html = HTML.replace('<p>' + QUOTE + '</p>', '<nav>말차 라떼</nav><article><p>' + QUOTE + '</p></article>')
        verifier, _ = self.verifier(html)
        item = verifier.verify(source(), candidate_names=["말차 라떼"])
        self.assertFalse(item["claim_verified"])
        self.assertEqual(item["verification_error"], "candidate_not_in_article")

    def test_long_quote_must_match_beyond_the_old_hundred_character_prefix(self):
        literal = QUOTE * 5
        verifier, _ = self.verifier(HTML.replace(QUOTE, literal))
        item = verifier.verify(source(excerpt=literal + " 출처에 없는 새로운 주장이다."))
        self.assertFalse(item["claim_verified"])

    def test_explicit_visible_article_date_is_verified_without_borrowing_comments(self):
        for dateline in ['<span class="article-date">2026. 9. 5. 08:00</span>',
                         '<p>입력 2026-09-05 08:00</p>',
                         '<time itemprop="datePublished">2026년 9월 5일</time>']:
            with self.subTest(dateline=dateline):
                verifier, _ = self.verifier(dateline + '<p>' + QUOTE + '</p><section id="comments"><p>작성일 2026-09-06</p></section>')
                item = verifier.verify(source(published_at=""), candidate_names=["우베 라떼"])
                self.assertTrue(item["verified"])
                self.assertEqual(item["published_at"], "2026-09-05")
                self.assertEqual(item["publication_date_source"], "page_visible_publication_date")

    def test_comment_publication_label_does_not_become_the_article_date(self):
        verifier, _ = self.verifier('<p>' + QUOTE + '</p><section id="comments"><p>작성일 2026-09-05</p></section>')
        item = verifier.verify(source(published_at=""))
        self.assertTrue(item["claim_verified"])
        self.assertFalse(item["date_verified"])

    def test_malformed_source_url_never_fetches_or_crashes(self):
        verifier, fetcher = self.verifier()
        for value in [None, [], {}, 7, "file:///etc/passwd"]:
            with self.subTest(value=value):
                result = verifier.verify(source(url=value))
                self.assertFalse(result["verified"])
        fetcher.assert_not_called()

    def test_malformed_source_cache_is_ignored_and_refetched(self):
        values = [[], "invalid", {"checked_on": None, "verified": True, "result": {}},
                  {"checked_on": DAY.isoformat(), "verified": True},
                  {"checked_on": DAY.isoformat(), "verified": True, "result": "invalid"}]
        for value in values:
            verifier, fetcher = self.verifier()
            with self.subTest(value=value), patch.object(module, "read_json", return_value=value):
                self.assertTrue(verifier.verify(source())["verified"])
                fetcher.assert_called_once()

    def test_primitive_bad_source_returns_unverified_without_crashing(self):
        verifier, fetcher = self.verifier()
        for value in [None, 7, "bad source", []]:
            with self.subTest(value=value):
                result = verifier.verify(value)
                self.assertIsInstance(result, dict)
                self.assertFalse(result.get("verified"))
        fetcher.assert_not_called()


class FetchSafetyTests(unittest.TestCase):
    def test_initial_private_or_mixed_dns_result_blocked_before_connection(self):
        for resolved in [addresses("127.0.0.1"), addresses("169.254.169.254"),
                         addresses("93.184.216.34") + addresses("10.0.0.1")]:
            with patch.object(module.socket, "getaddrinfo", return_value=resolved), \
                    patch.object(module.http.client, "HTTPSConnection") as factory:
                with self.subTest(resolved=resolved), self.assertRaises(ValueError):
                    module.fetch_page("https://publisher.example.org/story")

                factory.assert_not_called()

    def test_redirect_to_private_host_is_blocked_and_first_connection_closed(self):
        initial = connection(302, {"Location": "https://internal.example.org/private"})
        with patch.object(module.socket, "getaddrinfo", side_effect=[addresses("93.184.216.34"), addresses("192.168.0.1")]), \
                patch.object(module.http.client, "HTTPSConnection", return_value=initial) as factory:
            with self.assertRaisesRegex(ValueError, "non_public_address"):
                module.fetch_page("https://publisher.example.org/story")
            factory.assert_called_once()
            initial.close.assert_called_once()

    def test_each_public_redirect_hop_is_resolved_and_connection_ip_is_pinned(self):
        initial = connection(302, {"Location": "/final?article=2"})
        final = connection()
        with patch.object(module.socket, "getaddrinfo", side_effect=[addresses("93.184.216.34"), addresses("8.8.8.8")]) as dns, \
                patch.object(module.http.client, "HTTPSConnection", side_effect=[initial, final]) as factory, \
                patch.object(module.socket, "create_connection") as socket_connect:
            self.assertEqual(module.fetch_page("https://publisher.example.org/start"), HTML)
            final._create_connection(("attacker-changed-host", 443), 8)
            socket_connect.assert_called_once_with(("8.8.8.8", 443), 8, None)
            self.assertEqual(dns.call_count, 2)
            self.assertEqual(factory.call_count, 2)
            self.assertEqual(final.request.call_args[0][:2], ("GET", "/final?article=2"))
            initial.close.assert_called_once()
            final.close.assert_called_once()

    def test_credentials_nonhttp_and_nondefault_ports_are_blocked(self):
        with patch.object(module.socket, "getaddrinfo") as dns:
            for url in ["file:///etc/passwd", "https://user:pass@publisher.example.org/path", "https://publisher.example.org:444/path"]:
                with self.subTest(url=url), self.assertRaises(ValueError):
                    module.fetch_page(url)
            dns.assert_not_called()

    def test_redirects_and_size_are_bounded_and_nonhtml_rejected(self):
        cases = [(connection(302, {"Location": "/again"}), "too_many_redirects"),
                 (connection(body=b"x" * 1_000_001), "source_too_large"),
                 (connection(headers={"Content-Type": "application/json"}), "unsupported_source")]
        for conn, message in cases:
            with patch.object(module.socket, "getaddrinfo", return_value=addresses("93.184.216.34")), \
                    patch.object(module.http.client, "HTTPSConnection", return_value=conn):
                with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                    module.fetch_page("https://publisher.example.org/story")


class RunnerBudgetTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)
        self.clock = patch.object(runner, "now_kst", return_value=datetime(2026, 9, 7, 7, tzinfo=timezone(timedelta(hours=9))))
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.seeds = patch.object(runner, "legacy_seeds", return_value=[])
        self.seeds.start()
        self.addCleanup(self.seeds.stop)

    def test_failed_attempts_are_reserved_before_call_and_obey_daily_cap(self):
        def fail(*args):
            ledger = read_json(self.data / "runs" / "2026-09-07.json")
            self.assertEqual(len(ledger["attempts"]), 1)
            self.assertEqual(ledger["attempts"][0]["status"], "started")
            raise RuntimeError("secret credential must not be written")
        collector = Mock(side_effect=fail)
        result = runner.run_daily(DAY, self.data, industries=["cafe-dessert", "restaurant"],
                                  collector=collector, config={}, max_requests=1)
        collector.assert_called_once()
        self.assertEqual(result["requests_used"], 1)
        self.assertEqual(result["industries"], {"cafe-dessert": "unavailable", "restaurant": "unavailable"})
        ledger = read_json(self.data / "runs" / "2026-09-07.json")
        self.assertEqual(ledger["attempts"][0]["status"], "failed")
        self.assertNotIn("secret credential", str(ledger))
        runner.run_daily(DAY, self.data, industries=["cafe-dessert"], collector=collector, config={}, max_requests=1)
        collector.assert_called_once()

    def test_successful_same_day_snapshot_uses_cache_without_another_call(self):
        collector = Mock(return_value={"candidates": [], "checked_ids": [], "usage": {}, "model": "mock"})
        runner.run_daily(DAY, self.data, industries=["cafe-dessert"], collector=collector, config={}, max_requests=1)
        result = runner.run_daily(DAY, self.data, industries=["cafe-dessert"], collector=collector, config={}, max_requests=1)
        collector.assert_called_once()
        self.assertEqual(result["industries"]["cafe-dessert"], "cached")
        self.assertEqual(result["requests_used"], 1)


if __name__ == "__main__":
    unittest.main()
