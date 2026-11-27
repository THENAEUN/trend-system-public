from copy import deepcopy
from datetime import date, datetime
from pathlib import Path
import tempfile
import unittest

from server.trend_pipeline.topics import coalesce_topics
from server.trend_pipeline.rolling_market import apply_signal_snapshot
from server.trend_pipeline.storage import KST, market_payload, latest_path, write_json
from server.trend_pipeline.run_daily import _evaluate
from server.trend_pipeline.signals import classify_signal


def topic(name, identity, industry="cafe-dessert", **fields):
    return {"id": identity, "name": name, "industry": industry, "status": "candidate",
            "aliases": [], "evidence": [], **fields}


class TopicConsolidationTests(unittest.TestCase):
    def test_combined_label_and_simple_name_become_one_stable_keyword(self):
        rows = [topic("버터떡·버터모찌", "compound", aliases=["상하이 버터떡"]),
                topic("버터떡", "canonical")]
        original = deepcopy(rows)
        result = coalesce_topics(rows)
        self.assertEqual(len(result), 1)
        self.assertEqual((result[0]["name"], result[0]["id"]), ("버터떡", "canonical"))
        self.assertTrue({"버터모찌", "상하이 버터떡", "버터떡·버터모찌"}.issubset(result[0]["aliases"]))
        self.assertEqual(result[0]["merged_topic_ids"], ["compound"])
        self.assertEqual(coalesce_topics(result), result)
        self.assertEqual(rows, original)

    def test_shared_words_and_broad_aliases_do_not_merge_distinct_topics(self):
        rows = [topic("모찌 디저트", "a", aliases=["모찌"]), topic("모찌·찹쌀 도넛", "b"),
                topic("두바이 초콜릿", "c"), topic("두바이풍 피스타치오·카다이프 쫀득 디저트", "d"),
                topic("청귤 커피·티 음료", "e"), topic("청귤 아이스크림·케이크 디저트", "f")]
        self.assertEqual(coalesce_topics(rows), rows)

    def test_sector_specific_keywords_and_archived_records_stay_separate(self):
        rows = [topic("한달살기", "a", "accommodation"), topic("한달살기", "b", "experience"),
                topic("버터떡", "c", status="archived"), topic("버터떡·버터모찌", "d")]
        self.assertEqual(coalesce_topics(rows), rows)

    def test_whole_name_normalization_does_not_merge_two_separate_component_topics(self):
        rows = [topic("버터 떡", "a"), topic("버터떡", "b")]
        self.assertEqual(len(coalesce_topics(rows)), 1)
        separate = [topic("말차라떼", "m"), topic("초코라떼", "c"), topic("말차라떼·초코라떼", "mixed")]
        self.assertEqual(coalesce_topics(separate), separate)

    def test_merged_keyword_recounts_union_of_documents_instead_of_adding_cached_counts(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            rows = [topic("버터떡", "canonical", signal_basis={"information_count": 99}),
                    topic("버터떡·버터모찌", "compound", aliases=["상하이 버터떡"],
                          signal_basis={"information_count": 88})]
            documents = [{"id": "d" + str(i), "url": "https://blog.naver.com/writer%d/100" % i,
                          "title": text, "text": text, "published_at": "2026-09-10",
                          "publisher_id": "naver-blog:writer%d" % i, "source_type": "consumer"}
                         for i, text in enumerate(["버터떡을 사 왔어요", "버터모찌 먹어본 후기", "상하이 버터떡과 버터모찌 후기"])]
            write_json(path / "corpus/2026-09-10/cafe-dessert.json", {"documents": documents})
            write_json(latest_path(path, "cafe-dessert"), {"records": rows})
            response = market_payload("cafe-dessert", path, datetime(2026, 9, 10, 10, tzinfo=KST))
            self.assertEqual(response["summary"]["item_count"], 1)
            self.assertEqual(response["hidden_count"], 0)
            result = response["items"][0]
            self.assertEqual(result["signal_basis"]["information_count"], 3)
            self.assertEqual(result["signal_status"], "steady")
            self.assertEqual(len(result["signal_basis"]["sources"]), 3)
            saved = apply_signal_snapshot({"records": rows}, "cafe-dessert", path, date(2026, 9, 10), documents)
            self.assertEqual(saved["signal_summary"]["counts"], {"rising": 0, "steady": 1, "watch": 0})
            self.assertEqual(len(saved["records"]), 1)

    def test_identity_survives_daily_rebuild_and_changed_model_aliases(self):
        merged = coalesce_topics([topic("버터떡", "canonical"), topic("버터떡·버터모찌", "old")])
        rebuilt = _evaluate("cafe-dessert", date(2026, 9, 10),
                            [topic("버터떡", "canonical", aliases_reviewed=True)], merged, {"canonical"}, True)
        self.assertIn("버터모찌", rebuilt[0]["topic_identity_names"])
        counted = classify_signal(rebuilt[0], "cafe-dessert", "/unused", date(2026, 9, 10), documents=[
            {"id": "source", "url": "https://blog.naver.com/someone/100", "title": "버터모찌 후기",
             "text": "버터모찌를 주문했어요", "published_at": "2026-09-10", "source_type": "consumer"}])
        self.assertEqual(counted["signal_basis"]["information_count"], 1)
        result = coalesce_topics(rebuilt + [topic("버터모찌", "rediscovered")])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["id"], "canonical")
        self.assertEqual(set(result[0]["merged_topic_ids"]), {"old", "rediscovered"})


if __name__ == "__main__":
    unittest.main()
