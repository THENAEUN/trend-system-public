"""Archive integration and bounded NAVER collection without network access."""
import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
from trend_pipeline import corpus


DAY = date(2026, 9, 7)
NOW = datetime(2026, 9, 7, 7, 0, tzinfo=corpus.KST)


def blog(account="alice", post="100", **kwargs):
    value = {"title": "요즘 <b>인기</b> 말차 &amp; 디저트", "description": "말차 라떼를 주문한 후기입니다.",
             "link": "https://blog.naver.com/{}/{}".format(account, post),
             "bloggerName": account, "bloggerLink": "https://blog.naver.com/" + account,
             "postDate": "20260903", "collectedAt": "2026-09-03T12:00:00+09:00"}
    value.update(kwargs)
    return value


class FakeHTTP:
    def __init__(self, payload):
        self.data = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, maximum):
        return self.data[:maximum]


class CorpusTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.addCleanup(self.directory.cleanup)

    def save(self, relative, value):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        return path

    def archive(self, rows, day="2026-09-03", name="query.json"):
        return self.save("data/raw/cafe-dessert/{}/{}".format(day, name),
                         {"source": "naver-blog", "collectedAt": day, "items": rows})

    def test_loads_raw_records_with_real_author_metadata_and_lineage(self):
        path = self.archive([blog()])
        docs = corpus.load_corpus("cafe-dessert", DAY, self.root)
        self.assertEqual(len(docs), 1)
        doc = docs[0]
        self.assertEqual(doc["publisher_id"], "naver-blog:alice")
        self.assertEqual(doc["source_type"], "consumer")
        self.assertEqual(doc["published_at"], "2026-09-03")
        self.assertEqual(doc["date_source"], "naver_postdate")
        self.assertEqual(doc["title"], "요즘 인기 말차 & 디저트")
        self.assertIn("말차 라떼를 주문", doc["text"])
        self.assertEqual(doc["source_files"], [str(path.relative_to(self.root))])
        self.assertIsNone(doc["is_promotional"])
        self.assertFalse(doc["verified"])

    def test_prefers_raw_text_and_merges_prepared_and_search_query_lineage(self):
        self.archive([blog(discoveryQuery="말차")])
        self.archive([blog(discoveryQuery="디저트")], name="other.json")
        self.save("data/prepared/cafe-dessert_2026-09-03.json", {
            "source": "naver-blog", "preparedAt": "2026-09-05",
            "documents": [blog(description="가공 단계에서 변형된 텍스트"), blog("bob")]})
        docs = corpus.load_corpus("cafe-dessert", DAY, self.root)
        self.assertEqual(len(docs), 2)
        alice = next(doc for doc in docs if doc["publisher_id"] == "naver-blog:alice")
        self.assertEqual(len(alice["source_files"]), 3)
        self.assertIn("주문한 후기", alice["text"])
        self.assertEqual(alice["provenance"], "naver_search_archive")
        self.assertEqual(alice["discovery_queries"], ["디저트", "말차"])

    def test_canonicalizes_mobile_and_query_blog_urls_without_merging_authors(self):
        self.archive([blog(), blog(link="https://m.blog.naver.com/PostView.naver?blogId=alice&logNo=100&utm_source=x"), blog("bob")])
        docs = corpus.load_corpus("cafe-dessert", DAY, self.root)
        self.assertEqual(len(docs), 2)
        self.assertEqual({doc["publisher_id"] for doc in docs}, {"naver-blog:alice", "naver-blog:bob"})
        stable = corpus.load_corpus("cafe-dessert", DAY, self.root)
        self.assertEqual([doc["id"] for doc in docs], [doc["id"] for doc in stable])

    def test_rejects_future_publications_collection_and_artifact_dates(self):
        self.archive([blog(), blog("future", postDate="20260908"), blog("late", collectedAt="2026-09-08")])
        self.archive([blog("tomorrow")], day="2026-09-08")
        self.save("data/prepared/cafe-dessert_2026-09-03.json", {
            "preparedAt": "2026-09-08", "documents": [blog("future_prepared")]})
        docs = corpus.load_corpus("cafe-dessert", DAY, self.root)
        self.assertEqual([doc["publisher_id"] for doc in docs], ["naver-blog:alice"])

    def test_old_background_is_retained_but_cannot_be_current(self):
        self.archive([blog("current"), blog("background", postDate="20260701"),
                      blog("too_old", postDate="20260101"), blog("unknown", postDate="invalid")])
        docs = {doc["publisher_id"]: doc for doc in corpus.load_corpus("cafe-dessert", DAY, self.root)}
        self.assertEqual(len(docs), 3)
        self.assertTrue(docs["naver-blog:current"]["is_current"])
        self.assertEqual(docs["naver-blog:background"]["freshness"], "background")
        self.assertFalse(docs["naver-blog:background"]["is_current"])
        self.assertEqual(docs["naver-blog:unknown"]["freshness"], "undated")

    def test_news_prefers_original_host_and_collapses_syndication(self):
        rows = [{"title": "말차 디저트 소비 확산 여러 외식 브랜드가 새 메뉴를 선보인다", "description": "보도자료",
                 "originallink": "https://{}.example.org/story".format(publisher),
                 "link": "https://n.news.naver.com/article/123/000{}".format(index),
                 "pubDate": "Thu, 03 Sep 2026 09:00:00 +0900"}
                for index, publisher in enumerate(("one", "two"))]
        self.save("data/raw/cafe-dessert/2026-09-03/news.json", {"source": "naver-news", "items": rows})
        docs = corpus.load_corpus("cafe-dessert", DAY, self.root)
        self.assertEqual(len(docs), 1)
        self.assertEqual(docs[0]["publisher_id"], "one.example.org")
        self.assertEqual(docs[0]["syndicated_publishers"], ["two.example.org"])
        self.assertEqual(docs[0]["date_source"], "naver_pubdate")
        self.assertTrue(docs[0]["is_promotional"])

    def test_bad_archive_and_unsafe_urls_do_not_break_collection(self):
        self.archive([blog(link="http://127.0.0.1/private"), blog(link="javascript:alert(1)"), None])
        self.save("data/prepared/cafe-dessert_2026-09-03.json", {"documents": "bad"})
        self.assertEqual(corpus.load_corpus("cafe-dessert", DAY, self.root), [])

    def test_affiliate_and_compensation_disclosures_override_self_paid_and_old_false(self):
        disclosures = ["※ 위 링크는 제휴 링크입니다.", "이 글은 수수료를 지급받습니다.",
                       "구매 시 소정의 수수료가 발생합니다.", "쿠팡 파트너스 활동의 일환입니다.",
                       "제품 제공을 받아 작성했습니다.", "음료를 협찬받았습니다."]
        self.archive([blog("author{}".format(index), description=text + " #내돈내산",
                           is_promotional=False) for index, text in enumerate(disclosures)])
        docs = corpus.load_corpus("cafe-dessert", DAY, self.root)
        self.assertEqual(len(docs), len(disclosures))
        self.assertTrue(all(doc["is_promotional"] is True for doc in docs))

    def test_merging_saved_corpus_repairs_disclosure_and_never_loses_known_true(self):
        old = {"url": "https://blog.naver.com/author/100", "title": "과일 산도 후기",
               "text": "※ 위 링크는 제휴 링크입니다. #내돈내산맛집", "is_promotional": False}
        ordinary = dict(old, text="과일 산도 내돈내산 후기", is_promotional=False)
        self.assertTrue(corpus.merge_documents([old])[0]["is_promotional"])
        self.assertTrue(corpus.merge_documents([old, ordinary])[0]["is_promotional"])
        self.assertTrue(corpus.merge_documents([ordinary, old])[0]["is_promotional"])
        known = dict(ordinary, is_promotional=True)
        self.assertTrue(corpus.merge_documents([known, ordinary])[0]["is_promotional"])

    def test_ordinary_payment_fee_is_not_itself_an_ad_disclosure(self):
        self.archive([blog(description="예약 수수료가 비싸지만 방문해서 디저트를 주문했습니다.")])
        self.assertIsNone(corpus.load_corpus("cafe-dessert", DAY, self.root)[0]["is_promotional"])

    def test_discovery_stratifies_provider_first_80_across_current_dates_sources_and_queries(self):
        docs = []
        for index in range(120):
            docs.append({"id": "news{}".format(index), "url": "https://news{}.example.org/story".format(index),
                         "title": "여행 시장 자료", "text": "이용객 변화 자료입니다.", "published_at": DAY.isoformat(),
                         "publisher_id": "news{}".format(index), "source_type": "news", "provenance": "naver_search_live",
                         "discovery_queries": ["숙박 여행 트렌드"]})
        for index in range(90):
            docs.append({"id": "blog{}".format(index), "url": "https://blog.naver.com/author{}/100".format(index),
                         "title": "숙소 이용 후기", "text": "직접 방문하고 투숙한 후기입니다.",
                         "published_at": (DAY-timedelta(days=7+index % 24)).isoformat(),
                         "publisher_id": "blog{}".format(index), "source_type": "consumer", "provenance": "naver_search_archive",
                         "discovery_queries": ["신상 숙소" if index % 2 else "호텔 새로운 서비스"]})
        chosen = corpus.select_discovery_sample(docs, DAY, 120)
        self.assertEqual(len(chosen), 80)
        self.assertEqual({doc["source_type"] for doc in chosen}, {"consumer", "news"})
        self.assertGreaterEqual(sum(doc["source_type"] == "consumer" for doc in chosen), 20)
        self.assertGreaterEqual(sum(doc["source_type"] == "news" for doc in chosen), 10)
        self.assertEqual({min((DAY-date.fromisoformat(doc["published_at"])).days // 7, 3) for doc in chosen}, {0, 1, 2, 3})
        self.assertTrue({"신상 숙소", "호텔 새로운 서비스"} <= {query for doc in chosen for query in doc["discovery_queries"]})
        self.assertTrue(all(doc in docs for doc in chosen))
        self.assertEqual(chosen, corpus.select_discovery_sample(list(reversed(docs)), DAY, 80))

    def test_discovery_caps_authors_and_uses_undated_only_after_current_material(self):
        docs = [{"id": "doc{}".format(index), "url": "https://blog.naver.com/author/{}".format(index),
                 "title": "숙소 후기", "text": "직접 투숙한 후기입니다.", "published_at": DAY.isoformat(),
                 "publisher_id": "same-author", "source_type": "consumer"} for index in range(5)]
        docs += [{"id": "advert", "url": "https://merchant.example.org/1", "title": "숙소 후기",
                  "text": "제휴 링크입니다. 내돈내산", "published_at": DAY.isoformat(), "publisher_id": "merchant"},
                 {"id": "policy", "url": "https://news.example.org/1", "title": "정책 발표",
                  "text": "정부 예산과 정책 청사진 발표", "published_at": DAY.isoformat(), "publisher_id": "policy"},
                 {"id": "undated", "url": "https://other.example.org/1", "title": "숙소 후기",
                  "text": "직접 투숙한 후기입니다.", "published_at": "", "publisher_id": "undated"},
                 {"id": "future", "url": "https://future.example.org/1", "title": "숙소 후기",
                  "text": "직접 투숙한 후기입니다.", "published_at": (DAY+timedelta(days=1)).isoformat(), "publisher_id": "future"}]
        chosen = corpus.select_discovery_sample(docs, DAY)
        self.assertEqual(len(chosen), 5)
        self.assertEqual(sum(doc["publisher_id"] == "same-author" for doc in chosen), 2)
        self.assertEqual(chosen[-1]["id"], "undated")
        self.assertTrue(all(doc["publisher_id"] == "same-author" for doc in chosen[:2]))
        self.assertNotIn("future", [doc["id"] for doc in chosen])

    def collect(self, opener, **overrides):
        options = {"client_id": "test-client", "client_secret": "secret-never-save", "urlopen": opener, "max_queries": 2}
        options.update(overrides)
        with patch.object(corpus, "now_kst", return_value=NOW):
            return corpus.collect_fresh("cafe-dessert", DAY, options, self.root / "cache")

    def test_fresh_search_bounds_requests_and_uses_separate_blog_news_sources(self):
        opener = Mock(return_value=FakeHTTP({"total": 10000, "items": [blog()]}))
        result = self.collect(opener, per_query_limit=1000)
        self.assertEqual(opener.call_count, 2)
        self.assertEqual([report["source"] for report in result["queries"]], ["blog", "news"])
        for call in opener.call_args_list:
            request = call[0][0]
            self.assertEqual(urlsplit(request.full_url).hostname, "naverapihub.apigw.ntruss.com")
            self.assertEqual(parse_qs(urlsplit(request.full_url).query)["display"], ["100"])
            self.assertIn("X-ncp-apigw-api-key", request.headers)
            self.assertNotIn("secret-never-save", request.full_url)
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["queries"][0]["accepted"], 1)
        self.assertNotIn("secret-never-save", "".join(path.read_text() for path in (self.root / "cache").rglob("*.json")))

    def test_success_cache_is_reused_even_when_keys_become_unavailable(self):
        opener = Mock(return_value=FakeHTTP({"total": 1, "items": [blog()]}))
        first = self.collect(opener)
        with patch.dict(os.environ, {}, clear=True):
            second = self.collect(opener, client_id="", client_secret="")
        self.assertEqual(opener.call_count, 2)
        self.assertEqual(first["documents"], second["documents"])
        self.assertTrue(all(report["status"] == "cached" for report in second["queries"]))

    def test_missing_credentials_are_unavailable_with_no_requests(self):
        opener = Mock()
        with patch.dict(os.environ, {}, clear=True):
            result = self.collect(opener, client_id="", client_secret="")
        opener.assert_not_called()
        self.assertEqual(len(result["errors"]), 2)
        self.assertTrue(all(row["status"] == "unavailable" for row in result["queries"]))

    def test_failure_records_are_preserved_without_automatic_same_day_retry(self):
        opener = Mock(side_effect=HTTPError("https://example.org/secret-never-save", 401, "secret-never-save", {}, None))
        first = self.collect(opener)
        self.assertTrue(all(row["status"] == "failed" for row in first["queries"]))
        self.assertNotIn("secret-never-save", json.dumps(first))
        opener.side_effect = None
        opener.return_value = FakeHTTP({"total": 0, "items": []})
        second = self.collect(opener)
        self.assertEqual(opener.call_count, 2)
        self.assertTrue(all(row["status"] == "failed" for row in second["queries"]))
        self.assertEqual(second["errors"], first["errors"])
        self.assertEqual(second["batch_status"], "partial")
        self.assertTrue(second["batch_reused"])

    def test_network_failure_and_malformed_response_are_safe(self):
        for index, failure in enumerate((URLError("secret-never-save"), ValueError("secret-never-save"))):
            opener = Mock(side_effect=failure)
            with patch.object(corpus, "now_kst", return_value=NOW):
                result = corpus.collect_fresh("cafe-dessert", DAY,
                    {"client_id": "test-client", "client_secret": "secret-never-save", "urlopen": opener, "max_queries": 2},
                    self.root / "case-{}".format(index))
            self.assertNotIn("secret-never-save", json.dumps(result))
            self.assertEqual(len(result["errors"]), 2)
            self.assertEqual(opener.call_count, 2)

    def test_daily_budget_and_legacy_api_are_explicit(self):
        opener = Mock(return_value=FakeHTTP({"total": 0, "items": []}))
        result = self.collect(opener, max_queries=None, mode="daily", naver_api="legacy")
        self.assertEqual(len(result["queries"]), 4)
        self.assertEqual(opener.call_count, 4)
        self.assertTrue(all(urlsplit(call[0][0].full_url).hostname == "openapi.naver.com" for call in opener.call_args_list))

    def test_zero_budget_skips_and_different_limits_reuse_the_daily_batch(self):
        opener = Mock(return_value=FakeHTTP({"total": 0, "items": []}))
        result = self.collect(opener, max_queries=0)
        self.assertEqual(result["queries"], [])
        opener.assert_not_called()
        self.collect(opener, per_query_limit=10)
        self.collect(opener, per_query_limit=20)
        self.assertEqual(opener.call_count, 2)


    def test_same_day_query_mode_api_and_budget_changes_do_not_recollect(self):
        opener = Mock(return_value=FakeHTTP({"total": 1, "items": [blog()]}))
        first = self.collect(opener, per_query_limit=10)
        second = self.collect(opener, queries=["완전히 바뀐 검색어"], mode="daily", naver_api="legacy",
                              max_queries=16, per_query_limit=100)
        self.assertEqual(opener.call_count, 2)
        self.assertEqual(first["documents"], second["documents"])
        self.assertEqual([row["query"] for row in first["queries"]],
                         [row["query"] for row in second["queries"]])
        self.assertTrue(second["batch_reused"])

    def test_daily_batch_separates_publication_from_actual_collection_date(self):
        opener = Mock(return_value=FakeHTTP({"total": 1, "items": [blog()]}))
        result = self.collect(opener)
        document = result["documents"][0]
        self.assertEqual(document["published_at"], "2026-09-03")
        self.assertEqual(document["collected_date"], DAY.isoformat())
        self.assertEqual(document["collected_at"], NOW.isoformat())
        manifest = json.loads(Path(result["manifest_path"]).read_text())
        batch = json.loads(Path(result["manifest_path"]).with_name("daily_batch.json").read_text())
        self.assertEqual(manifest["document_count"], 1)
        self.assertEqual(manifest["completed_requests"], 2)
        self.assertEqual(batch["documents"], result["documents"])
        self.assertEqual(batch["collection_date"], DAY.isoformat())

    def test_next_day_appends_batch_without_overwriting_old_raw_documents(self):
        opener = Mock(return_value=FakeHTTP({"total": 1, "items": [blog(description="처음 수집한 원문")]}))
        first = self.collect(opener)
        first_directory = Path(first["manifest_path"]).parent
        original_files = {path: path.read_bytes() for path in first_directory.glob("*.json")}
        opener.return_value = FakeHTTP({"total": 2, "items": [
            blog(description="같은 URL의 다음 날 검색 결과"), blog("bob", postDate="20260908")]})
        options = {"client_id": "test-client", "client_secret": "secret-never-save", "urlopen": opener,
                   "max_queries": 2, "mode": "daily"}
        with patch.object(corpus, "now_kst", return_value=NOW+timedelta(days=1)):
            second = corpus.collect_fresh("cafe-dessert", DAY+timedelta(days=1), options, self.root / "cache")
            third = corpus.collect_fresh("cafe-dessert", DAY+timedelta(days=1), options, self.root / "cache")
        self.assertEqual(opener.call_count, 4)
        self.assertFalse(second["batch_reused"])
        self.assertTrue(third["batch_reused"])
        self.assertEqual(len(second["documents"]), 2)
        self.assertNotEqual(first["manifest_path"], second["manifest_path"])
        for path, original in original_files.items():
            self.assertEqual(path.read_bytes(), original)
        merged = corpus.merge_documents(first["documents"]+second["documents"])
        self.assertEqual(len(merged), 2)
        alice = next(doc for doc in merged if doc["publisher_id"] == "naver-blog:alice")
        self.assertIn("처음 수집한 원문", alice["text"])
        self.assertEqual(alice["collected_at"], NOW.isoformat())

    def test_missing_credentials_first_attempt_also_reserves_daily_batch(self):
        opener = Mock(return_value=FakeHTTP({"total": 1, "items": [blog()]}))
        with patch.dict(os.environ, {}, clear=True):
            first = self.collect(opener, client_id="", client_secret="")
        second = self.collect(opener)
        opener.assert_not_called()
        self.assertEqual(first["errors"], second["errors"])
        self.assertTrue(second["batch_reused"])

    def test_partial_success_and_failure_reuse_success_and_keep_failure(self):
        opener = Mock(side_effect=[FakeHTTP({"total": 1, "items": [blog()]}), URLError("offline")])
        first = self.collect(opener)
        second = self.collect(opener)
        self.assertEqual(opener.call_count, 2)
        self.assertEqual(first["documents"], second["documents"])
        self.assertEqual(len(second["documents"]), 1)
        self.assertEqual([row["status"] for row in second["queries"]], ["cached", "failed"])
        self.assertEqual(second["batch_status"], "partial")

    def test_interrupted_batch_reuses_partial_data_without_retrying_reserved_requests(self):
        opener = Mock(side_effect=[FakeHTTP({"total": 1, "items": [blog()]}), KeyboardInterrupt()])
        with self.assertRaises(KeyboardInterrupt):
            self.collect(opener)
        result = self.collect(opener)
        self.assertEqual(opener.call_count, 2)
        self.assertEqual(len(result["documents"]), 1)
        self.assertEqual(result["batch_status"], "partial")
        self.assertEqual(result["errors"][0]["error_kind"], "interrupted_daily_batch")

    def test_existing_query_caches_are_promoted_without_changed_config_requests(self):
        relative = "cache/2026-09-07/cafe-dessert/"
        success = self.save(relative+"blog_old.json", {"status": "ok", "query": "기존 검색어", "source": "blog",
                         "collected_at": NOW.isoformat(), "response": {"total": 1, "items": [blog()]}})
        self.save(relative+"blog_old.failure.json", {"status": "failed", "query": "기존 검색어", "source": "blog"})
        failure = self.save(relative+"news_failed.failure.json", {"status": "failed", "query": "뉴스 검색어", "source": "news",
                          "error_kind": "authentication_rejected", "http_status": 401, "reason": "인증 거절"})
        original_success, original_failure = success.read_bytes(), failure.read_bytes()
        opener = Mock()
        result = self.collect(opener, queries=["변경된 검색어"], per_query_limit=50, max_queries=16)
        opener.assert_not_called()
        self.assertEqual(len(result["documents"]), 1)
        self.assertEqual(len(result["queries"]), 2)
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(result["errors"][0]["http_status"], 401)
        self.assertEqual(success.read_bytes(), original_success)
        self.assertEqual(failure.read_bytes(), original_failure)
        manifest = json.loads(Path(result["manifest_path"]).read_text())
        self.assertTrue(manifest["imported_legacy_cache"])
        self.assertEqual(len(manifest["request_files"]), 3)

    def test_concurrent_calls_share_one_daily_batch(self):
        opener = Mock(return_value=FakeHTTP({"total": 1, "items": [blog()]}))
        with patch.object(corpus, "now_kst", return_value=NOW):
            options = {"client_id": "test-client", "client_secret": "secret-never-save", "urlopen": opener,
                       "max_queries": 2}
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(corpus.collect_fresh, "cafe-dessert", DAY, options,
                                       self.root / "cache") for _ in range(2)]
                results = [future.result() for future in futures]
        self.assertEqual(opener.call_count, 2)
        self.assertEqual(results[0]["documents"], results[1]["documents"])
        self.assertEqual(sum(result["batch_reused"] for result in results), 1)

    def test_corrupt_batch_is_not_silently_recollected(self):
        opener = Mock(return_value=FakeHTTP({"total": 1, "items": [blog()]}))
        first = self.collect(opener)
        Path(first["manifest_path"]).with_name("daily_batch.json").write_text("invalid")
        second = self.collect(opener)
        self.assertEqual(opener.call_count, 2)
        self.assertEqual(second["documents"], [])
        self.assertEqual(second["batch_status"], "partial")
        self.assertTrue(second["errors"])


if __name__ == "__main__":
    unittest.main()
