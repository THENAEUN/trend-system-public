"""Pipeline integration checks use temporary storage and never contact an API."""

import copy
from datetime import date, datetime, timedelta, timezone
import importlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from server.trend_pipeline.lifecycle import evaluate_industry
from server.trend_pipeline.storage import (
    INDUSTRIES, KST, latest_path, market_payload, read_json, write_json,
)


daily = importlib.import_module("server.trend_pipeline.run_daily")
DAY = date(2026, 9, 7)
NOW = datetime(2026, 9, 7, 8, 0, tzinfo=KST)
INDUSTRY = "cafe-dessert"


def source(index, day=DAY, age=0):
    return {
        "url": f"https://publisher{index}.example/article/{index}",
        "title": f"Independent report {index}", "publisher": f"Publisher {index}",
        "published_at": (day - timedelta(days=age)).isoformat(),
        "signal_type": ("consumer", "adoption", "demand")[index % 3],
        "is_promotional": False, "verified": True, "excerpt": "Observed source evidence",
    }


def topic(name="소금빵", day=DAY, established=False):
    return {
        "name": name, "aliases": [], "summary": "검증할 소비와 매장 도입 현상",
        "evidence": [source(i, day, i * 4 if established else 0) for i in range(3)],
    }


def research(candidates=None, checked_ids=None):
    return {"candidates": candidates or [], "checked_ids": checked_ids or [],
            "usage": {"input_tokens": 10, "output_tokens": 20, "web_search_calls": 1},
            "model": "fixture-model"}


