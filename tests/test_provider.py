"""Provider contract tests run entirely with mocked HTTP responses."""
import copy
import importlib.util
import json
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError


SPEC = importlib.util.spec_from_file_location(
    "trend_test_provider", Path(__file__).resolve().parents[1] / "server" / "trend_pipeline" / "provider.py"
)
provider = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(provider)


def evidence(url="https://news.example.org/story"):
    return {"url": url, "title": "확인 자료", "published_at": "2026-09-05",
            "publisher": "독립 매체", "signal_type": "consumer", "polarity": "positive", "is_promotional": False,
            "excerpt": "소비자가 방문 후 남긴 반응", "origin_url": ""}


def candidate(record_id="", name="우베 라떼"):
    return {"record_id": record_id, "name": name, "aliases": [],
            "summary": "여러 판매처에서 확인되며 소비자 수요 추가 확인이 필요하다.",
            "ends_at": "", "evidence": [evidence()]}


def response(candidates=None, checked_ids=None, sources=None):
    return {"id": "resp_test", "status": "completed",
            "usage": {"input_tokens": 100, "output_tokens": 60},
            "output": [
                {"type": "web_search_call", "status": "completed", "action": {
                    "type": "search", "sources": sources if sources is not None else [
                        {"type": "url", "url": "https://news.example.org/story", "title": "자료"}]}},
                {"type": "message", "content": [{"type": "output_text", "annotations": [], "text": json.dumps({
                    "candidates": [candidate()] if candidates is None else candidates,
                    "checked_ids": [] if checked_ids is None else checked_ids,
                }, ensure_ascii=False)}]},
            ]}


class FakeHTTP:
    def __init__(self, result):
        self.data = json.dumps(result, ensure_ascii=False).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, maximum):
        return self.data[:maximum]


