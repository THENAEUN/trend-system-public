import copy
from datetime import date, datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from server.trend_pipeline.market_research import (PaidStages, ResearchBudgetError, grounded_reviews,
    quality_report, select_documents, merge_candidates, run_market_research, prioritize_candidates,
    saved_documents, web_documents, digest, VERSION, previous_for_contract, judge_documents,
    replay_market_research, VALIDATION_VERSION, _replay_row)
from server.trend_pipeline.storage import read_json, write_json, latest_path, KST
from server.trend_pipeline import research_provider

DAY = date(2026, 9, 7)


def doc(index=0, age=0):
    return {"id": "doc" + str(index), "url": "https://blog.naver.com/author%d/100" % index,
            "title": "말차 라떼 구매 후기 %s" % index, "text": "말차 라떼를 사려고 방문했고 많은 손님들이 기다리고 있었다.",
            "published_at": (DAY - timedelta(days=age)).isoformat(), "date_source": "naver_postdate",
            "publisher_id": "naver-blog:author%d" % index, "publisher": "author%d" % index,
            "provenance": "naver_search_archive", "source_files": ["raw/fixture.json"], "source_type": "consumer",
            "is_promotional": None, "content_scope": "search_snippet"}


def review(ids=("doc0",), assessment="current"):
    return {"name": "말차 라떼", "aliases": [], "summary": "최근 방문과 판매 사례를 확인했습니다.",
            "current_assessment": assessment, "evidence": [{"document_id": item,
              "supporting_excerpt": "말차 라떼를 사려고 방문했고 많은 손님들이 기다리고 있었다.",
              "signal_types": ["consumer", "adoption"], "polarity": "positive", "is_promotional": False} for item in ids]}