class DailyPipelineTests(unittest.TestCase):
    def test_legacy_source_recheck_cannot_overwrite_new_market_snapshot(self):
        snapshot = {"engine_version": "market-research-v3", "analysis_date": DAY.isoformat(),
                    "records": [{"id": "existing", "name": "기존 검증 결과"}]}
        path = latest_path(self.data_dir, INDUSTRY)
        write_json(path, snapshot)
        with self.assertRaises(ValueError):
            daily.run_daily(DAY, self.data_dir, industries=[INDUSTRY], recheck_sources=True)
        self.assertEqual(read_json(path), snapshot)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data_dir = Path(directory.name)
        self.now_patch = patch.object(daily, "now_kst", return_value=NOW)
        self.now_patch.start()
        self.addCleanup(self.now_patch.stop)
        self.seed_patch = patch.object(daily, "legacy_seeds", return_value=[])
        self.seeds = self.seed_patch.start()
        self.addCleanup(self.seed_patch.stop)
        # A failed test must not accidentally fall through to the live provider.
        self.network_patch = patch("urllib.request.urlopen", side_effect=AssertionError("Network is forbidden in integration tests"))
        self.network_patch.start()
        self.addCleanup(self.network_patch.stop)

    def run_pipeline(self, collector=None, day=DAY, industries=None, **kwargs):
        return daily.run_daily(day, self.data_dir, industries=industries,
                               collector=collector, config={"api_key": "", "model": "fixture-model",
                                                            "max_tool_calls": 1, "max_output_tokens": 1000},
                               **kwargs)

    def save_previous(self, records, day, industry=INDUSTRY):
        state = {"analysis_date": day.isoformat(), "records": records, "collection_status": "success",
                 "last_success_date": day.isoformat(), "last_success_at": day.isoformat() + "T08:00:00+09:00"}
        write_json(latest_path(self.data_dir, industry), state)
        return state

    def test_first_run_covers_all_five_industries_and_persists_audit_files(self):
        collector = Mock(side_effect=lambda industry, day, previous, config: research([topic(day=day)]))
        result = self.run_pipeline(collector)
        self.assertEqual(collector.call_count, 5)
        self.assertEqual(set(result["industries"]), set(INDUSTRIES))
        self.assertEqual(set(result["industries"].values()), {"success"})
        self.assertEqual(result["requests_used"], 5)
        for industry in INDUSTRIES:
            state = read_json(latest_path(self.data_dir, industry))
            self.assertEqual(state["industry"], industry)
            self.assertEqual(state["last_success_date"], DAY.isoformat())
            self.assertEqual(state["records"][0]["status"], "candidate")
            self.assertTrue((self.data_dir / "history" / DAY.isoformat() / (industry + ".json")).exists())
            self.assertTrue((self.data_dir / "research" / DAY.isoformat() / (industry + ".json")).exists())
        ledger = read_json(self.data_dir / "runs" / (DAY.isoformat() + ".json"))
        self.assertEqual(len(ledger["attempts"]), 5)
        self.assertTrue(all(attempt["status"] == "success" for attempt in ledger["attempts"]))

    def test_same_day_success_is_cached_without_collector_calls_or_history_changes(self):
        collector = Mock(return_value=research([topic()]))
        self.run_pipeline(collector)
        first = {industry: read_json(latest_path(self.data_dir, industry)) for industry in INDUSTRIES}
        collector.reset_mock()
        result = self.run_pipeline(collector, max_requests=1)
        collector.assert_not_called()
        self.assertEqual(set(result["industries"].values()), {"cached"})
        self.assertEqual(result["requests_used"], 5)
        self.assertEqual(first, {industry: read_json(latest_path(self.data_dir, industry)) for industry in INDUSTRIES})

    def test_source_recheck_reprocesses_successful_cache_without_paid_collection(self):
        previous = evaluate_industry(INDUSTRY, DAY, [{"name": "소금빵", "evidence": []}], [])
        self.save_previous(previous, DAY)
        candidate = topic(established=True)
        candidate.update(id=previous[0]["id"], summary="원문 재검증을 반영한 설명")
        cached = research([candidate], [previous[0]["id"]])
        cached["schema_version"] = "daily-market-v2"
        write_json(self.data_dir / "research" / DAY.isoformat() / (INDUSTRY + ".json"), cached)
        with patch("server.trend_pipeline.provider.collect") as collector, \
                patch("server.trend_pipeline.evidence.EvidenceVerifier") as verifier:
            verifier.return_value.verify_candidates.return_value = [candidate]
            result = daily.run_daily(DAY, self.data_dir, industries=[INDUSTRY],
                                     config={"api_key": "fixture-key"}, max_requests=5,
                                     recheck_sources=True)
            collector.assert_not_called()
            verifier.return_value.verify_candidates.assert_called_once_with(cached["candidates"])
        self.assertEqual(result["industries"][INDUSTRY], "success")
        self.assertEqual(result["requests_used"], 0)
        state = read_json(latest_path(self.data_dir, INDUSTRY))
        self.assertEqual(state["records"][0]["status"], "trend")
        self.assertEqual(state["records"][0]["summary"], "원문 재검증을 반영한 설명")
        self.assertEqual(state["records"][0]["id"], previous[0]["id"])
        self.assertEqual(len(state["records"][0]["history"]), 1)

    def test_source_recheck_without_cache_never_spends_available_request_budget(self):
        with patch("server.trend_pipeline.provider.collect") as collector, \
                patch("server.trend_pipeline.evidence.EvidenceVerifier") as verifier:
            result = daily.run_daily(DAY, self.data_dir, industries=[INDUSTRY],
                                     config={"api_key": "fixture-key"}, max_requests=5,
                                     recheck_sources=True)
            collector.assert_not_called()
            verifier.assert_not_called()
        self.assertEqual(result["requests_used"], 0)
        self.assertEqual(result["industries"][INDUSTRY], "unavailable")
        state = read_json(latest_path(self.data_dir, INDUSTRY))
        self.assertEqual(state["run"]["error"], "missing_research_cache")
        self.assertFalse((self.data_dir / "runs" / (DAY.isoformat() + ".json")).exists())

    def test_v1_cache_quarantines_generated_names_but_protects_legacy_and_unrelated_rows(self):
        rows = [{"name": name, "evidence": []} for name in ("이전 발굴 항목", "기존 자료 항목", "다른 검토 항목")]
        previous = evaluate_industry(INDUSTRY, DAY, rows, [])
        self.save_previous(previous, DAY)
        self.seeds.return_value = [{"name": "기존 자료 항목", "evidence": []}]
        old_cache = research(rows[:2])
        old_cache["schema_version"] = "daily-market-v1"
        write_json(self.data_dir / "research" / DAY.isoformat() / (INDUSTRY + ".json"), old_cache)
        with patch("server.trend_pipeline.provider.collect") as collector, \
                patch("server.trend_pipeline.evidence.EvidenceVerifier") as verifier:
            result = daily.run_daily(DAY, self.data_dir, industries=[INDUSTRY],
                                     config={"api_key": "fixture-key"}, max_requests=5,
                                     recheck_sources=True)
            collector.assert_not_called()
            verifier.assert_not_called()
        self.assertEqual(result["requests_used"], 0)
        self.assertEqual(result["industries"][INDUSTRY], "unavailable")
        state = read_json(latest_path(self.data_dir, INDUSTRY))
        self.assertEqual(state["run"]["error"], "incompatible_research_cache")
        records = {record["name"]: record for record in state["records"]}
        self.assertEqual(records["이전 발굴 항목"]["status"], "archived")
        self.assertEqual(records["기존 자료 항목"]["status"], "candidate")
        self.assertEqual(records["다른 검토 항목"]["status"], "candidate")
        self.assertEqual({row["id"] for row in state["records"]}, {row["id"] for row in previous})

    def test_collection_failure_preserves_even_a_stale_confirmed_trend(self):
        previous_day = DAY - timedelta(days=120)
        records = evaluate_industry(INDUSTRY, previous_day, [topic(day=previous_day, established=True)], [])
        self.assertEqual(records[0]["status"], "trend")
        old = self.save_previous(records, previous_day)
        collector = Mock(side_effect=TimeoutError("secret_response_must_not_escape"))
        result = self.run_pipeline(collector, industries=[INDUSTRY])
        state = read_json(latest_path(self.data_dir, INDUSTRY))
        self.assertEqual(result["industries"][INDUSTRY], "unavailable")
        self.assertEqual(state["records"][0]["status"], "trend")
        self.assertEqual(state["records"][0]["evidence"], records[0]["evidence"])
        self.assertEqual(state["last_success_date"], old["last_success_date"])
        self.assertEqual(state["run"]["error"], "provider_error:TimeoutError")
        self.assertNotIn("secret_response", str(state))
        self.assertFalse(state["records"][0]["metrics"]["collection_ok"])

    def test_partial_coverage_reassesses_checked_and_freezes_unchecked_records(self):
        previous_day = DAY - timedelta(days=31)
        records = evaluate_industry(INDUSTRY, previous_day,
                                    [topic("검토 항목", previous_day, True), topic("미검토 항목", previous_day, True)], [])
        checked = next(row for row in records if row["name"] == "검토 항목")
        unchecked = next(row for row in records if row["name"] == "미검토 항목")
        self.save_previous(records, previous_day)
        collector = Mock(return_value=research(checked_ids=[checked["id"]]))
        result = self.run_pipeline(collector, industries=[INDUSTRY])
        state = read_json(latest_path(self.data_dir, INDUSTRY))
        rows = {row["id"]: row for row in state["records"]}
        self.assertEqual(result["industries"][INDUSTRY], "partial")
        self.assertEqual(rows[checked["id"]]["status"], "trend")
        self.assertEqual(rows[checked["id"]]["stage"], "verification_pending")
        self.assertEqual(rows[unchecked["id"]]["status"], "trend")
        self.assertTrue(rows[checked["id"]]["metrics"]["collection_ok"])
        self.assertFalse(rows[unchecked["id"]]["metrics"]["collection_ok"])
        self.assertEqual(state["run"]["unchecked_count"], 1)
        collector.reset_mock()
        self.run_pipeline(collector, industries=[INDUSTRY])
        collector.assert_not_called()
        self.assertEqual(read_json(latest_path(self.data_dir, INDUSTRY))["records"], state["records"])

    def test_researched_existing_id_counts_as_coverage_without_checked_ids(self):
        previous_day = DAY - timedelta(days=1)
        records = evaluate_industry(INDUSTRY, previous_day, [topic(day=previous_day)], [])
        self.save_previous(records, previous_day)
        updated = topic()
        updated["id"] = records[0]["id"]
        collector = Mock(return_value=research([updated]))
        result = self.run_pipeline(collector, industries=[INDUSTRY])
        state = read_json(latest_path(self.data_dir, INDUSTRY))
        self.assertEqual(result["industries"][INDUSTRY], "success")
        self.assertEqual(state["run"]["unchecked_count"], 0)
        self.assertTrue(state["records"][0]["metrics"]["collection_ok"])
        self.assertEqual(state["records"][0]["status"], "trend")

    def test_merging_a_checked_row_into_unchecked_survivor_preserves_new_evidence_and_history(self):
        previous_day = DAY - timedelta(days=1)
        records = evaluate_industry(INDUSTRY, previous_day, [
            {"name": "기존 이름", "evidence": [source(0, previous_day)]},
            {"name": "별칭 이름", "evidence": [source(1, previous_day)]},
        ], [])
        # Force the unchecked record to be the stable, oldest surviving ID.
        unchecked = next(row for row in records if row["name"] == "기존 이름")
        checked = next(row for row in records if row["name"] == "별칭 이름")
        unchecked["first_seen"] = (previous_day - timedelta(days=1)).isoformat()
        self.save_previous(records, previous_day)
        incoming = {"id": checked["id"], "name": checked["name"], "aliases": [unchecked["name"]],
                    "evidence": [source(2)]}
        collector = Mock(return_value=research([incoming], [checked["id"]]))
        self.run_pipeline(collector, industries=[INDUSTRY])
        state = read_json(latest_path(self.data_dir, INDUSTRY))
        self.assertEqual(len(state["records"]), 1)
        merged = state["records"][0]
        self.assertEqual(merged["id"], unchecked["id"])
        self.assertEqual(len(merged["evidence"]), 3)
        self.assertEqual(len(merged["history"]), 3)
        self.assertIn(checked["id"], merged["metrics"]["merged_record_ids"])
        self.assertTrue(merged["metrics"]["collection_ok"])
        self.assertEqual(state["run"]["unchecked_count"], 0)

    def test_daily_request_limit_counts_failed_attempts_and_prevents_retry_cost(self):
        collector = Mock(side_effect=[TimeoutError("fixture timeout"), research([topic()])])
        first = self.run_pipeline(collector, max_requests=2)
        self.assertEqual(collector.call_count, 2)
        self.assertEqual(first["requests_used"], 2)
        ledger = read_json(self.data_dir / "runs" / (DAY.isoformat() + ".json"))
        self.assertEqual([attempt["status"] for attempt in ledger["attempts"]], ["failed", "success"])
        for industry in list(INDUSTRIES)[2:]:
            self.assertEqual(read_json(latest_path(self.data_dir, industry))["run"]["error"], "daily_request_limit")
        collector.reset_mock()
        self.run_pipeline(collector, max_requests=2)
        collector.assert_not_called()
        self.assertEqual(len(read_json(self.data_dir / "runs" / (DAY.isoformat() + ".json"))["attempts"]), 2)

    def test_past_backfill_cannot_overwrite_latest_or_spend_requests(self):
        collector = Mock(return_value=research([topic()]))
        self.run_pipeline(collector, industries=[INDUSTRY])
        snapshot = read_json(latest_path(self.data_dir, INDUSTRY))
        collector.reset_mock()
        with self.assertRaisesRegex(ValueError, "과거 분석"):
            self.run_pipeline(collector, day=DAY - timedelta(days=1), industries=[INDUSTRY])
        collector.assert_not_called()
        self.assertEqual(snapshot, read_json(latest_path(self.data_dir, INDUSTRY)))
        self.assertFalse((self.data_dir / "runs" / ((DAY - timedelta(days=1)).isoformat() + ".json")).exists())

    def test_offline_import_never_confirms_legacy_verdicts_or_calls_collector(self):
        self.seeds.return_value = [topic(established=True)]
        collector = Mock(side_effect=AssertionError("Offline mode must not collect"))
        result = self.run_pipeline(collector, industries=[INDUSTRY], offline=True)
        collector.assert_not_called()
        self.assertEqual(result["requests_used"], 0)
        state = read_json(latest_path(self.data_dir, INDUSTRY))
        self.assertEqual(state["collection_status"], "not_run")
        self.assertEqual(state["records"][0]["status"], "candidate")
        self.assertEqual(state["records"][0]["metrics"]["qualification_streak"], 0)
        self.assertIsNone(state["last_success_date"])

    def test_missing_api_key_creates_inspectable_unavailable_state_at_zero_cost(self):
        result = self.run_pipeline(industries=[INDUSTRY])
        self.assertEqual(result["requests_used"], 0)
        state = read_json(latest_path(self.data_dir, INDUSTRY))
        self.assertEqual(state["run"]["error"], "missing_api_key")
        self.assertEqual(state["collection_status"], "unavailable")

    def test_api_missing_state_is_empty_stale_and_not_run(self):
        payload = market_payload(INDUSTRY, self.data_dir, NOW)
        self.assertEqual(payload["trends"], [])
        self.assertEqual(payload["candidates"], [])
        self.assertTrue(payload["stale"])
        self.assertEqual(payload["collection_status"], "not_run")
        self.assertIsNone(payload["analysis_date"])
        self.assertIsNone(payload["updated_at"])

    def test_api_staleness_changes_at_seven_am_kst_and_filters_archived(self):
        yesterday = DAY - timedelta(days=1)
        records = evaluate_industry(INDUSTRY, yesterday, [topic(day=yesterday)], [])
        trend = copy.deepcopy(records[0])
        trend.update(id="trend", name="별도의 확인 항목", aliases=[], status="trend")
        weakening = copy.deepcopy(records[0])
        weakening.update(id="weakening", name="별도의 약화 항목", aliases=[], status="weakening")
        archived = copy.deepcopy(records[0])
        archived.update(id="archived", status="archived")
        self.save_previous(records + [trend, weakening, archived], yesterday)
        before = market_payload(INDUSTRY, self.data_dir, datetime(2026, 9, 7, 6, 59, 59, tzinfo=KST))
        after = market_payload(INDUSTRY, self.data_dir, datetime(2026, 9, 7, 7, 0, tzinfo=KST))
        self.assertFalse(before["stale"])
        self.assertTrue(after["stale"])
        self.assertEqual(len(after["trends"]), 2)
        self.assertEqual(len(after["candidates"]), 1)
        self.assertEqual(after["archived_count"], 1)
        self.assertEqual(after["summary"]["weakening_count"], 1)

    def test_api_freshness_interprets_equivalent_utc_in_kst(self):
        self.save_previous([], DAY - timedelta(days=1))
        instant_kst = datetime(2026, 9, 7, 7, 0, tzinfo=KST)
        instant_utc = instant_kst.astimezone(timezone.utc)
        self.assertEqual(market_payload(INDUSTRY, self.data_dir, instant_kst)["stale"],
                         market_payload(INDUSTRY, self.data_dir, instant_utc)["stale"])

    def test_atomic_storage_rejects_nan_without_losing_previous_snapshot(self):
        path = self.data_dir / "safe.json"
        write_json(path, {"kept": "한글"})
        with self.assertRaises(ValueError):
            write_json(path, {"bad": float("nan")})
        self.assertEqual(read_json(path), {"kept": "한글"})
        self.assertEqual(list(self.data_dir.glob(".writing-*")), [])


if __name__ == "__main__":
    unittest.main()
