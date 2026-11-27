"""The evidence display window must never widen the classification window."""
from datetime import date, datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from server.trend_pipeline.rolling_market import apply_signal_snapshot, refresh_saved_signals
from server.trend_pipeline.signals import classify_signal, load_information_documents
from server.trend_pipeline.storage import KST, latest_path, market_payload, read_json, write_json


TODAY = date(2026, 9, 10)
INDUSTRY = "cafe-dessert"


def document(index, age, **updates):
    experiences = [
        "아침에 버터떡을 직접 구매하고 우유와 함께 먹었다",
        "버터떡을 주문했는데 겉은 바삭하고 안은 촉촉했다",
        "퇴근길 버터떡 매장에 방문했더니 포장 상자를 골라 줬다",
        "버터떡을 먹어봤는데 달콤한 꿀 향이 은은하게 났다",
        "친구와 버터떡을 맛봤고 남은 것은 냉장 보관했다",
        "주말 버터떡 매장에 다녀왔고 구운 견과류 토핑이 좋았다",
        "버터떡을 구입했는데 쫀득한 식감과 작은 크기가 인상적이었다",
        "버터떡을 마당에서 먹었고 대추차와 잘 어울렸다",
        "버터떡을 내돈내산으로 사서 가족들과 나눠 먹었다",
    ]
    item = {
        "id": "document-{}".format(index),
        "url": "https://blog.naver.com/reviewer{}/{}".format(index, 1000 + index),
        "title": "버터떡 방문 기록 {}".format(index),
        "text": experiences[index % len(experiences)],
        "published_at": (TODAY - timedelta(days=age)).isoformat(),
        "collected_at": TODAY.isoformat(),
        "publisher": "방문자 {}".format(index),
        "publisher_id": "naver-blog:reviewer{}".format(index),
        "source_type": "consumer",
        "is_promotional": False,
    }
    item.update(updates)
    return item


class InformationWindowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)
        self.record = {"id": "butter", "name": "버터떡", "industry": INDUSTRY,
                       "status": "candidate"}

    def result(self, documents, today=TODAY):
        return classify_signal(self.record, INDUSTRY, self.data, today, documents=documents)

    def save_documents(self, relative, documents):
        path = self.data / relative / (INDUSTRY + ".json")
        write_json(path, {"industry": INDUSTRY, "documents": documents})
        return path

    def test_both_calendar_windows_have_inclusive_boundaries(self):
        docs = [document(index, age) for index, age in enumerate([0, 6, 7, 29, 30])]
        result = self.result(docs)
        information, signal = result["information_basis"], result["signal_basis"]
        self.assertEqual((information["window_start"], information["window_end"]),
                         ("2026-08-12", "2026-09-10"))
        self.assertEqual((signal["window_start"], signal["window_end"]),
                         ("2026-09-04", "2026-09-10"))
        self.assertEqual((information["information_count"], signal["information_count"]), (4, 2))
        self.assertEqual(len(information["daily_counts"]), 30)
        self.assertEqual(len(signal["daily_counts"]), 7)
        self.assertEqual(sum(row["count"] for row in information["daily_counts"]), 4)
        self.assertEqual(result["signal_status"], "watch")

    def test_historical_volume_cannot_promote_or_change_the_seven_day_basis(self):
        for count, expected in [(0, "watch"), (2, "watch"), (3, "steady"), (7, "rising")]:
            with self.subTest(recent_count=count):
                recent = [document(index, index % 7) for index in range(count)]
                old = [document(20 + index, 8 + index) for index in range(9)]
                baseline = self.result(recent)
                expanded = self.result(recent + old)
                self.assertEqual(expanded["signal_status"], expected)
                for key in ("signal_status", "signal_label", "signal_reason", "signal_basis"):
                    self.assertEqual(expanded[key], baseline[key])
                self.assertEqual(expanded["information_basis"]["information_count"], count + 9)

    def test_future_undated_and_wrong_industry_documents_do_not_count_in_either_window(self):
        docs = [document(0, 10), document(1, 1, published_at=""),
                document(2, 2, published_at="invalid"), document(3, -1),
                document(4, 0, collected_at="2026-09-11"),
                document(5, 3, industry="restaurant"),
                document(6, 4, title="다른 메뉴", text="버섯 수프를 먹어 봤다")]
        result = self.result(docs)
        self.assertEqual(result["information_basis"]["information_count"], 1)
        self.assertEqual(result["signal_basis"]["information_count"], 0)

    def test_thirty_day_copies_count_once_while_distinct_same_author_posts_are_separate(self):
        body = ("가나식품이 버터떡 신제품을 출시했다. 쌀가루와 발효 버터를 활용해 "
                "고객 취향을 반영한 포장 구성을 준비했다. 관계자는 제품 품질을 "
                "지속적으로 높여 나가며 전국 매장에 새 상품을 공급한다고 밝혔다.")
        releases = [document(index, 12 + index, source_type="news", title="버터떡 신제품 발표",
                             text=body, url="https://paper{}.example/release".format(index))
                    for index in range(3)]
        distinct = [document(5 + index, 20 + index,
                             url="https://blog.naver.com/sharedauthor/{}".format(100 + index))
                    for index in range(2)]
        basis = self.result(releases + distinct)["information_basis"]
        self.assertEqual(basis["information_count"], 3)
        self.assertEqual(basis["source_count"], 2)
        self.assertEqual(basis["duplicate_count"], 2)
        self.assertEqual(basis["matched_document_count"], 5)
        self.assertEqual(sorted(len(row["grouped_urls"]) for row in basis["sources"]), [1, 1, 3])

    def test_display_lists_every_independent_source_newest_first_and_marks_actual_signal_sources(self):
        docs = [document(index, age) for index, age in enumerate([29, 7, 0, 6, 10, 3])]
        result = self.result(docs)
        sources = result["information_basis"]["sources"]
        self.assertEqual(len(sources), 6)
        days = [source["published_at"] for source in sources]
        self.assertEqual(days, sorted(days, reverse=True))
        signal_urls = {source["url"] for source in result["signal_basis"]["sources"]}
        self.assertEqual(len(signal_urls), 3)
        for source in sources:
            self.assertIs(source["used_for_signal"], source["url"] in signal_urls)

    def test_copy_before_seven_day_boundary_does_not_remove_the_current_signal_item(self):
        body = ("가나식품은 버터떡 신제품을 출시하며 전국 매장의 디저트 판매를 확대한다. "
                "쌀가루와 발효 버터를 활용한 제품이며 포장 디자인도 함께 개선했다.")
        old = document(0, 10, source_type="news", title="버터떡 신제품 출시", text=body)
        recent = document(1, 2, source_type="news", title="버터떡 신제품 출시", text=body)
        result = self.result([old, recent])
        self.assertEqual(result["information_basis"]["information_count"], 1)
        self.assertEqual(result["signal_basis"]["information_count"], 1)
        self.assertEqual(result["signal_basis"]["sources"][0]["url"], recent["url"])
        signal_urls = {source["url"] for source in result["signal_basis"]["sources"]}
        for source in result["information_basis"]["sources"]:
            self.assertIs(source["used_for_signal"], source["url"] in signal_urls)

    def test_journals_between_eight_and_thirty_days_are_loaded_without_a_corpus(self):
        first = document(0, 29, collected_at="2026-08-12")
        second = document(1, 10, collected_at="2026-08-31")
        self.save_documents("information/2026-08-12", [first])
        self.save_documents("information/2026-08-31", [second])
        self.save_documents("information/2026-08-11", [document(2, 30)])
        docs = load_information_documents(INDUSTRY, self.data, TODAY)
        self.assertEqual({doc["id"] for doc in docs}, {first["id"], second["id"]})
        result = self.result(docs)
        self.assertEqual(result["information_basis"]["information_count"], 2)
        self.assertEqual(result["signal_basis"]["information_count"], 0)

    def test_api_exposes_both_windows_and_rolls_counts_without_altering_saved_sources(self):
        docs = [document(index, age) for index, age in enumerate([29, 6, 5, 0])]
        raw_path = self.save_documents("corpus/2026-09-10", docs)
        state_path = latest_path(self.data, INDUSTRY)
        write_json(state_path, {"records": [self.record]})
        before_raw, before_state = raw_path.read_bytes(), state_path.read_bytes()
        with patch.dict("os.environ", {}, clear=True), patch("socket.create_connection") as connect:
            first = market_payload(INDUSTRY, self.data, datetime(2026, 9, 10, 8, tzinfo=KST))
            next_day = market_payload(INDUSTRY, self.data, datetime(2026, 9, 11, 8, tzinfo=KST))
        connect.assert_not_called()
        self.assertEqual(first["summary"]["information_window_start"], "2026-08-12")
        self.assertEqual(first["summary"]["information_window_end"], "2026-09-10")
        self.assertEqual(first["summary"]["signal_window_start"], "2026-09-04")
        first_item, next_item = first["items"][0], next_day["items"][0]
        self.assertEqual(first_item["information_basis"]["information_count"], 4)
        self.assertEqual(next_item["information_basis"]["information_count"], 3)
        self.assertEqual((first_item["signal_status"], next_item["signal_status"]), ("steady", "watch"))
        self.assertEqual(next_item["signal_basis"]["information_count"], 2)
        self.assertEqual(raw_path.read_bytes(), before_raw)
        self.assertEqual(state_path.read_bytes(), before_state)

    def test_saved_refresh_persists_thirty_day_display_but_history_keeps_seven_day_counts(self):
        docs = [document(index, age) for index, age in enumerate([29, 6, 5, 0])]
        raw_path = self.save_documents("corpus/2026-09-10", docs)
        original = raw_path.read_bytes()
        state = {"records": [self.record]}
        snapshot = apply_signal_snapshot(state, INDUSTRY, self.data, TODAY, documents=docs)
        self.assertEqual(snapshot["records"][0]["information_basis"]["information_count"], 4)
        self.assertEqual(snapshot["records"][0]["signal_history"][0]["information_count"], 3)
        self.assertNotIn("information_basis", state["records"][0])
        write_json(latest_path(self.data, INDUSTRY), snapshot)
        with patch.dict("os.environ", {}, clear=True), patch("socket.create_connection") as connect, \
                patch("server.trend_pipeline.rolling_market.now_kst",
                      return_value=datetime(2026, 9, 11, 8, tzinfo=KST)):
            report = refresh_saved_signals(TODAY + timedelta(days=1), self.data, [INDUSTRY])
        connect.assert_not_called()
        self.assertEqual(report["network_requests"], 0)
        saved = read_json(latest_path(self.data, INDUSTRY))
        self.assertEqual(saved["information_summary"], {"window_days": 30,
                         "window_start": "2026-08-13", "window_end": "2026-09-11"})
        item = saved["records"][0]
        self.assertEqual(item["information_basis"]["information_count"], 3)
        self.assertEqual(item["information_basis"]["window_start"], "2026-08-13")
        self.assertEqual(item["signal_status"], "watch")
        self.assertEqual([entry["information_count"] for entry in item["signal_history"]], [3, 2])
        self.assertEqual(item["signal_history"][-1]["window_start"], "2026-09-05")
        self.assertEqual(read_json(self.data / "history/2026-09-11/cafe-dessert.json"), saved)
        self.assertEqual(raw_path.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
