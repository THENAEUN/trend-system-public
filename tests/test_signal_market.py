import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

from server.trend_pipeline.storage import KST, latest_path, market_payload, read_json, write_json
from server.trend_pipeline.rolling_market import apply_signal_snapshot, append_information
from server.trend_pipeline.run_daily import _evaluate


class SignalMarketTests(unittest.TestCase):
    def test_seven_day_window_rolls_without_network_or_deleting_original_documents(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            record = {"id": "keyword", "name": "버터떡", "status": "candidate", "industry": "cafe-dessert"}
            documents = [{"id": "d" + str(i), "url": "https://blog.naver.com/reviewer%d/123" % i,
                          "title": "버터떡 후기 " + str(i), "text": "버터떡을 직접 주문해 먹었습니다. 내돈내산 후기입니다.",
                          "published_at": day, "date_source": "naver_postdate", "collected_at": "2026-09-08T07:00:00+09:00",
                          "publisher_id": "naver-blog:reviewer%d" % i, "source_type": "consumer", "is_promotional": False}
                         for i, day in enumerate(["2026-09-02", "2026-09-03", "2026-09-08"])]
            append_information(path, "cafe-dessert", date(2026, 9, 8), documents)
            append_information(path, "cafe-dessert", date(2026, 9, 8), documents)
            raw_path = path / "information/2026-09-08/cafe-dessert.json"
            raw_before = raw_path.read_bytes()
            write_json(latest_path(path, "cafe-dessert"), {"records": [record]})
            first = market_payload("cafe-dessert", path, datetime(2026, 9, 8, 8, tzinfo=KST))["items"][0]
            second = market_payload("cafe-dessert", path, datetime(2026, 9, 9, 8, tzinfo=KST))["items"][0]
            self.assertEqual((first["signal_status"], first["signal_basis"]["information_count"]), ("steady", 3))
            self.assertEqual((second["signal_status"], second["signal_basis"]["information_count"]), ("watch", 2))
            self.assertEqual(second["signal_basis"]["window_start"], "2026-09-03")
            self.assertEqual(raw_path.read_bytes(), raw_before)
            self.assertEqual(len(read_json(raw_path)["documents"]), 3)

    def test_daily_snapshot_replaces_same_day_history_and_retains_zero_information(self):
        with tempfile.TemporaryDirectory() as directory:
            state = {"records": [{"id": "empty", "name": "추적 항목", "status": "candidate"}]}
            first = apply_signal_snapshot(state, "cafe-dessert", directory, date(2026, 9, 8), [])
            repeated = apply_signal_snapshot(first, "cafe-dessert", directory, date(2026, 9, 8), [])
            evaluated = _evaluate("cafe-dessert", date(2026, 9, 9), [], repeated["records"], {"empty"}, True,
                                  retain_observations=True)
            following = apply_signal_snapshot({"records": evaluated}, "cafe-dessert", directory, date(2026, 9, 9), [])
            self.assertEqual(len(repeated["records"][0]["signal_history"]), 1)
            self.assertEqual(len(following["records"][0]["signal_history"]), 2)
            self.assertEqual(following["records"][0]["signal_status"], "watch")
            self.assertEqual(state["records"][0].get("signal_history"), None)

    def test_daily_evaluation_does_not_expire_a_zero_information_keyword(self):
        previous = [{"id": "empty", "name": "추적 항목", "status": "candidate",
                     "first_seen": "2026-01-01", "evidence": []}]
        rows = _evaluate("cafe-dessert", date(2026, 9, 8), [], previous, {"empty"}, True,
                         retain_observations=True)
        self.assertEqual(rows[0]["status"], "candidate")

    def test_unified_list_retains_candidates_without_reusing_promotion_as_momentum(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            records = [
                {"id": "old", "name": "우베라떼", "status": "trend", "stage": "promoted"},
                {"id": "kept", "name": "우베 디저트", "aliases": ["우베라떼"], "status": "candidate", "stage": "evidence_updated"},
                {"id": "new", "name": "새로운 키워드", "status": "trend", "stage": "maintained"},
                {"id": "archive", "name": "보관 항목", "status": "archived"},
            ]
            write_json(latest_path(path, "cafe-dessert"), {"records": records})
            write_json(path / "preferences" / "visibility.json", {"excluded": [
                {"industry": "cafe-dessert", "id": "old", "names": ["우베 라떼"]}]})
            response = market_payload("cafe-dessert", path, datetime(2026, 9, 8, 12, tzinfo=KST))
            self.assertEqual([r["id"] for r in response["items"]], ["kept", "new"])
            self.assertEqual(response["summary"]["signal_counts"], {"rising": 0, "steady": 0, "watch": 2})
            self.assertEqual(response["hidden_count"], 1)
            self.assertEqual(response["archived_count"], 1)
            self.assertEqual(read_json(latest_path(path, "cafe-dessert"))["records"], records)

    def test_exclusion_is_industry_scoped_and_survives_renamed_id(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            for industry in ("cafe-dessert", "restaurant"):
                write_json(latest_path(path, industry), {"records": [
                    {"id": "rebuilt", "name": "과일산도", "status": "candidate"}]})
            write_json(path / "preferences" / "visibility.json", {"excluded": [
                {"industry": "cafe-dessert", "id": "old-id", "names": ["과일 산도"]}]})
            self.assertEqual(market_payload("cafe-dessert", path)["items"], [])
            self.assertEqual(len(market_payload("restaurant", path)["items"]), 1)


if __name__ == "__main__":
    unittest.main()
