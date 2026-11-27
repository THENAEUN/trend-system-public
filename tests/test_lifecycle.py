import copy
from datetime import date, timedelta
import unittest

from server.trend_pipeline.lifecycle import canonical_url, evaluate_industry


TODAY = date(2026, 9, 7)


def evidence(index, days=0, signal=None, **overrides):
    item = {
        "url": f"https://outlet{index}.example/article/{index}",
        "title": f"Independent observation {index}",
        "published_at": (TODAY - timedelta(days=days)).isoformat(),
        "publisher": f"Publisher {index}",
        "signal_type": signal or ("consumer", "adoption", "demand")[index % 3],
        "is_promotional": False, "excerpt": "Observed real behavior", "verified": True,
    }
    item.update(overrides)
    return item


def discovery(items=None, name="소금빵", **overrides):
    item = {"name": name, "aliases": [], "summary": "관찰된 소비와 매장 도입", "evidence": items or []}
    item.update(overrides)
    return item


def evaluate(discoveries, previous=None, day=TODAY, collection_ok=True):
    return evaluate_industry("cafe", day, discoveries, previous or [], collection_ok)


class LifecycleTests(unittest.TestCase):
    def test_promotion_requires_persistence_and_same_day_replay_is_idempotent(self):
        incoming = [discovery([evidence(i) for i in range(3)])]
        first = evaluate(incoming)
        self.assertEqual(first[0]["status"], "candidate")
        self.assertEqual(first[0]["metrics"]["qualification_streak"], 1)
        self.assertEqual(evaluate(incoming, first), first)
        second = evaluate([], first, TODAY + timedelta(days=1))
        self.assertEqual(second[0]["status"], "trend")
        self.assertEqual(second[0]["stage"], "promoted")
        self.assertEqual(second[0]["metrics"]["qualification_streak"], 2)
        self.assertEqual(evaluate([], second, TODAY + timedelta(days=1)), second)
        self.assertEqual(len(second[0]["history"]), 2)

    def test_established_evidence_can_confirm_a_newly_discovered_trend(self):
        result = evaluate([discovery([evidence(0, 8), evidence(1, 3), evidence(2)])])[0]
        self.assertEqual(result["status"], "trend")
        self.assertEqual(result["metrics"]["evidence_span_days"], 8)

    def test_no_promotion_for_unverified_future_promotional_or_undated_sources(self):
        cases = [
            [evidence(i, 8, verified=False) for i in range(3)],
            [evidence(i, -1) for i in range(3)],
            [evidence(i, 8, is_promotional=True) for i in range(3)],
            [evidence(i, published_at=None) for i in range(3)],
            [evidence(i, 31) for i in range(3)],
        ]
        for items in cases:
            with self.subTest(items=items):
                result = evaluate([discovery(items)])[0]
                self.assertEqual(result["status"], "candidate")
                self.assertFalse(result["metrics"]["qualifies"])

    def test_media_attention_alone_is_not_demand_or_adoption(self):
        result = evaluate([discovery([evidence(i, i * 4, signal="media") for i in range(4)])])[0]
        self.assertEqual(result["status"], "candidate")
        self.assertEqual(result["metrics"]["independent_publisher_count"], 4)

    def test_tool_url_presence_does_not_verify_claims_or_publication_dates(self):
        items = [evidence(i, i * 4, verification_scope="tool_source_only",
                          claim_verified=False, date_verified=False) for i in range(3)]
        result = evaluate([discovery(items)])[0]
        self.assertEqual(result["status"], "candidate")
        self.assertEqual(result["metrics"]["recent_source_count"], 0)
        self.assertEqual(len(result["evidence"]), 3)
        for item in items:
            item.update(verification_scope="page_excerpt_and_date", claim_verified=True, date_verified=True, polarity="positive")
        checked = evaluate([discovery(items)], [result])[0]
        self.assertEqual(checked["status"], "trend")

    def test_offline_seeds_create_candidates_without_qualification(self):
        result = evaluate([discovery([evidence(i, i * 4) for i in range(3)])], collection_ok=False)[0]
        self.assertEqual(result["status"], "candidate")
        self.assertEqual(result["metrics"]["qualification_streak"], 0)
        self.assertEqual(result["metrics"]["last_qualified_at"], None)

    def test_verification_upgrade_replaces_the_unverified_date(self):
        unverified = [evidence(i, i * 4, verification_scope="tool_source_only",
                               claim_verified=False, date_verified=False) for i in range(3)]
        first = evaluate([discovery(unverified)])
        verified = [evidence(i, verification_scope="page_excerpt_and_date", polarity="positive",
                             claim_verified=True, date_verified=True) for i in range(3)]
        result = evaluate([discovery(verified)], first)[0]
        self.assertEqual(result["status"], "candidate")
        self.assertEqual(result["metrics"]["evidence_span_days"], 0)
        self.assertEqual({item["published_at"] for item in result["evidence"]}, {TODAY.isoformat()})

    def test_unverified_sources_remain_inspectable_without_qualifying(self):
        result = evaluate([discovery([evidence(0, verified=False, verification_error="page_unavailable",
                                               verified_at="2026-09-07")])])[0]
        self.assertEqual(result["metrics"]["recent_source_count"], 0)
        self.assertEqual(len(result["evidence"]), 1)
        self.assertFalse(result["evidence"][0]["verified"])
        self.assertEqual(result["evidence"][0]["verification_error"], "page_unavailable")
        self.assertEqual(result["evidence"][0]["verified_at"], "2026-09-07")

    def test_unverified_syndicated_copy_cannot_corrupt_confirmed_date(self):
        confirmed = evidence(0, title="Actual report")
        unverified = evidence(1, 25, title="Actual report", verified=False)
        for items in ([confirmed, unverified], [unverified, confirmed]):
            result = evaluate([discovery(items)])[0]
            self.assertEqual(len(result["evidence"]), 1)
            self.assertEqual(result["evidence"][0]["published_at"], TODAY.isoformat())
            self.assertTrue(result["evidence"][0]["verified"])

    def test_negative_and_neutral_sources_never_supply_positive_promotion_signals(self):
        for polarity in ("negative", "neutral"):
            result = evaluate([discovery([evidence(i, i * 4, polarity=polarity) for i in range(3)])])[0]
            self.assertEqual(result["status"], "candidate")
            self.assertFalse(result["metrics"]["qualifies"])
            self.assertEqual(result["metrics"]["recent_source_count"], 0)
            self.assertEqual(result["metrics"]["negative_source_count"], 3 if polarity == "negative" else 0)

    def test_provider_scoped_evidence_needs_explicit_positive_polarity(self):
        items = [evidence(i, i * 4, verification_scope="page_excerpt_and_date",
                          claim_verified=True, date_verified=True) for i in range(3)]
        result = evaluate([discovery(items)])[0]
        self.assertEqual(result["status"], "candidate")
        self.assertEqual(result["metrics"]["recent_source_count"], 0)
        self.assertEqual({item["polarity"] for item in result["evidence"]}, {"neutral"})

    def test_independent_recent_negatives_weaken_a_trend_before_freshness_loss(self):
        first = evaluate([discovery([evidence(i, i * 4, polarity="positive") for i in range(3)])])
        negatives = [evidence(i, polarity="negative") for i in range(3, 5)]
        result = evaluate([discovery(negatives)], first, TODAY + timedelta(days=1))[0]
        self.assertEqual(result["status"], "weakening")
        self.assertEqual(result["metrics"]["recent_source_count"], 3)
        self.assertEqual(result["metrics"]["negative_source_count"], 2)
        self.assertEqual(result["metrics"]["negative_independent_publisher_count"], 2)
        self.assertTrue(result["metrics"]["corroborated_negative"])
        self.assertIn("감소·약화", result["reason"])

    def test_unverified_or_promotional_negatives_do_not_weaken_trends(self):
        first = evaluate([discovery([evidence(i, i * 4) for i in range(3)])])
        for extra in ({"verified": False}, {"is_promotional": True},
                      {"verification_scope": "tool_source_only", "claim_verified": False, "date_verified": False}):
            negatives = [evidence(i, polarity="negative", **extra) for i in range(3, 5)]
            result = evaluate([discovery(negatives)], first, TODAY + timedelta(days=1))[0]
            self.assertEqual(result["status"], "trend")
            self.assertEqual(result["metrics"]["negative_source_count"], 0)
            self.assertFalse(result["metrics"]["corroborated_negative"])

    def test_old_or_nonindependent_negative_reports_do_not_override_new_positives(self):
        first = evaluate([discovery([evidence(i, i * 4) for i in range(3)])])
        cases = [
            [evidence(i, 1, polarity="negative") for i in range(3, 5)],
            [evidence(i, polarity="negative", publisher="Same publisher") for i in range(3, 5)],
        ]
        for negatives in cases:
            result = evaluate([discovery(negatives)], first, TODAY + timedelta(days=1))[0]
            self.assertEqual(result["status"], "trend")
            self.assertEqual(result["metrics"]["negative_source_count"], 2)
            self.assertFalse(result["metrics"]["corroborated_negative"])

    def test_strong_negative_corroboration_blocks_new_promotion(self):
        positive = [evidence(i, i * 4, polarity="positive") for i in range(3)]
        negative = [evidence(i, polarity="negative") for i in range(3, 5)]
        result = evaluate([discovery(positive + negative)])[0]
        self.assertEqual(result["status"], "candidate")
        self.assertEqual(result["stage"], "watch")
        self.assertFalse(result["metrics"]["qualifies"])

    def test_opposite_polarity_duplicates_become_neutral(self):
        positive = evidence(0, 8, polarity="positive")
        contradictory = evidence(0, 8, polarity="negative")
        result = evaluate([discovery([positive, contradictory, evidence(1), evidence(2)])])[0]
        self.assertEqual(result["metrics"]["recent_source_count"], 2)
        self.assertEqual(result["metrics"]["negative_source_count"], 0)
        self.assertEqual(result["status"], "candidate")

    def test_tracking_and_http_variants_count_once(self):
        original = evidence(0, 8, url="https://www.example.com/story?id=7&utm_source=x")
        copied = evidence(4, url="http://example.com/story?id=7&fbclid=y#more")
        result = evaluate([discovery([original, copied, evidence(2)])])[0]
        self.assertEqual(len(result["evidence"]), 2)
        self.assertFalse(result["metrics"]["qualifies"])
        self.assertEqual(result["evidence"][-1]["published_at"], "2026-08-30")

    def test_syndicated_titles_and_origins_do_not_inflate_sources(self):
        items = [evidence(i, i * 4, title="Same syndicated report!") for i in range(3)]
        result = evaluate([discovery(items)])[0]
        self.assertEqual(result["metrics"]["recent_source_count"], 1)
        items = [evidence(i, i * 4, origin_url="https://origin.example/original") for i in range(3)]
        result = evaluate([discovery(items)])[0]
        self.assertEqual(result["metrics"]["recent_source_count"], 1)

    def test_publishers_and_subdomains_are_not_independent(self):
        for items in [
            [evidence(i, i * 4, publisher="Same newspaper") for i in range(3)],
            [evidence(i, i * 4, url=f"https://blog{i}.portal.co.kr/post/{i}") for i in range(3)],
        ]:
            result = evaluate([discovery(items)])[0]
            self.assertEqual(result["metrics"]["independent_publisher_count"], 1)
            self.assertEqual(result["status"], "candidate")

    def test_missing_promotional_flag_is_conservative(self):
        items = [evidence(i, i * 4) for i in range(3)]
        for item in items:
            item.pop("is_promotional")
        result = evaluate([discovery(items)])[0]
        self.assertEqual(result["metrics"]["recent_source_count"], 0)

    def test_missing_recent_proofs_request_verification_then_targeted_review_can_archive(self):
        first = evaluate([discovery([evidence(0, 8), evidence(1, 3), evidence(2)])])
        weakened = evaluate([], first, TODAY + timedelta(days=31))
        self.assertEqual(weakened[0]["status"], "trend")
        self.assertEqual(weakened[0]["stage"], "verification_pending")
        self.assertEqual(weakened[0]["last_seen"], TODAY.isoformat())
        archived = evaluate([], weakened, TODAY + timedelta(days=90))
        self.assertEqual(archived[0]["status"], "archived")
        self.assertEqual(len(archived[0]["history"]), 3)

    def test_candidate_stale_after_sixty_days_and_ended_festival_archives(self):
        first = evaluate([discovery([evidence(0)])])
        archived = evaluate([], first, TODAY + timedelta(days=60))
        self.assertEqual(archived[0]["status"], "archived")
        ended = evaluate([discovery([evidence(i, i * 4) for i in range(3)], ends_at="2026-09-06", ends_at_verified=True,
                                    topic_scope="individual_event")])[0]
        self.assertEqual(ended["status"], "archived")

    def test_unverified_end_date_does_not_archive_a_trend(self):
        result = evaluate([discovery([evidence(i, i * 4) for i in range(3)], ends_at="2026-09-06")])[0]
        self.assertEqual(result["status"], "trend")
        self.assertNotIn("ends_at_verified", result)

    def test_outage_never_weakens_archives_or_advances_qualification(self):
        trend = evaluate([discovery([evidence(i, i * 4) for i in range(3)])])
        failed = evaluate([], trend, TODAY + timedelta(days=120), collection_ok=False)
        self.assertEqual(failed[0]["status"], "trend")
        self.assertEqual(failed[0]["metrics"]["qualification_streak"], 1)
        self.assertFalse(failed[0]["metrics"]["collection_ok"])
        self.assertEqual(failed[0]["stage"], "verification_pending")
        candidate = evaluate([discovery([evidence(i) for i in range(3)])])
        failed = evaluate([], candidate, TODAY + timedelta(days=1), collection_ok=False)
        resumed = evaluate([], failed, TODAY + timedelta(days=2))
        self.assertEqual(resumed[0]["status"], "candidate")
        self.assertEqual(resumed[0]["metrics"]["qualification_streak"], 1)

    def test_explicit_alias_merge_keeps_old_id_and_both_histories(self):
        first = evaluate([discovery([evidence(0)], name="salt bread"), discovery([evidence(1)], name="소금빵")])
        ids = {item["id"] for item in first}
        merged = evaluate([discovery([evidence(2)], aliases=["salt bread"])], first, TODAY + timedelta(days=1))
        self.assertEqual(len(merged), 1)
        self.assertIn(merged[0]["id"], ids)
        self.assertEqual(len(merged[0]["metrics"]["merged_record_ids"]), 1)
        self.assertEqual(len(merged[0]["history"]), 3)
        self.assertEqual(len(merged[0]["evidence"]), 3)
        replay = evaluate([discovery([evidence(2)], aliases=["salt bread"])], merged, TODAY + timedelta(days=1))
        self.assertEqual(replay, merged)

    def test_related_substrings_do_not_merge(self):
        result = evaluate([discovery(name="빵"), discovery(name="소금빵"), discovery(name="소금빵 아이스크림")])
        self.assertEqual(len(result), 3)

    def test_new_evidence_rising_does_not_invent_market_growth(self):
        first = evaluate([discovery([evidence(0)])])
        second = evaluate([discovery([evidence(1)])], first, TODAY + timedelta(days=1))[0]
        self.assertEqual(second["stage"], "evidence_updated")
        self.assertEqual(second["metrics"]["new_evidence_count"], 1)
        self.assertNotIn("growth", second["metrics"])
        self.assertEqual(second["metrics"]["market_momentum"], "not_measured")

    def test_repeated_evidence_after_a_gap_does_not_claim_rising(self):
        incoming = [discovery([evidence(i) for i in range(3)])]
        first = evaluate(incoming)
        second = evaluate(incoming, first, TODAY + timedelta(days=3))[0]
        self.assertEqual(second["status"], "candidate")
        self.assertEqual(second["stage"], "watch")
        self.assertEqual(second["metrics"]["new_evidence_count"], 0)

    def test_new_summary_replaces_the_old_summary(self):
        first = evaluate([discovery(summary="첫 관찰")])
        second = evaluate([discovery(summary="새로운 관찰")], first, TODAY + timedelta(days=1))
        self.assertEqual(second[0]["summary"], "새로운 관찰")

    def test_inputs_are_not_mutated_and_industries_are_isolated(self):
        incoming = [discovery([evidence(0)])]
        before = copy.deepcopy(incoming)
        previous = evaluate_industry("festival", TODAY, incoming, [])
        self.assertEqual(evaluate([], previous), [])
        self.assertEqual(incoming, before)

    def test_safe_url_validation(self):
        for url in ["file:///etc/passwd", "javascript:alert(1)", "http://127.0.0.1/x", "http://169.254.169.254/",
                    "http://localhost/x", "http://127.1/x", "http://0x7f.0.0.1/x", "https://user:pass@example.com/x", "https://example.com:9999/x",
                    "https://example.com\\@127.0.0.1", "https://example.local/x", "https://example.com/\nhi"]:
            with self.subTest(url=url):
                self.assertIsNone(canonical_url(url))
        self.assertEqual(canonical_url("https://WWW.example.com/x?utm_source=a&b=2&a=1#x"),
                         "https://example.com/x?a=1&b=2")

    def test_partial_verification_refreshes_old_error_date_and_timestamp(self):
        original = evidence(0, 25, verified=False, verification_scope="unverified",
                            claim_verified=False, date_verified=False, verification_error="unknown_date",
                            verified_at="2026-09-06T08:00:00+09:00")
        first = evaluate([discovery([original])])
        checked = evidence(0, 1, verified=False, verification_scope="page_excerpt_only",
                           claim_verified=False, date_verified=True,
                           verification_error="date_or_excerpt_unconfirmed", verified_at="2026-09-07T08:00:00+09:00")
        # A partial check still has a real date; the old model guess must not win.
        result = evaluate([discovery([checked])], first)[0]["evidence"][0]
        self.assertEqual(result["published_at"], "2026-09-06")
        self.assertEqual(result["verification_error"], "date_or_excerpt_unconfirmed")
        self.assertEqual(result["verified_at"], checked["verified_at"])
        self.assertTrue(result["date_verified"])
        self.assertFalse(result["claim_verified"])
        self.assertFalse(result["verified"])

    def test_partial_excerpt_only_verification_updates_diagnostics_without_new_date(self):
        original = evidence(0, published_at=None, verified=False, verification_scope="unverified",
                            claim_verified=False, date_verified=False, verification_error="unknown_date")
        first = evaluate([discovery([original])])
        checked = dict(original, claim_verified=True, verification_scope="page_excerpt_only",
                       verification_error="date_or_excerpt_unconfirmed", verified_at=TODAY.isoformat())
        result = evaluate([discovery([checked])], first)[0]["evidence"][0]
        self.assertTrue(result["claim_verified"])
        self.assertEqual(result["verification_error"], "date_or_excerpt_unconfirmed")
        self.assertEqual(result["verified_at"], TODAY.isoformat())
        self.assertIsNone(result["published_at"])

    def test_unavailable_refresh_does_not_discard_previously_confirmed_proof(self):
        good = evidence(0, claim_verified=True, date_verified=True, verification_scope="page_excerpt_and_date",
                        polarity="positive", verified_at="2026-09-06")
        bad = dict(good, verified=False, claim_verified=False, date_verified=False,
                   verification_scope="unverified", verified_at="2026-09-07", verification_error="source_unavailable")
        first = evaluate([discovery([good])])
        item = evaluate([discovery([bad])], first)[0]["evidence"][0]
        self.assertTrue(item["verified"])
        self.assertEqual(item["verified_at"], "2026-09-06")

    def test_one_document_can_contain_consumption_and_adoption_but_counts_once(self):
        items = [evidence(i, i * 4, signal="consumer", signal_types=["consumer", "adoption"]) for i in range(3)]
        result = evaluate([discovery(items)])[0]
        self.assertEqual(result["status"], "trend")
        self.assertEqual(result["metrics"]["recent_source_count"], 3)
        self.assertEqual(result["metrics"]["signal_types"], ["adoption", "consumer"])
        single = evaluate([discovery(items[:1])])[0]
        self.assertFalse(single["metrics"]["qualifies"])

    def test_collector_blog_accounts_are_independent_only_when_url_matched(self):
        items = [evidence(i, i * 4, url=f"https://blog.naver.com/author{i}/12345",
                          publisher="네이버 블로그", publisher_id=f"naver-blog:author{i}",
                          verification_scope="collector_document", claim_verified=True, date_verified=True,
                          polarity="positive") for i in range(3)]
        result = evaluate([discovery(items)])[0]
        self.assertEqual(result["metrics"]["independent_publisher_count"], 3)
        self.assertEqual(result["status"], "trend")
        for override in ({"verification_scope": "tool_source_and_page"}, {"publisher_id": "naver-blog:invented"}):
            with self.subTest(override=override):
                result = evaluate([discovery([dict(item, **override) for item in items])])[0]
                self.assertEqual(result["metrics"]["independent_publisher_count"], 1)
                self.assertEqual(result["status"], "candidate")

    def test_repeated_blog_account_and_syndicated_origin_do_not_inflate_publishers(self):
        items = [evidence(i, i * 4, url=f"https://blog.naver.com/author/1234{i}",
                          publisher_id="naver-blog:author", verification_scope="collector_document",
                          claim_verified=True, date_verified=True, polarity="positive") for i in range(3)]
        self.assertEqual(evaluate([discovery(items)])[0]["metrics"]["independent_publisher_count"], 1)
        copied = [dict(item, origin_url="https://brand.example/press-release") for item in items]
        self.assertEqual(evaluate([discovery(copied)])[0]["metrics"]["recent_source_count"], 1)

    def test_captured_document_provenance_survives_evaluation_and_replay(self):
        item = evidence(0, verification_scope="collector_document", claim_verified=True,
                        date_verified=True, polarity="positive", content_scope="search_snippet",
                        document_id="naver-blog:123", date_source="naver_postdate",
                        source_files=["archive.json"], provenance={"collector": "naver", "query": "우베 라떼"})
        first = evaluate([discovery([item])])
        output = evaluate([], first, TODAY + timedelta(days=1))[0]["evidence"][0]
        for key in ("content_scope", "document_id", "date_source", "source_files", "provenance"):
            self.assertEqual(output[key], item[key])

    def test_unknown_scope_cannot_claim_confirmed_provenance(self):
        for scope in ("unverified", "page_excerpt_only", "model_confidence"):
            with self.subTest(scope=scope):
                items = [evidence(i, i * 4, verification_scope=scope, claim_verified=True,
                                  date_verified=True, polarity="positive") for i in range(3)]
                self.assertEqual(evaluate([discovery(items)])[0]["metrics"]["recent_source_count"], 0)

    def test_emerging_assessment_blocks_promotion_without_erasing_positive_evidence(self):
        incoming = [discovery([evidence(i, i * 4) for i in range(3)],
                              review_assessment="emerging", review_assessed_at=TODAY.isoformat())]
        first = evaluate(incoming)
        self.assertEqual(first[0]["status"], "candidate")
        self.assertEqual(first[0]["metrics"]["recent_source_count"], 3)
        self.assertTrue(first[0]["metrics"]["evidence_qualifies"])
        self.assertFalse(first[0]["metrics"]["qualifies"])
        again = evaluate([], first, TODAY + timedelta(days=1))[0]
        self.assertEqual(again["status"], "candidate")
        self.assertEqual(again["metrics"]["qualification_streak"], 0)
        self.assertEqual(again["review_assessment"], "emerging")
        current = evaluate([discovery([], review_assessment="current",
                                      review_assessed_at=(TODAY + timedelta(days=2)).isoformat())],
                           [again], TODAY + timedelta(days=2))[0]
        self.assertEqual(current["status"], "trend")

    def test_updated_semantic_uncertainty_does_not_invent_market_weakening(self):
        first = evaluate([discovery([evidence(i, i * 4) for i in range(3)], review_assessment="current")])
        result = evaluate([discovery([], review_assessment="emerging")], first, TODAY + timedelta(days=1))[0]
        self.assertEqual(result["status"], "trend")
        self.assertEqual(result["stage"], "verification_pending")
        self.assertEqual(result["metrics"]["negative_source_count"], 0)

    def test_reviewed_alias_pruning_happens_before_unrelated_concepts_cluster(self):
        first = evaluate([discovery(name="쫀득 쿠키", aliases=["바삭 쿠키"])])
        reviewed = discovery(name="쫀득 쿠키", aliases=["쫀득쿠키"], aliases_reviewed=True,
                             review_assessment="emerging")
        result = evaluate([reviewed, discovery(name="바삭 쿠키")], first, TODAY + timedelta(days=1))
        self.assertEqual(len(result), 2)
        corrected = next(row for row in result if row["name"] == "쫀득 쿠키")
        self.assertNotIn("바삭 쿠키", corrected["aliases"])
        self.assertIn("쫀득쿠키", corrected["aliases"])

    def test_industry_windows_need_at_least_one_current_source(self):
        for industry, oldest in (("accommodation", 59), ("experience", 59), ("festival", 89)):
            with self.subTest(industry=industry):
                items = [evidence(0, oldest), evidence(1, 35), evidence(2, 5)]
                result = evaluate_industry(industry, TODAY, [discovery(items)], [])[0]
                self.assertEqual(result["status"], "trend")
                self.assertEqual(result["metrics"]["current_source_count"], 1)
                old_only = [dict(item, published_at=(TODAY - timedelta(days=35)).isoformat()) for item in items]
                stale = evaluate_industry(industry, TODAY, [discovery(old_only)], [])[0]
                self.assertFalse(stale["metrics"]["qualifies"])

    def test_single_event_end_does_not_end_or_weaken_a_market_format(self):
        first = evaluate_industry("festival", TODAY, [discovery([evidence(i, i * 4) for i in range(3)],
                                  name="야간 미식 축제", ends_at="2026-09-06", ends_at_verified=True)], [])
        self.assertEqual(first[0]["status"], "trend")
        ended_events = [evidence(i, polarity="negative", signal_scope="individual_event") for i in range(3, 5)]
        result = evaluate_industry("festival", TODAY + timedelta(days=1),
                                   [discovery(ended_events, name="야간 미식 축제")], first)[0]
        self.assertEqual(result["status"], "trend")
        self.assertEqual(result["metrics"]["negative_source_count"], 0)


if __name__ == "__main__":
    unittest.main()
