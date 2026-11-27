"""Research stage contracts; all API responses are mocked and incur no cost."""
import copy
import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from server.trend_pipeline import research_provider as provider


DAY = "2026-09-07"
INDUSTRY = "cafe-dessert"
SECRET = "secret-test-api-key"


def document(identity="doc-1", text="우베 라떼를 판매하는 서로 다른 카페가 늘었고 소비자 주문도 이어지고 있다."):
    return {"id": identity, "url": "https://news.example.org/" + identity,
            "title": "실제 메뉴 구매 현황", "text": text, "published_at": "2026-09-04",
            "publisher_id": "publisher-1", "source_type": "news"}


def candidate():
    return {"name": "우베 라떼", "aliases": ["우베라떼"], "summary": "현재 도입과 주문 확인"}


def discovery():
    return {"candidates": [dict(candidate(), document_ids=["doc-1"])]}


def evidence(url="https://news.example.org/doc-1"):
    return {"url": url, "title": "실제 메뉴 구매 현황", "published_at": "2026-09-04",
            "publisher": "매체", "signal_type": "adoption", "signal_types": ["adoption", "consumer"],
            "polarity": "positive", "is_promotional": False,
            "excerpt": "소비자 주문도 이어지고 있다.", "origin_url": ""}


def research():
    return {"candidates": [dict(candidate(), evidence=[evidence()])]}


def review():
    return {"reviews": [dict(candidate(), current_assessment="current", evidence=[{
        "document_id": "doc-1", "supporting_excerpt": "소비자 주문도 이어지고 있다.",
        "signal_types": ["consumer"], "polarity": "positive", "is_promotional": False,
        "reason": "원문에 실제 주문 행동이 명시되어 있다."}])]}


def response(payload, search=False, sources=None):
    output = []
    if search:
        output.append({"type": "web_search_call", "status": "completed", "action": {
            "type": "search", "queries": ["우베 라떼 주문 2026 9월"],
            "sources": [{"type": "url", "url": "https://news.example.org/doc-1", "title": "도구 원 제목"}]
            if sources is None else sources}})
    output.append({"type": "message", "content": [{"type": "output_text", "annotations": [],
                                                        "text": json.dumps(payload, ensure_ascii=False)}]})
    return {"status": "completed", "id": "resp_research_test", "model": "test-model",
            "usage": {"input_tokens": 300, "output_tokens": 200}, "output": output}


class FakeHTTP:
    def __init__(self, payload):
        self.data = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, count):
        return self.data[:count]