class GroundingTests(unittest.TestCase):
    def test_dates_and_identities_come_from_collector_not_model(self):
        result, _ = grounded_reviews([review()], [{"name": "말차 라떼"}], [doc()], DAY)
        source = result[0]["evidence"][0]
        self.assertTrue(source["verified"])
        self.assertEqual(source["published_at"], DAY.isoformat())
        self.assertEqual(source["publisher_id"], "naver-blog:author0")
        self.assertEqual(source["source_files"], ["raw/fixture.json"])
        self.assertEqual(source["content_scope"], "search_snippet")
        self.assertEqual(result[0]["review_assessment"], "current")
        self.assertEqual(result[0]["review_assessed_at"], DAY.isoformat())

    def test_fabricated_source_id_or_paraphrase_never_becomes_proof(self):
        forged = review(("unknown",))
        other = review()
        other["evidence"][0]["supporting_excerpt"] = "전국 판매량이 세 배 증가했다는 가짜 인용"
        for value in [forged, other]:
            output, _ = grounded_reviews([value], [{"name": "말차 라떼"}], [doc()], DAY)
            self.assertEqual(output[0]["evidence"], [])

    def test_unsupported_date_and_unknown_provenance_stay_unverified(self):
        for changes in [{"date_source": ""}, {"published_at": "2026-09-08"}, {"provenance": "model_prose"}]:
            row = dict(doc(), **changes)
            result, _ = grounded_reviews([review()], [{"name": "말차 라떼"}], [row], DAY)
            self.assertFalse(result[0]["evidence"][0]["verified"])

    def test_insufficient_judgment_does_not_launder_positive_mentions(self):
        output, _ = grounded_reviews([review(assessment="insufficient")], [{"name": "말차 라떼"}], [doc()], DAY)
        self.assertEqual(output[0]["evidence"][0]["polarity"], "neutral")

    def test_provider_ad_disclosure_cannot_be_overridden_by_model(self):
        output, _ = grounded_reviews([review()], [{"name": "말차 라떼"}], [dict(doc(), is_promotional=True)], DAY)
        self.assertTrue(output[0]["evidence"][0]["is_promotional"])

    def test_explicit_alias_merges_but_related_terms_remain_distinct(self):
        rows = merge_candidates([{"name": "말차 라떼", "aliases": ["말차라떼"]}, {"name": "말차라떼"}, {"name": "말차 쿠키"}])
        self.assertEqual(len(rows), 2)

    def test_followup_review_replaces_assessment_and_cannot_restore_rejected_aliases(self):
        first = {"name": "말차 라떼", "aliases": ["모든 음료"], "review_assessment": "insufficient",
                 "review_assessed_at": DAY.isoformat(), "summary": "자료 부족"}
        followup = {"name": "말차 라떼", "aliases": ["말차라떼"], "aliases_reviewed": True,
                    "review_assessment": "current", "review_assessed_at": DAY.isoformat(), "summary": "추가 확인"}
        reference = {"name": "말차 라떼", "aliases": ["모든 음료"], "evidence": [{"url": "https://source.example/a"}]}
        row = merge_candidates([first, followup, reference])[0]
        self.assertEqual(row["review_assessment"], "current")
        self.assertEqual(row["summary"], "추가 확인")
        self.assertEqual(row["aliases"], ["말차라떼"])
        self.assertTrue(row["aliases_reviewed"])

    def test_grounding_removes_old_broad_alias_and_unrelated_alias_only_document(self):
        previous = {"name": "말차 라떼", "aliases": ["모든 음료"]}
        unrelated = dict(doc(), title="모든 음료 후기", text="모든 음료를 사려고 방문했고 많은 손님들이 기다리고 있었다.")
        judgment = review()
        judgment["evidence"][0]["supporting_excerpt"] = unrelated["text"]
        result, _ = grounded_reviews([judgment], [previous], [unrelated], DAY)
        self.assertEqual(result[0]["aliases"], [])
        self.assertTrue(result[0]["aliases_reviewed"])
        self.assertEqual(result[0]["evidence"], [])

    def test_source_selection_prefers_current_and_diverse_authors(self):
        docs = [dict(doc(i), publisher_id="same") for i in range(10)] + [doc(20), doc(21), doc(30, 90)]
        selected = select_documents(docs, DAY, 4)
        self.assertEqual(len({d["publisher_id"] for d in selected}), 3)
        self.assertTrue(all(d["published_at"] == DAY.isoformat() for d in selected))

    def test_judge_sampling_preserves_real_eight_and_fifteen_day_history(self):
        docs = [doc(i) for i in range(20)] + [dict(doc(30, 8), source_type="news"),
                                             dict(doc(31, 15), source_type="merchant")]
        selected = judge_documents([{"name": "말차 라떼"}], docs, DAY)
        self.assertEqual(len(selected), 12)
        self.assertIn("doc30", {d["id"] for d in selected})
        self.assertIn("doc31", {d["id"] for d in selected})
        self.assertEqual({d["source_type"] for d in selected}, {"consumer", "news", "merchant"})
        self.assertEqual(len({d["publisher_id"] for d in selected}), 12)
        self.assertEqual(selected, judge_documents([{"name": "말차 라떼"}], list(reversed(docs)), DAY))
        # Real dated material, rather than repeated same-day mentions, now
        # reaches semantic review and can establish actual persistence.
        grounded, _ = grounded_reviews([review(tuple(d["id"] for d in selected))], [{"name": "말차 라떼"}], selected, DAY)
        from server.trend_pipeline.lifecycle import evaluate_industry
        record = evaluate_industry("cafe-dessert", DAY, grounded, [])[0]
        self.assertEqual(record["metrics"]["evidence_span_days"], 15)
        self.assertEqual(record["status"], "trend")

    def test_judge_sampling_does_not_invent_time_diversity_or_exceed_author_limit(self):
        repeated = [dict(doc(i, i), publisher_id="same-author") for i in range(20)]
        selected = judge_documents([{"name": "말차 라떼"}], repeated, DAY)
        self.assertEqual(len(selected), 3)
        same_day = [doc(i) for i in range(20)]
        selected = judge_documents([{"name": "말차 라떼"}], same_day, DAY)
        self.assertEqual(len(selected), 12)
        self.assertEqual({d["published_at"] for d in selected}, {DAY.isoformat()})

    def test_judge_sampling_prioritizes_current_material_and_excludes_future(self):
        docs = [doc(i) for i in range(12)] + [dict(doc(30, 60), source_type="official"), doc(31, -1)]
        selected = judge_documents([{"name": "말차 라떼"}], docs, DAY)
        self.assertTrue(all(d["published_at"] == DAY.isoformat() for d in selected))

    def test_daily_selection_rotates_oldest_reviews_and_reserves_new_discovery(self):
        previous = [{"name": "기존 메뉴 " + str(i), "status": "candidate",
                     "metrics": {"last_successful_evaluation_at": "2026-09-07" if i < 10 else "2026-08-01"}}
                    for i in range(14)]
        previous[0]["status"] = "trend"
        candidates = previous + [{"name": "새 메뉴 " + str(i)} for i in range(6)]
        selected = prioritize_candidates(candidates, previous, [], DAY, 12, "daily")
        names = {row["name"] for row in selected}
        self.assertIn("기존 메뉴 0", names)
        self.assertTrue(all("기존 메뉴 " + str(i) in names for i in range(10, 14)))
        self.assertEqual(sum(name.startswith("새 메뉴") for name in names), 4)

    def test_empty_completed_response_is_still_insufficient_research(self):
        result = quality_report([], DAY, [], [], set(), [], [])
        self.assertEqual(result["status"], "insufficient")
        self.assertGreater(len(result["reasons"]), 0)


class StageBudgetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)

    def test_successful_stage_cache_does_not_spend_twice(self):
        stages = PaidStages(self.path, DAY, {"model": "fixture"}, 1)
        provider = Mock(return_value={"reviews": [], "usage": {"input_tokens": 10}})
        first = stages.call("cafe-dessert", "judge", {"docs": [1]}, provider)
        second = stages.call("cafe-dessert", "judge", {"docs": [1]}, provider)
        self.assertEqual(first, second)
        self.assertEqual(provider.call_count, 1)

    def test_failed_attempt_and_legacy_calls_consume_same_daily_limit(self):
        write_json(self.path / "runs" / (DAY.isoformat() + ".json"), {"attempts": [{"industry": "legacy"}]})
        stages = PaidStages(self.path, DAY, {}, 2)
        with self.assertRaises(TimeoutError):
            stages.call("cafe-dessert", "discover", {}, Mock(side_effect=TimeoutError))
        provider = Mock()
        with self.assertRaises(ResearchBudgetError):
            stages.call("restaurant", "discover", {}, provider)
        provider.assert_not_called()
        self.assertEqual(len(read_json(stages.path)["attempts"]), 2)

    def test_reserved_industry_budget_does_not_block_a_cached_stage(self):
        stages = PaidStages(self.path, DAY, {"model": "fixture"}, 4)
        provider = Mock(return_value={})
        stages.call("cafe-dessert", "targeted_web", [], provider, reserve_after=1)
        stages.request_ceiling = 1
        stages.call("cafe-dessert", "targeted_web", [], provider, reserve_after=1)
        provider.assert_called_once()
        with self.assertRaises(ResearchBudgetError):
            stages.call("restaurant", "targeted_web", [], provider, reserve_after=1)

    def test_cache_changes_when_actual_documents_or_model_change(self):
        stages = PaidStages(self.path, DAY, {"model": "one"}, 5)
        provider = Mock(return_value={})
        stages.call("cafe-dessert", "judge", ["first"], provider)
        stages.call("cafe-dessert", "judge", ["changed"], provider)
        stages.config["model"] = "two"
        stages.call("cafe-dessert", "judge", ["changed"], provider)
        self.assertEqual(provider.call_count, 3)

    def test_cache_ignores_lifecycle_history_and_unsubmitted_document_metadata(self):
        stages = PaidStages(self.path, DAY, {"model": "fixture"}, 2)
        provider = Mock(return_value={"reviews": []})
        payload = {"candidates": [{"name": "말차 라떼", "summary": "관찰", "aliases": []}], "documents": [doc()]}
        stages.call("cafe-dessert", "judge", payload, provider)
        changed = copy.deepcopy(payload)
        changed["candidates"][0].update(history=[{"date": "2026-09-07"}], status="trend", evidence=[{"url": "https://some.example/x"}])
        changed["documents"][0].update(collected_at="changed", source_files=["new/cache/file"])
        stages.call("cafe-dessert", "judge", changed, provider)
        self.assertEqual(provider.call_count, 1)
        changed["candidates"][0]["summary"] = "실제로 다른 판단 입력"
        stages.call("cafe-dessert", "judge", changed, provider)
        self.assertEqual(provider.call_count, 2)

    def test_schema_version_and_effective_output_limits_invalidate_cache(self):
        stages = PaidStages(self.path, DAY, {"model": "fixture", "max_output_tokens": 6000}, 4)
        provider = Mock(return_value={"reviews": []})
        stages.call("cafe-dessert", "judge", {"documents": [], "candidates": []}, provider)
        stages.config["max_output_tokens"] = 9000
        stages.call("cafe-dessert", "judge", {"documents": [], "candidates": []}, provider)
        with patch.object(research_provider, "SCHEMA_VERSION", "new-semantic-contract"):
            stages.call("cafe-dessert", "judge", {"documents": [], "candidates": []}, provider)
        self.assertEqual(provider.call_count, 3)

    def test_review_model_and_reasoning_are_part_of_judge_cache_contract(self):
        stages = PaidStages(self.path, DAY, {"model": "gpt-5.4-mini", "review_model": "gpt-5.4",
                                          "review_reasoning_effort": "medium"}, 4)
        provider = Mock(return_value={"reviews": []})
        payload = {"candidates": [], "documents": []}
        stages.call("cafe-dessert", "judge", payload, provider)
        stages.config["review_reasoning_effort"] = "low"
        stages.call("cafe-dessert", "judge", payload, provider)
        stages.config["review_model"] = "gpt-5.4-mini"
        stages.call("cafe-dessert", "judge", payload, provider)
        self.assertEqual(provider.call_count, 3)

    def test_output_contract_changes_cache_without_invalidating_semantic_snapshot_contract(self):
        stages = PaidStages(self.path, DAY, {"model": "fixture"}, 3)
        provider = Mock(return_value={"reviews": []})
        payload = {"candidates": [], "documents": []}
        schema_version = research_provider.SCHEMA_VERSION
        with patch.object(research_provider, "OUTPUT_CONTRACT", "old-output", create=True):
            stages.call("cafe-dessert", "judge", payload, provider)
        with patch.object(research_provider, "OUTPUT_CONTRACT", "four-topic-output", create=True):
            stages.call("cafe-dessert", "judge", payload, provider)
            stages.call("cafe-dessert", "judge", payload, provider)
        self.assertEqual(provider.call_count, 2)
        self.assertEqual(research_provider.SCHEMA_VERSION, schema_version)

    def test_failed_stage_retains_only_safe_reason_token_usage_and_response_id(self):
        stages = PaidStages(self.path, DAY, {"model": "fixture"}, 2)
        error = research_provider.ProviderError("완료되지 않은 안전한 응답")
        secret = "never-write-this-secret"
        error.safe_metadata = {"incomplete_reason": "max_output_tokens", "response_id": "resp_0123456789abcdef",
                               "usage": {"input_tokens": 1200, "output_tokens": 8000, "total_tokens": 9200,
                                         "input_tokens_details": {"cached_tokens": 512, "secret": secret},
                                         "output_tokens_details": {"reasoning_tokens": 7998}, "untrusted": secret},
                               "message": secret, "output": secret}
        provider = Mock(side_effect=error)
        with self.assertRaises(research_provider.ProviderError):
            stages.call("cafe-dessert", "judge", {"candidates": [], "documents": []}, provider)
        provider.assert_called_once()
        attempt = read_json(stages.path)["attempts"][0]
        self.assertEqual(attempt["status"], "failed")
        self.assertEqual(attempt["safe_metadata"]["incomplete_reason"], "max_output_tokens")
        self.assertEqual(attempt["usage"]["output_tokens_details"], {"reasoning_tokens": 7998})
        self.assertEqual(attempt["safe_metadata"]["response_id"], "resp_0123456789abcdef")
        self.assertNotIn(secret, stages.path.read_text())

    def test_failed_stage_rejects_malformed_diagnostic_fields_and_boolean_token_counts(self):
        stages = PaidStages(self.path, DAY, {"model": "fixture"}, 1)
        error = research_provider.ProviderError("안전한 오류")
        error.safe_metadata = {"incomplete_reason": "private-secret", "response_id": "resp_private-secret",
                               "usage": {"input_tokens": True, "output_tokens": -1,
                                         "output_tokens_details": {"reasoning_tokens": "private-secret"}}}
        with self.assertRaises(research_provider.ProviderError):
            stages.call("cafe-dessert", "judge", {"candidates": [], "documents": []}, Mock(side_effect=error))
        attempt = read_json(stages.path)["attempts"][0]
        self.assertEqual(attempt["safe_metadata"], {"incomplete_reason": "unknown", "usage": {}})
        self.assertNotIn("private-secret", stages.path.read_text())

    def test_five_topic_judge_input_is_rejected_before_reserving_a_paid_attempt(self):
        stages = PaidStages(self.path, DAY, {"model": "fixture"}, 1)
        provider = Mock()
        payload = {"candidates": [{"name": "후보 " + str(i)} for i in range(5)], "documents": [doc()]}
        with patch.object(research_provider, "MAX_REVIEW_CANDIDATES", 4):
            with self.assertRaises(research_provider.ProviderError):
                stages.call("cafe-dessert", "judge", payload, provider)
        provider.assert_not_called()
        self.assertEqual(stages.ledger["attempts"], [])

    def test_old_fingerprint_cache_cannot_cross_provider_contract_change(self):
        stages = PaidStages(self.path, DAY, {"model": "fixture"}, 2)
        payload = {"documents": [], "candidates": []}
        old_key = digest({"version": VERSION, "industry": "cafe-dessert", "stage": "judge", "day": DAY.isoformat(),
                          "model": "fixture", "payload": payload})
        write_json(self.path / "stages" / old_key[:2] / (old_key + ".json"),
                   {"schema_version": "obsolete-contract", "reviews": []})
        provider = Mock(return_value={"reviews": []})
        stages.call("cafe-dessert", "judge", payload, provider)
        provider.assert_called_once()

    def test_grounded_current_evidence_can_promote_on_initial_research(self):
        from server.trend_pipeline.lifecycle import evaluate_industry
        docs = [doc(i, i * 4) for i in range(3)]
        rows, _ = grounded_reviews([review(tuple(d["id"] for d in docs))], [{"name": "말차 라떼"}], docs, DAY)
        records = evaluate_industry("cafe-dessert", DAY, rows, [])
        self.assertEqual(records[0]["status"], "trend")


class CoordinatorIntegrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        clock = patch("server.trend_pipeline.market_research.now_kst", return_value=datetime(2026, 9, 7, 8, tzinfo=KST))
        clock.start()
        self.addCleanup(clock.stop)

    def run_research(self, **options):
        args = {"day": DAY, "data_dir": self.path, "industries": ["cafe-dessert"],
                "config": {"api_key": "mocked-never-sent", "model": "fixture"}, "max_requests": 8}
        args.update(options)
        return run_market_research(**args)

    @staticmethod
    def corpus():
        return [doc(i, i * 4) for i in range(3)] + [dict(doc(i), title="다른 시장 조사 자료 " + str(i),
                                                               text="서로 다른 주제의 시장 자료다.") for i in range(3, 43)]

    @staticmethod
    def judge(industry, day, candidates, documents, config):
        return {"reviews": [review(tuple(d["id"] for d in documents))], "usage": {"input_tokens": 10}}

    def test_removed_keyword_is_preserved_but_not_reviewed_or_redisplayed(self):
        from server.trend_pipeline.storage import market_payload
        hidden = {"id": "removed", "name": "말차 라떼", "industry": "cafe-dessert",
                  "status": "trend", "aliases": [], "evidence": []}
        write_json(latest_path(self.path, "cafe-dessert"), {"records": [hidden]})
        write_json(self.path / "preferences" / "visibility.json", {"excluded": [
            {"industry": "cafe-dessert", "id": "removed", "names": ["말차 라떼"]}]})
        found = {"candidates": [{"name": "말차라떼", "aliases": [], "summary": "다시 발굴됨"}]}
        with patch("server.trend_pipeline.corpus.load_corpus", return_value=self.corpus()), \
                patch("server.trend_pipeline.corpus.collect_fresh", return_value={"documents": [], "queries": [{"status": "ok"}], "errors": []}), \
                patch.object(research_provider, "discover", return_value=found), \
                patch.object(research_provider, "judge") as judge, \
                patch.object(research_provider, "deep_research") as deep:
            self.run_research(max_requests=2)
        judge.assert_not_called()
        deep.assert_not_called()
        state = read_json(latest_path(self.path, "cafe-dessert"))
        self.assertEqual([r["id"] for r in state["records"]], ["removed"])
        payload = market_payload("cafe-dessert", self.path, datetime(2026, 9, 7, 8, tzinfo=KST))
        self.assertEqual(payload["items"], [])
        self.assertEqual(payload["trends"], [])
        self.assertEqual(payload["hidden_count"], 1)

    def test_full_bootstrap_tracks_trend_preserves_backlog_and_reassesses_without_spending_twice(self):
        from server.trend_pipeline.lifecycle import evaluate_industry
        legacy = evaluate_industry("cafe-dessert", DAY, [{"name": "자료 없는 이전 항목"}], [], collection_ok=False)
        write_json(latest_path(self.path, "cafe-dessert"), {"records": legacy})
        found = {"candidates": [{"name": "말차 라떼", "aliases": [], "summary": "실제 소비 관찰"}], "usage": {}}
        collected = {"documents": [], "queries": [{"status": "ok"}], "errors": []}
        with patch("server.trend_pipeline.corpus.load_corpus", return_value=self.corpus()), \
                patch("server.trend_pipeline.corpus.collect_fresh", return_value=collected), \
                patch.object(research_provider, "discover", return_value=found) as discover, \
                patch.object(research_provider, "judge", side_effect=self.judge) as judge, \
                patch.object(research_provider, "deep_research") as deep:
            first = self.run_research(max_requests=2)
            state = read_json(latest_path(self.path, "cafe-dessert"))
            self.assertTrue(state["baseline_completed"])
            self.assertEqual(state["quality"]["status"], "insufficient")
            self.assertEqual(state["quality"]["successful_queries"], 1)
            self.assertEqual(state["quality"]["baseline_status"], "sufficient")
            self.assertEqual(first["industries"]["cafe-dessert"]["trends"], 1)
            self.assertEqual(len(state["records"]), 2)
            second = self.run_research(max_requests=2, config={"model": "fixture", "reassess": True})
            self.assertEqual(second["requests_used"], 2)
            self.assertEqual(second["cache_hits"], 2)
            self.assertEqual(read_json(latest_path(self.path, "cafe-dessert"))["research_mode"], "daily")
            discover.assert_called_once()
            judge.assert_called_once()
            self.assertEqual(judge.call_args[0][-1]["model"], "gpt-5.4")
            self.assertEqual(judge.call_args[0][-1]["reasoning_effort"], "medium")
            self.assertEqual(state["run"]["review_model"], "gpt-5.4")
            deep.assert_not_called()

    def test_stale_corpus_uses_blind_fallback_and_persists_web_passages(self):
        evidence = [{"url": "https://publisher%d.example/article" % i, "title": "말차 라떼 방문 소비",
                     "excerpt": doc()["text"], "published_at": (DAY - timedelta(days=i * 4)).isoformat(),
                     "publisher": "독립 출처 " + str(i), "verified": True, "claim_verified": True,
                     "date_verified": True, "publication_date_source": "page_visible_publication_date",
                     "signal_type": "consumer", "signal_types": ["consumer", "adoption"],
                     "polarity": "positive", "is_promotional": False} for i in range(3)]
        found = {"candidates": [{"name": "말차 라떼", "aliases": [], "summary": "자료에서 발견", "evidence": evidence}]}
        verifier = Mock()
        verifier.verify_candidates.return_value = found["candidates"]
        with patch("server.trend_pipeline.corpus.load_corpus", return_value=[doc(i, 60) for i in range(40)]), \
                patch("server.trend_pipeline.corpus.collect_fresh", return_value={"documents": [], "queries": [{"status": "failed"}], "errors": ["collection_failed"]}), \
                patch.object(research_provider, "discover") as discover, \
                patch.object(research_provider, "deep_research", return_value=found) as deep, \
                patch.object(research_provider, "judge", side_effect=self.judge), \
                patch("server.trend_pipeline.evidence.EvidenceVerifier", return_value=verifier):
            self.run_research()
        discover.assert_not_called()
        self.assertEqual(deep.call_args_list[0][0][2], [])
        persisted = saved_documents(self.path, "cafe-dessert", DAY)
        web = [d for d in persisted if d.get("provenance") == "page_fetch"]
        self.assertEqual(len(web), 3)
        self.assertTrue(all(d["content_scope"] == "page_excerpt" for d in web))
        self.assertTrue(all(d["date_source"] == "page_visible_publication_date" for d in web))
        self.assertEqual(len(saved_documents(self.path, "cafe-dessert", DAY + timedelta(days=1))), len(persisted))

    def test_undated_verified_passage_is_kept_but_never_laundered_into_dated_proof(self):
        checked = [{"name": "말차 라떼", "evidence": [{"url": "https://publisher.example/article", "title": "말차 라떼 소비",
                   "excerpt": doc()["text"], "published_at": "", "claim_verified": True, "date_verified": False,
                   "verified": False, "is_promotional": False}]}]
        web = web_documents(checked)
        self.assertEqual(len(web), 1)
        grounded, _ = grounded_reviews([review((web[0]["id"],))], [{"name": "말차 라떼"}], web, DAY)
        self.assertFalse(grounded[0]["evidence"][0]["verified"])
        self.assertFalse(grounded[0]["evidence"][0]["date_verified"])

    def test_new_semantic_contract_rechecks_old_positive_proof_without_erasing_attribution(self):
        old = {"name": "말차 라떼", "status": "trend", "metrics": {"qualification_streak": 4},
               "evidence": [{"url": "https://publisher.example/article", "verified": True,
                             "verification_scope": "collector_document", "claim_verified": True, "date_verified": True}]}
        state = {"provider_schema_version": "old", "records": [old]}
        records, changed = previous_for_contract(state, "new", DAY)
        self.assertEqual(changed, 1)
        self.assertEqual(records[0]["status"], "candidate")
        self.assertFalse(records[0]["evidence"][0]["verified"])
        self.assertTrue(records[0]["evidence"][0]["claim_verified"])
        self.assertTrue(records[0]["evidence"][0]["date_verified"])
        self.assertEqual(records[0]["metrics"]["qualification_streak"], 0)
        self.assertTrue(old["evidence"][0]["verified"])
        same, changed = previous_for_contract(state, "old", DAY)
        self.assertEqual(changed, 0)
        self.assertEqual(same[0]["status"], "trend")

    def test_budget_exhaustion_keeps_unchecked_reference_without_expiring_old_topic(self):
        from server.trend_pipeline.lifecycle import evaluate_industry
        old = evaluate_industry("cafe-dessert", DAY - timedelta(days=100), [{"name": "말차 라떼"}], [], collection_ok=False)
        write_json(latest_path(self.path, "cafe-dessert"), {"records": old})
        evidence = {"url": "https://publisher.example/article", "title": "말차 라떼 소비", "excerpt": doc()["text"],
                    "published_at": "", "verified": False, "claim_verified": False, "date_verified": False,
                    "verification_error": "source_unavailable", "is_promotional": False}
        found = {"candidates": [{"name": "말차 라떼", "aliases": [], "summary": "검증 대기", "evidence": [evidence]}]}
        verifier = Mock()
        verifier.verify_candidates.return_value = found["candidates"]
        with patch("server.trend_pipeline.corpus.load_corpus", return_value=[]), \
                patch("server.trend_pipeline.corpus.collect_fresh", return_value={"documents": [], "queries": [], "errors": []}), \
                patch.object(research_provider, "deep_research", return_value=found), \
                patch.object(research_provider, "judge") as judge, \
                patch("server.trend_pipeline.evidence.EvidenceVerifier", return_value=verifier):
            result = self.run_research(max_requests=1)
        judge.assert_not_called()
        state = read_json(latest_path(self.path, "cafe-dessert"))
        record = state["records"][0]
        self.assertEqual(record["status"], "candidate")
        self.assertFalse(record["metrics"]["targeted_review_completed"])
        self.assertEqual(record["evidence"][0]["url"], evidence["url"])
        self.assertFalse(record["evidence"][0]["verified"])
        self.assertEqual(result["requests_used"], 1)

    def test_default_budget_leaves_every_industry_discovery_and_review_opportunity(self):
        industries = ["cafe-dessert", "restaurant", "accommodation", "experience", "festival"]
        topics = [{"name": "메뉴" + str(i), "aliases": [], "summary": "실제 표본 확인 대기"} for i in range(16)]
        text = " ".join(c["name"] for c in topics) + " 메뉴를 방문하여 확인했다."
        documents = [dict(doc(i), title="구체적 시장 자료", text=text) for i in range(43)]
        def judge(industry, day, candidates, documents, config):
            return {"reviews": [dict(c, current_assessment="insufficient", evidence=[]) for c in candidates]}
        def deep(industry, day, candidates, config):
            return {"candidates": [dict(c, evidence=[]) for c in candidates]}
        with patch("server.trend_pipeline.corpus.load_corpus", return_value=documents), \
                patch("server.trend_pipeline.corpus.collect_fresh", return_value={"documents": [], "queries": [{"status": "ok"}], "errors": []}), \
                patch.object(research_provider, "discover", return_value={"candidates": topics}) as discover, \
                patch.object(research_provider, "judge", side_effect=judge) as judged, \
                patch.object(research_provider, "deep_research", side_effect=deep):
            result = self.run_research(industries=industries, max_requests=24)
        self.assertEqual(result["requests_used"], 24)
        self.assertEqual({call[0][0] for call in discover.call_args_list}, set(industries))
        self.assertEqual({call[0][0] for call in judged.call_args_list}, set(industries))
        self.assertTrue(all(len(call[0][2]) <= 4 for call in judged.call_args_list))
        ledger = read_json(self.path / "runs" / (DAY.isoformat() + ".json"))
        self.assertEqual(sum(a["industry"] == "festival" for a in ledger["attempts"]), 4)
        self.assertTrue(all(a["status"] == "success" for a in ledger["attempts"]))
        for industry in industries:
            state = read_json(latest_path(self.path, industry))
            self.assertEqual(state["collection_status"], "partial")
            self.assertGreater(state["quality"]["reviewed_count"], 0)


class ReplayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        clock = patch("server.trend_pipeline.market_research.now_kst", return_value=datetime(2026, 9, 7, 10, tzinfo=KST))
        clock.start()
        self.addCleanup(clock.stop)
        self.documents = [doc(i, age) for i, age in enumerate((0, 8, 15))]
        self.documents[0]["title"] = "말차 라떼를 사려고 방문했고 많은 손님들이 기다리고 있었다...."
        self.documents[0]["text"] = self.documents[0]["title"] + ". 메뉴 소개글을 확인했다."
        self.documents[1]["text"] += " ※ 위 링크는 제휴 링크입니다."
        self.documents[1]["is_promotional"] = False
        sources = []
        for i, document in enumerate(self.documents):
            sources.append({"url": document["url"], "title": document["title"],
                            "excerpt": document["title"] + "." if i == 0 else doc()["text"],
                            "published_at": document["published_at"], "publisher": document["publisher"],
                            "publisher_id": document["publisher_id"], "document_id": document["id"],
                            "signal_type": "consumer", "signal_types": ["consumer", "adoption"], "polarity": "positive",
                            "is_promotional": False, "verified": True, "claim_verified": True, "date_verified": True,
                            "verification_scope": "collector_document", "provenance": document["provenance"],
                            "date_source": document["date_source"], "content_scope": "search_snippet",
                            "semantic_version": research_provider.SCHEMA_VERSION})
        self.assessed = {"name": "말차 라떼", "aliases": [], "aliases_reviewed": True, "summary": "이전 시장 판정",
                         "review_assessment": "current", "review_assessed_at": DAY.isoformat(), "evidence": sources}
        from server.trend_pipeline.lifecycle import evaluate_industry
        records = evaluate_industry("cafe-dessert", DAY, [self.assessed], [])
        self.assertEqual(records[0]["status"], "trend")
        self.errors = [{"source": "news", "status": "failed", "reason": "saved-query-error"}]
        self.queries = [{"status": "ok"}, {"status": "cached"}, {"status": "failed"}]
        self.quality = quality_report(self.documents, DAY, [self.assessed], records, {"말차라떼"}, self.queries, self.errors)
        self.assessment_path = self.path / "assessments" / DAY.isoformat() / "cafe-dessert.json"
        self.corpus_path = self.path / "corpus" / DAY.isoformat() / "cafe-dessert.json"
        self.history_path = self.path / "history" / DAY.isoformat() / "cafe-dessert.json"
        self.ledger_path = self.path / "runs" / (DAY.isoformat() + ".json")
        write_json(self.assessment_path, {"version": VERSION, "candidates": [{"name": "말차 라떼", "aliases": []}],
                                         "assessed": [self.assessed], "reviewed_names": ["말차라떼"], "quality": self.quality})
        write_json(self.corpus_path, {"analysis_date": DAY.isoformat(), "documents": self.documents, "queries": self.queries})
        snapshot = {"analysis_date": DAY.isoformat(), "engine_version": VERSION,
                    "provider_schema_version": research_provider.SCHEMA_VERSION, "records": records,
                    "quality": self.quality, "collection_status": "partial", "baseline_completed": False,
                    "run": {"model": "fixture", "error": "saved-query-error", "requests_this_industry": 3}}
        write_json(self.history_path, snapshot)
        write_json(latest_path(self.path, "cafe-dessert"), snapshot)
        write_json(self.ledger_path, {"attempts": [{"industry": "cafe-dessert", "status": "success"}] * 3})

    def replay(self, industries=None):
        with patch.object(PaidStages, "call", side_effect=AssertionError("No paid calls in replay")), \
                patch.object(research_provider, "judge", side_effect=AssertionError("No semantic calls in replay")), \
                patch("server.trend_pipeline.corpus.collect_fresh", side_effect=AssertionError("No collection in replay")), \
                patch("server.trend_pipeline.evidence.EvidenceVerifier", side_effect=AssertionError("No fetch in replay")), \
                patch("socket.socket", side_effect=AssertionError("No network in replay")):
            return replay_market_research(DAY, self.path, industries or ["cafe-dessert"])

    def test_replay_corrects_title_and_affiliate_proof_without_paid_or_network_calls(self):
        ledger = self.ledger_path.read_bytes()
        result = self.replay()
        state = read_json(latest_path(self.path, "cafe-dessert"))
        self.assertEqual(result["requests_this_run"], 0)
        self.assertEqual(result["requests_used"], 3)
        self.assertEqual(self.ledger_path.read_bytes(), ledger)
        record = state["records"][0]
        self.assertEqual(record["status"], "candidate")
        self.assertIn("근거 검증을 정정", record["reason"])
        sources = {source["document_id"]: source for source in record["evidence"]}
        self.assertFalse(sources["doc0"]["verified"])
        self.assertTrue(sources["doc1"]["is_promotional"])
        self.assertTrue(sources["doc2"]["verified"])
        self.assertEqual(sources["doc2"]["validation_version"], VALIDATION_VERSION)
        self.assertEqual(state["provider_schema_version"], research_provider.SCHEMA_VERSION)
        self.assertEqual(read_json(self.assessment_path)["reviewed_names"], ["말차라떼"])
        self.assertEqual(read_json(self.corpus_path)["queries"], self.queries)
        self.assertEqual(state["quality"]["errors"], self.errors)
        for field in ("document_count", "recent_document_count", "reviewed_count", "tracked_count", "query_count", "successful_queries"):
            self.assertEqual(state["quality"][field], self.quality[field])
        self.assertEqual(state["run"]["error"], "saved-query-error")
        repeated = self.replay()
        self.assertEqual(repeated["requests_this_run"], 0)
        self.assertEqual(read_json(latest_path(self.path, "cafe-dessert"))["records"][0]["status"], "candidate")
        self.assertEqual(self.ledger_path.read_bytes(), ledger)

    def test_replay_requires_exact_saved_inputs_before_any_industry_write(self):
        before = self.history_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "restaurant"):
            self.replay(["cafe-dessert", "restaurant"])
        self.assertEqual(self.history_path.read_bytes(), before)
        corpus = read_json(self.corpus_path)
        corpus["analysis_date"] = "2026-09-06"
        write_json(self.corpus_path, corpus)
        with self.assertRaisesRegex(ValueError, "날짜"):
            self.replay()
        self.assertEqual(self.history_path.read_bytes(), before)

    def test_replay_never_grants_missing_old_or_explicitly_pending_semantic_approval(self):
        # Every quote/date is valid; rejection must come from semantic approval,
        # independently of title-only, promotional or attribution filters.
        documents = [doc(i, age) for i, age in enumerate((0, 8, 15))]
        row = copy.deepcopy(self.assessed)
        for i, source in enumerate(row["evidence"]):
            source.update(title=documents[i]["title"], excerpt=documents[i]["text"],
                          verified=False, claim_verified=True, date_verified=True,
                          verification_error="semantic_contract_review_pending")
        row["evidence"][0].pop("semantic_version")
        row["evidence"][1]["semantic_version"] = "old-semantic-contract"
        # A current version does not override an explicit quarantine marker.
        row["evidence"][2]["semantic_version"] = research_provider.SCHEMA_VERSION
        with patch("server.trend_pipeline.market_research.grounded_reviews", side_effect=AssertionError("No semantic reapproval")):
            corrected, changes = _replay_row(row, documents, DAY, research_provider.SCHEMA_VERSION)
        self.assertEqual(changes, 0)
        self.assertTrue(all(source["verified"] is False for source in corrected["evidence"]))
        self.assertTrue(all(source["claim_verified"] is True and source["date_verified"] is True for source in corrected["evidence"]))
        self.assertNotIn("semantic_version", corrected["evidence"][0])
        self.assertEqual(corrected["evidence"][1]["semantic_version"], "old-semantic-contract")
        self.assertEqual(corrected["aliases"], row["aliases"])

    def test_replay_cannot_borrow_approval_from_an_identical_current_source(self):
        document = doc(2, 15)
        current = copy.deepcopy(self.assessed["evidence"][2])
        legacy = dict(current, verified=False, verification_error="semantic_contract_review_pending")
        legacy.pop("semantic_version")
        row = dict(self.assessed, evidence=[current, legacy])
        corrected, _ = _replay_row(row, [document], DAY, research_provider.SCHEMA_VERSION)
        self.assertTrue(corrected["evidence"][0]["verified"])
        self.assertFalse(corrected["evidence"][1]["verified"])
        self.assertNotIn("semantic_version", corrected["evidence"][1])

    def test_full_replay_cannot_increase_confirmed_sources_from_legacy_pending_evidence(self):
        documents = [doc(i, age) for i, age in enumerate((0, 8, 15))]
        sources = copy.deepcopy(self.assessed["evidence"])
        for i, source in enumerate(sources):
            source.update(title=documents[i]["title"], excerpt=documents[i]["text"], is_promotional=False)
            if i < 2:
                source.update(verified=False, claim_verified=True, date_verified=True,
                              verification_error="semantic_contract_review_pending")
                source.pop("semantic_version")
        snapshot = read_json(self.history_path)
        snapshot["records"][0].update(status="candidate", stage="watch", evidence=sources)
        write_json(self.history_path, snapshot)
        write_json(latest_path(self.path, "cafe-dessert"), snapshot)
        assessment = read_json(self.assessment_path)
        assessment["assessed"][0]["evidence"] = [sources[2]]
        write_json(self.assessment_path, assessment)
        corpus = read_json(self.corpus_path)
        corpus["documents"] = documents
        write_json(self.corpus_path, corpus)
        result = self.replay()
        record = read_json(latest_path(self.path, "cafe-dessert"))["records"][0]
        self.assertEqual(record["status"], "candidate")
        self.assertEqual(sum(source["verified"] is True for source in record["evidence"]), 1)
        self.assertEqual(result["industries"]["cafe-dessert"]["verified_sources"], 1)
        for source in record["evidence"]:
            if source["document_id"] in {"doc0", "doc1"}:
                self.assertNotIn("semantic_version", source)
                self.assertTrue(source["claim_verified"])
                self.assertTrue(source["date_verified"])


if __name__ == "__main__":
    unittest.main()