class ProviderTests(unittest.TestCase):
    def run_collect(self, output, previous=None, config=None):
        options = {"api_key": "secret-test-key"}
        options.update(config or {})
        with patch.object(provider, "urlopen", return_value=FakeHTTP(output)) as request:
            result = provider.collect("cafe-dessert", "2026-09-07", previous or [], options)
        return result, request

    def test_bounded_request_ignores_legacy_model_environment(self):
        with patch.dict(provider.os.environ, {"OPENAI_DISCOVERY_MODEL": "legacy-expensive"}, clear=True):
            result, request = self.run_collect(response())
        request.assert_called_once()
        call_request = request.call_args[0][0]
        payload = json.loads(call_request.data)
        self.assertEqual(payload["model"], "gpt-5-mini")
        self.assertEqual(payload["max_tool_calls"], 4)
        self.assertEqual(payload["max_output_tokens"], 6000)
        self.assertEqual(request.call_args[1]["timeout"], 120)
        self.assertEqual(payload["include"], ["web_search_call.action.sources"])
        self.assertTrue(payload["text"]["format"]["strict"])
        self.assertNotIn("secret-test-key", payload["input"])
        self.assertEqual(result["usage"], {"input_tokens": 100, "output_tokens": 60, "web_search_calls": 1})

    def test_configuration_cannot_increase_hard_per_call_limits(self):
        _, request = self.run_collect(response(), config={"model": "gpt-5-mini", "max_tool_calls": 50, "max_output_tokens": 100000})
        payload = json.loads(request.call_args[0][0].data)
        self.assertEqual(payload["max_tool_calls"], 4)
        self.assertEqual(payload["max_output_tokens"], 6000)

    def test_model_written_urls_never_create_source_proof(self):
        row = candidate()
        row["evidence"].append(evidence("https://another.example.org/hallucination"))
        result, _ = self.run_collect(response(candidates=[row]))
        supported, unsupported = result["candidates"][0]["evidence"]
        self.assertTrue(supported["verified"])
        self.assertEqual(supported["verification_scope"], "tool_source_only")
        self.assertFalse(supported["claim_verified"])
        self.assertFalse(supported["date_verified"])
        self.assertFalse(unsupported["verified"])
        self.assertEqual(unsupported["verification_scope"], "unverified")

    def test_typed_citation_supported_without_recursive_url_scanning(self):
        output = response(sources=[])
        output["output"][1]["content"][0]["annotations"] = [{"type": "url_citation", "url": "https://news.example.org/story"}]
        result, _ = self.run_collect(output)
        self.assertTrue(result["candidates"][0]["evidence"][0]["verified"])
        output["output"][1]["content"][0]["annotations"][0]["type"] = "untrusted_data"
        with self.assertRaises(provider.ProviderError):
            self.run_collect(output)

    def test_completed_search_and_completed_response_required(self):
        for status in ["incomplete", "failed", None]:
            output = response()
            output["status"] = status
            with self.subTest(status=status), self.assertRaises(provider.ProviderError):
                self.run_collect(output)
        output = response()
        output["output"][0]["status"] = "failed"
        output["output"][1]["content"][0]["annotations"] = [{"type": "url_citation", "url": "https://news.example.org/story"}]
        with self.assertRaises(provider.ProviderError):
            self.run_collect(output)

    def test_absent_real_sources_rejected_even_with_generated_evidence(self):
        with self.assertRaises(provider.ProviderError):
            self.run_collect(response(sources=[]))

    def test_tracking_stripped_without_erasing_meaningful_query(self):
        row = candidate()
        row["evidence"] = [evidence("https://news.example.org/story?id=1&utm_source=chatgpt"),
                           evidence("https://news.example.org/story?id=2")]
        result, _ = self.run_collect(response(candidates=[row], sources=[{"url": "https://news.example.org/story?id=1"}]))
        supported, unsupported = result["candidates"][0]["evidence"]
        self.assertTrue(supported["verified"])
        self.assertFalse(unsupported["verified"])
        self.assertEqual(supported["url"], "https://news.example.org/story?id=1")

    def test_unsafe_urls_rejected(self):
        urls = ["http://localhost/x", "http://foo.local/x", "http://127.0.0.1/x", "http://127.1/x",
                "http://192.168.1.1/x", "http://10.0.0.2/x", "http://169.254.169.254/metadata",
                "http://[::1]/x", "https://user:password@public.example.org/x", "file:///etc/passwd",
                "javascript:alert(1)", "http://2130706433/x", "https://news.example.org/\nfoo"]
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(provider.canonical_url(url), "")

    def test_only_explicit_requested_ids_checked_and_renames_keep_identity(self):
        previous = [{"id": "known", "name": "우베 음료", "aliases": ["우베라떼"], "status": "trend"},
                    {"id": "omitted", "name": "말차 메뉴", "aliases": [], "status": "candidate"}]
        result, _ = self.run_collect(response(candidates=[candidate("known", "보라색 우베 메뉴")], checked_ids=["known", "imaginary"]), previous)
        self.assertEqual(result["checked_ids"], ["known"])
        item = result["candidates"][0]
        self.assertEqual(item["id"], "known")
        self.assertEqual(item["name"], "우베 음료")
        self.assertIn("우베라떼", item["aliases"])
        self.assertIn("보라색 우베 메뉴", item["aliases"])

    def test_negative_review_may_check_id_without_candidate(self):
        previous = [{"id": "known", "name": "이전 메뉴", "status": "trend"}]
        result, _ = self.run_collect(response(candidates=[], checked_ids=["known"]), previous)
        self.assertEqual(result["candidates"], [])
        self.assertEqual(result["checked_ids"], ["known"])

    def test_old_record_rotation_is_bounded_repeatable_and_excludes_archived(self):
        previous = [{"id": "row-{:03}".format(i), "status": "candidate", "name": str(i)} for i in range(30)]
        previous.append({"id": "archived", "status": "archived"})
        first = provider.select_previous(previous, "2026-09-07")
        self.assertEqual(first, provider.select_previous(list(reversed(previous)), "2026-09-07"))
        self.assertEqual(len(first), 12)
        self.assertNotEqual(first, provider.select_previous(previous, "2026-09-08"))
        self.assertNotIn("archived", [row["id"] for row in first])
        result, request = self.run_collect(response(candidates=[], checked_ids=["row-000"]), previous)
        submitted = json.loads(request.call_args[0][0].data)["input"]
        self.assertIn("기존 목록에 의존하지 않는 열린 웹 검색", submitted)
        requested = {row["id"] for row in first}
        self.assertEqual(result["checked_ids"], ["row-000"] if "row-000" in requested else [])

    def test_schema_type_errors_fail_safely(self):
        invalid_payloads = [
            {"candidates": {}, "checked_ids": []},
            {"candidates": [], "checked_ids": "known"},
            {"candidates": [], "checked_ids": [3]},
            {"candidates": [candidate()], "checked_ids": [], "extra": True},
        ]
        bad = candidate()
        bad["evidence"][0]["is_promotional"] = "false"
        invalid_payloads.append({"candidates": [bad], "checked_ids": []})
        for payload in invalid_payloads:
            output = response()
            output["output"][1]["content"][0]["text"] = json.dumps(payload)
            with self.subTest(payload=payload), self.assertRaises(provider.ProviderError):
                self.run_collect(output)

    def test_excerpt_dates_and_duplicate_sources_normalized(self):
        row = candidate()
        row["evidence"][0]["excerpt"] = "가" * 200
        row["evidence"][0]["published_at"] = "2026-09-08"
        row["evidence"].append(copy.deepcopy(row["evidence"][0]))
        row["ends_at"] = "2026-02-31"
        result, _ = self.run_collect(response(candidates=[row]))
        normalized = result["candidates"][0]
        self.assertEqual(len(normalized["evidence"]), 1)
        self.assertEqual(len(normalized["evidence"][0]["excerpt"]), 100)
        self.assertEqual(normalized["evidence"][0]["published_at"], "")
        self.assertEqual(normalized["ends_at"], "")

    def test_http_failures_do_not_retry_or_expose_secrets(self):
        failures = [URLError("secret-test-key"), HTTPError("https://secret-test-key", 401, "secret-test-key", {}, None)]
        for error in failures:
            with patch.object(provider, "urlopen", side_effect=error) as request:
                with self.assertRaises(provider.ProviderError) as caught:
                    provider.collect("festival", "2026-09-07", [], {"api_key": "secret-test-key"})
                self.assertNotIn("secret-test-key", str(caught.exception))
                request.assert_called_once()

    def test_missing_key_does_not_make_request(self):
        with patch.dict(provider.os.environ, {}, clear=True), patch.object(provider, "urlopen") as request:
            with self.assertRaises(provider.ProviderError):
                provider.collect("festival", "2026-09-07", [])
            request.assert_not_called()

    def test_polarity_is_required_strict_and_preserved_for_negative_evidence(self):
        row = candidate()
        row["evidence"][0]["polarity"] = "negative"
        row["evidence"][0]["excerpt"] = "우베 라떼 판매량이 급감해 카페들이 판매를 중단했다."
        result, request = self.run_collect(response(candidates=[row]))
        self.assertEqual(result["candidates"][0]["evidence"][0]["polarity"], "negative")
        self.assertEqual(result["schema_version"], "daily-market-v2")
        schema = json.loads(request.call_args[0][0].data)["text"]["format"]["schema"]
        candidate_schema = schema["properties"]["candidates"]["items"]
        evidence_schema = candidate_schema["properties"]["evidence"]["items"]
        self.assertIn("polarity", evidence_schema["required"])
        self.assertEqual(set(evidence_schema["properties"]["polarity"]["enum"]), {"positive", "negative", "neutral"})
        self.assertEqual(candidate_schema["properties"]["name"]["maxLength"], 30)
        for value in ["rising", True, None]:
            row["evidence"][0]["polarity"] = value
            with self.subTest(value=value), self.assertRaises(provider.ProviderError):
                self.run_collect(response(candidates=[row]))
        row["evidence"][0].pop("polarity")
        with self.assertRaises(provider.ProviderError):
            self.run_collect(response(candidates=[row]))

    def test_overlong_market_labels_are_skipped_without_truncating_into_names(self):
        overlong = candidate(name="카페 소비자의 경험 가치와 디지털 서비스를 모두 결합한 새로운 산업 전환 트렌드")
        result, _ = self.run_collect(response(candidates=[overlong, candidate()]))
        self.assertEqual([row["name"] for row in result["candidates"]], ["우베 라떼"])

    def test_new_discovery_cap_is_five_and_scope_is_specific_to_each_industry(self):
        with self.assertRaises(provider.ProviderError):
            self.run_collect(response(candidates=[candidate(name="메뉴 " + str(i)) for i in range(6)]))
        cafe_prompt = provider._prompt("cafe-dessert", provider._analysis_day("2026-09-07"), [])
        self.assertIn("실제 음료·디저트의 메뉴·재료·맛·식감·조합만 허용", cafe_prompt)
        self.assertIn("포토스팟·공간 가치", cafe_prompt)
        self.assertIn("최대 5개", cafe_prompt)
        self.assertIn("excerpt에는 name 또는 aliases", cafe_prompt)
        self.assertIn("연간 전망·업계 전략 보고서", cafe_prompt)
        self.assertIn("전환 가속", cafe_prompt)
        for industry in provider.INDUSTRIES:
            prompt = provider._prompt(industry, provider._analysis_day("2026-09-07"), [])
            self.assertIn(provider.INDUSTRY_SCOPES[industry], prompt)


if __name__ == "__main__":
    unittest.main()