class ResearchProviderTests(unittest.TestCase):
    def call(self, stage, payload, candidates=None, documents=None, config=None, sources=None):
        options = {"api_key": SECRET}
        options.update(config or {})
        args = [INDUSTRY, DAY]
        if stage != "discover":
            args.append([candidate()] if candidates is None else candidates)
        if stage != "deep_research":
            args.append([document()] if documents is None else documents)
        args.append(options)
        output = response(payload, search=stage == "deep_research", sources=sources)
        with patch.object(provider, "urlopen", return_value=FakeHTTP(output)) as request:
            result = getattr(provider, stage)(*args)
        request.assert_called_once()
        body = json.loads(request.call_args[0][0].data)
        return result, body

    def test_discovery_is_blind_corpus_extraction_with_no_web_cost(self):
        result, body = self.call("discover", discovery())
        self.assertEqual(result["candidates"][0]["document_ids"], ["doc-1"])
        self.assertNotIn("tools", body)
        self.assertNotIn("max_tool_calls", body)
        self.assertEqual(result["usage"]["web_search_calls"], 0)
        self.assertEqual(result["sources"], [])
        self.assertIn("기존 후보 목록이나 사전 지식", body["input"])
        self.assertNotIn(SECRET, json.dumps(body))
        self.assertEqual(body["model"], "gpt-5.4-mini")
        self.assertFalse(body["store"])

    def test_discovery_rejects_invented_source_ids_and_absent_names(self):
        payload = discovery()
        payload["candidates"][0]["document_ids"] = ["invented"]
        result, _ = self.call("discover", payload)
        self.assertEqual(result["candidates"], [])
        payload = discovery()
        result, _ = self.call("discover", payload, documents=[document(text="카페의 인테리어 전략을 소개한다.")])
        self.assertEqual(result["candidates"], [])

    def test_targeted_search_is_bounded_and_preserves_typed_sources_and_actions(self):
        result, body = self.call("deep_research", research(), config={"max_tool_calls": 900, "max_output_tokens": 999999})
        self.assertEqual(body["max_tool_calls"], 8)
        self.assertEqual(body["max_output_tokens"], 6000)
        self.assertEqual(body["include"], ["web_search_call.action.sources"])
        self.assertTrue(body["text"]["format"]["strict"])
        self.assertEqual(result["sources"][0]["title"], "도구 원 제목")
        self.assertEqual(result["search_actions"][0]["queries"], ["우베 라떼 주문 2026 9월"])
        self.assertEqual(result["usage"], {"input_tokens": 300, "output_tokens": 200, "web_search_calls": 1})
        item = result["candidates"][0]["evidence"][0]
        self.assertTrue(item["verified"])
        self.assertFalse(item["claim_verified"])
        self.assertFalse(item["date_verified"])
        self.assertEqual(item["signal_types"], ["adoption", "consumer"])
        # The concept need not occur in this short quote: fetched full text is
        # independently reviewed later and source presence proves no claim.
        self.assertNotIn("우베", item["excerpt"])

    def test_blind_web_fallback_accepts_empty_targets_and_up_to_eight_concepts(self):
        result, body = self.call("deep_research", research(), candidates=[])
        self.assertEqual(result["candidates"][0]["name"], "우베 라떼")
        self.assertIn("기존 후보 목록 없이", body["input"])
        self.assertEqual(body["text"]["format"]["schema"]["properties"]["candidates"]["maxItems"], 8)

    def test_search_never_promotes_model_written_urls_to_provenance(self):
        payload = research()
        payload["candidates"][0]["evidence"].append(evidence("https://invented.example.org/page"))
        result, _ = self.call("deep_research", payload)
        self.assertEqual(len(result["sources"]), 1)
        unknown = result["candidates"][0]["evidence"][1]
        self.assertFalse(unknown["verified"])
        self.assertEqual(unknown["verification_scope"], "unverified")

    def test_completed_empty_search_can_be_reported_as_insufficient_coverage(self):
        result, _ = self.call("deep_research", {"candidates": []}, sources=[])
        self.assertEqual(result["sources"], [])
        self.assertEqual(result["usage"]["web_search_calls"], 1)

    def test_unknown_and_future_dates_stay_unknown_without_dropping_source(self):
        for day in ["", "2026-09-08", "2026-02-31", "September 2026"]:
            payload = research()
            payload["candidates"][0]["evidence"][0]["published_at"] = day
            with self.subTest(day=day):
                result, _ = self.call("deep_research", payload)
                self.assertEqual(result["candidates"][0]["evidence"][0]["published_at"], "")

    def test_judge_uses_only_provided_docs_and_literal_quotes_without_web_tools(self):
        result, body = self.call("judge", review())
        self.assertNotIn("tools", body)
        self.assertNotIn("include", body)
        self.assertEqual(result["reviews"][0]["current_assessment"], "current")
        item = result["reviews"][0]["evidence"][0]
        self.assertEqual(item["document_id"], "doc-1")
        self.assertNotIn("url", item)
        self.assertNotIn("published_at", item)
        self.assertIn("이미 널리 소비되는 유행도 current", body["input"])
        self.assertIn("현재의 구체적인 채택·수요", body["input"])
        self.assertEqual(result["rejected_evidence_count"], 0)

    def test_judge_honors_review_model_and_medium_effort_without_changing_discovery_default(self):
        _, body = self.call("judge", review(), config={"model": "gpt-5.4", "reasoning_effort": "medium"})
        self.assertEqual(body["model"], "gpt-5.4")
        self.assertEqual(body["reasoning"], {"effort": "medium"})
        self.assertNotIn("tools", body)
        _, discovery_body = self.call("discover", discovery())
        self.assertEqual(discovery_body["model"], "gpt-5.4-mini")
        self.assertEqual(discovery_body["reasoning"], {"effort": "low"})

    def test_judge_output_contract_bounds_topics_evidence_and_explanations(self):
        result, body = self.call("judge", review())
        schema = body["text"]["format"]["schema"]["properties"]["reviews"]
        self.assertEqual(schema["maxItems"], 4)
        fields = schema["items"]["properties"]
        self.assertEqual(fields["summary"]["maxLength"], 350)
        self.assertEqual(fields["evidence"]["maxItems"], 4)
        self.assertEqual(fields["evidence"]["items"]["properties"]["reason"]["maxLength"], 100)
        self.assertEqual(result["output_contract"], provider.OUTPUT_CONTRACT)
        with patch.object(provider, "urlopen") as request:
            with self.assertRaises(provider.ProviderError):
                provider.judge(INDUSTRY, DAY, [candidate()] * 5, [document()], {"api_key": SECRET})
            request.assert_not_called()

    def test_unsupported_reasoning_effort_is_rejected_before_any_paid_request(self):
        for value in ("high", "", None, 1, ["medium"]):
            with self.subTest(value=value), patch.object(provider, "urlopen") as request:
                with self.assertRaises(provider.ProviderError):
                    provider.judge(INDUSTRY, DAY, [candidate()], [document()],
                                   {"api_key": SECRET, "reasoning_effort": value})
                request.assert_not_called()

    def test_judge_filters_hallucinated_ids_paraphrases_and_disjoint_quotes(self):
        for identity, quote in [("invented", "소비자 주문도 이어지고 있다."),
                                ("doc-1", "소비자 주문량이 급증했다."),
                                ("doc-1", "우베 라떼를 판매하는 … 소비자 주문도 이어지고 있다.")]:
            payload = review()
            payload["reviews"][0]["evidence"][0].update(document_id=identity, supporting_excerpt=quote)
            with self.subTest(identity=identity, quote=quote):
                result, _ = self.call("judge", payload)
                self.assertEqual(result["reviews"][0]["evidence"], [])
                self.assertEqual(result["reviews"][0]["current_assessment"], "insufficient")
                self.assertEqual(result["rejected_evidence_count"], 1)

    def test_judge_keeps_negative_evidence_and_deduplicates_document(self):
        payload = review()
        item = payload["reviews"][0]["evidence"][0]
        item.update(supporting_excerpt="수요 감소로 판매를 중단했다.", polarity="negative")
        payload["reviews"][0]["evidence"].append(copy.deepcopy(item))
        result, _ = self.call("judge", payload, documents=[document(text="우베 라떼의 수요 감소로 판매를 중단했다.")])
        self.assertEqual(len(result["reviews"][0]["evidence"]), 1)
        self.assertEqual(result["reviews"][0]["evidence"][0]["polarity"], "negative")

    def test_publisher_and_uncertain_promotion_are_present_in_review_context(self):
        doc = dict(document(), publisher="한결한의원 블로그", is_promotional=None,
                   content_scope="search_snippet", provenance="naver_search_archive")
        _, body = self.call("judge", review(), documents=[doc])
        supplied = json.loads(body["input"].split("후보와 원문(JSON):\n", 1)[1])["documents"][0]
        self.assertEqual(supplied["publisher"], "한결한의원 블로그")
        self.assertIsNone(supplied["is_promotional"])
        self.assertEqual(supplied["content_scope"], "search_snippet")

    def test_positive_behavior_claim_cannot_be_supported_only_by_headline(self):
        doc = document(text="우베 라떼 인기. 카페가 새 매장의 실내 공간과 간판을 소개했다.")
        doc["title"] = "우베 라떼 인기"
        payload = review()
        payload["reviews"][0]["evidence"][0]["supporting_excerpt"] = "우베 라떼 인기"
        result, _ = self.call("judge", payload, documents=[doc])
        self.assertEqual(result["reviews"][0]["evidence"], [])
        self.assertEqual(result["reviews"][0]["current_assessment"], "insufficient")

    def test_headline_trailing_dots_and_body_repetition_do_not_supply_behavior(self):
        for title, text, quote in [
            ("과일 산도 디저트 카페 방문 ....", "과일 산도 디저트 카페 방문 ..... ※ 위 링크는 제휴 링크입니다.",
             "과일 산도 디저트 카페 방문 ....."),
            ("새 라떼 내돈내산 후기…", "새 라떼 내돈내산 후기… 새 라떼 내돈내산 후기... 자세한 내용은 아래와 같습니다.",
             "새 라떼 내돈내산 후기..."),
        ]:
            with self.subTest(title=title):
                doc = dict(document(text=text), title=title)
                self.assertTrue(provider.is_title_only_excerpt(doc, quote))
                payload = review()
                payload["reviews"][0]["evidence"][0]["supporting_excerpt"] = quote
                result, _ = self.call("judge", payload, documents=[doc])
                self.assertEqual(result["reviews"][0]["evidence"], [])

    def test_actual_body_action_after_headline_is_retained(self):
        title = "우베 라떼 구매 후기"
        quote = "저는 카페에서 우베 라떼를 주문해서 마셨습니다."
        doc = dict(document(text=title + ". " + quote), title=title)
        self.assertFalse(provider.is_title_only_excerpt(doc, quote))
        payload = review()
        payload["reviews"][0]["evidence"][0]["supporting_excerpt"] = quote
        result, _ = self.call("judge", payload, documents=[doc])
        self.assertEqual(len(result["reviews"][0]["evidence"]), 1)

    def test_source_marked_promotional_cannot_be_laundered_as_organic(self):
        result, _ = self.call("judge", review(), documents=[dict(document(), is_promotional=True)])
        self.assertTrue(result["reviews"][0]["evidence"][0]["is_promotional"])

    def test_semantic_rejection_and_emerging_assessment_are_preserved(self):
        payload = review()
        payload["reviews"][0]["current_assessment"] = "emerging"
        result, _ = self.call("judge", payload)
        self.assertEqual(result["reviews"][0]["current_assessment"], "emerging")
        self.assertEqual(result["reviews"][0]["evidence"][0]["polarity"], "positive")
        payload["reviews"][0].update(current_assessment="not_trend", evidence=[])
        result, _ = self.call("judge", payload)
        self.assertEqual(result["reviews"][0]["current_assessment"], "not_trend")

    def test_judged_aliases_require_literal_source_and_can_remove_old_bad_alias(self):
        doc = document(text="보랏빛 라떼는 우베라떼의 다른 표현이다. 소비자 주문도 이어지고 있다.")
        payload = review()
        payload["reviews"][0]["aliases"] = ["우베라떼", "보랏빛 라떼", "존재하지않는메뉴"]
        target = dict(candidate(), aliases=["관련없는 디저트"])
        result, _ = self.call("judge", payload, candidates=[target], documents=[doc])
        self.assertEqual(result["reviews"][0]["aliases"], ["우베라떼", "보랏빛 라떼"])

    def test_alias_match_retains_input_identity_and_unrequested_topics_are_ignored(self):
        payload = review()
        payload["reviews"][0]["name"] = "우베라떼"
        result, _ = self.call("judge", payload)
        self.assertEqual(result["reviews"][0]["name"], "우베 라떼")
        payload["reviews"][0]["name"] = "상관없는 메뉴"
        result, _ = self.call("judge", payload)
        self.assertEqual(result["reviews"], [])

    def test_document_input_is_bounded_and_quotes_cannot_refer_to_unsubmitted_tail(self):
        docs = [document("doc-{}".format(i), text="가" * 4000) for i in range(120)]
        result, body = self.call("discover", {"candidates": []}, documents=docs)
        corpus = json.loads(body["input"].split("자료(JSON):\n", 1)[1])
        self.assertLessEqual(len(corpus), provider.MAX_DOCUMENTS)
        self.assertLessEqual(sum(len(row["text"]) for row in corpus), provider.MAX_DOCUMENT_CHARACTERS)
        self.assertTrue(all(len(row["text"]) <= 900 for row in corpus))
        result, _ = self.call("judge", review(), documents=[document(text="가" * 901 + "소비자 주문도 이어지고 있다.")])
        self.assertEqual(result["reviews"][0]["evidence"], [])

    def test_invalid_requests_do_not_spend_and_invalid_types_fail_safely(self):
        with patch.object(provider, "urlopen") as request:
            with self.assertRaises(provider.ProviderError):
                provider.deep_research(INDUSTRY, DAY, [candidate()] * 4, {"api_key": SECRET})
            with self.assertRaises(provider.ProviderError):
                provider.discover(INDUSTRY, DAY, [], {"api_key": SECRET})
            request.assert_not_called()
        payload = review()
        payload["reviews"][0]["evidence"][0]["is_promotional"] = "false"
        with self.assertRaises(provider.ProviderError):
            self.call("judge", payload)

    def test_http_error_reports_only_status_and_allowlisted_code_without_retry(self):
        for code in ["model_not_found", SECRET]:
            error = HTTPError("https://" + SECRET, 400, SECRET, {}, io.BytesIO(json.dumps({
                "error": {"code": code, "message": SECRET}}).encode()))
            with patch.object(provider, "urlopen", side_effect=error) as request:
                with self.assertRaises(provider.ProviderError) as caught:
                    provider.discover(INDUSTRY, DAY, [document()], {"api_key": SECRET})
                self.assertIn("HTTP 400", str(caught.exception))
                self.assertNotIn(SECRET, str(caught.exception))
                if code == "model_not_found":
                    self.assertIn(code, str(caught.exception))
                request.assert_called_once()
        with patch.object(provider, "urlopen", side_effect=URLError(SECRET)) as request:
            with self.assertRaises(provider.ProviderError) as caught:
                provider.discover(INDUSTRY, DAY, [document()], {"api_key": SECRET})
            self.assertNotIn(SECRET, str(caught.exception))
            request.assert_called_once()

    def test_incomplete_response_is_never_accepted(self):
        output = response(discovery())
        output["status"] = "incomplete"
        with patch.object(provider, "urlopen", return_value=FakeHTTP(output)):
            with self.assertRaises(provider.ProviderError):
                provider.discover(INDUSTRY, DAY, [document()], {"api_key": SECRET})

    def test_incomplete_response_exposes_only_allowlisted_reason_usage_and_identifier(self):
        output = response(discovery())
        output.update(status="incomplete", id="resp_0123456789abcdef0123456789abcdef",
                      incomplete_details={"reason": "max_output_tokens", "message": SECRET},
                      usage={"input_tokens": 1200, "output_tokens": 6000, "total_tokens": 7200,
                             "input_tokens_details": {"cached_tokens": 300, "text": SECRET},
                             "output_tokens_details": {"reasoning_tokens": 5000, "text": SECRET},
                             "raw": SECRET}, output=[{"type": "message", "content": [{"type": "output_text", "text": SECRET}]}])
        with patch.object(provider, "urlopen", return_value=FakeHTTP(output)) as request:
            with self.assertRaises(provider.ProviderError) as caught:
                provider.discover(INDUSTRY, DAY, [document()], {"api_key": SECRET})
        metadata = caught.exception.safe_metadata
        self.assertEqual(metadata["incomplete_reason"], "max_output_tokens")
        self.assertEqual(metadata["response_id"], output["id"])
        self.assertEqual(metadata["usage"], {"input_tokens": 1200, "output_tokens": 6000, "total_tokens": 7200,
                                           "input_tokens_details": {"cached_tokens": 300},
                                           "output_tokens_details": {"reasoning_tokens": 5000}})
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertNotIn(SECRET, json.dumps(vars(caught.exception)))
        request.assert_called_once()

    def test_malformed_incomplete_diagnostics_cannot_echo_provider_text(self):
        for reason in (SECRET, {"secret": SECRET}, None):
            output = response(discovery())
            output.update(status="incomplete", id="resp_" + SECRET, incomplete_details={"reason": reason},
                          usage={"input_tokens": SECRET, "output_tokens": True, "total_tokens": -1,
                                 "input_tokens_details": {"cached_tokens": 2 ** 60},
                                 "output_tokens_details": SECRET})
            with self.subTest(reason=reason), patch.object(provider, "urlopen", return_value=FakeHTTP(output)):
                with self.assertRaises(provider.ProviderError) as caught:
                    provider.discover(INDUSTRY, DAY, [document()], {"api_key": SECRET})
            self.assertEqual(caught.exception.safe_metadata, {"incomplete_reason": "unknown", "usage": {}})
            self.assertNotIn(SECRET, str(caught.exception))

    def test_content_filter_is_reported_without_partial_generated_output(self):
        error = provider._incomplete_error({"incomplete_details": {"reason": "content_filter"},
                                            "output": [{"text": SECRET}]})
        self.assertEqual(error.safe_metadata["incomplete_reason"], "content_filter")
        self.assertNotIn(SECRET, json.dumps(vars(error)))

    def test_all_industry_scopes_are_explicit_in_each_stage(self):
        for industry, scope in provider.INDUSTRY_SCOPES.items():
            self.assertIn(scope, provider._base_prompt(industry, provider._analysis_day(DAY)))


if __name__ == "__main__":
    unittest.main()
