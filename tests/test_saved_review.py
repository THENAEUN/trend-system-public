from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from server.trend_pipeline import saved_review as audit
from server.trend_pipeline.corpus import merge_documents
from server.trend_pipeline.lifecycle import evaluate_industry
from server.trend_pipeline.market_research import grounded_reviews, quality_report
from server.trend_pipeline.storage import INDUSTRIES, latest_path, read_json, write_json
from tests.test_market_research import DAY, doc, review


class SavedReviewTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)
        self.rows, self.documents = {}, {}
        for number, industry in enumerate(INDUSTRIES):
            documents = merge_documents([doc(number * 10 + i, i * 4) for i in range(3)])
            self.documents[industry] = documents
            candidate = {"name": "말차 라떼", "aliases": []}
            judged = review([d["id"] for d in documents])
            rows, names = grounded_reviews([judged], [candidate], documents, DAY)
            records = evaluate_industry(industry, DAY, rows, [], True)
            self.rows[industry] = deepcopy(records)
            quality = quality_report(documents, DAY, [candidate], records, names, [], [])
            write_json(latest_path(self.data, industry), {"industry": industry, "records": records,
                       "analysis_date": DAY.isoformat(), "quality": quality, "run": {}})
            write_json(self.data / "corpus" / DAY.isoformat() / (industry + ".json"),
                       {"analysis_date": DAY.isoformat(), "documents": documents, "queries": []})
            write_json(self.data / "assessments" / DAY.isoformat() / (industry + ".json"),
                       {"candidates": [candidate], "assessed": rows, "reviewed_names": sorted(names), "quality": quality})

    def test_shared_audit_batches_four_and_cannot_mix_industry_sources_or_keep_old_positive(self):
        def respond(stage, prompt, config):
            self.assertEqual(config["model"], "gpt-5.4")
            self.assertEqual(config["reasoning_effort"], "medium")
            reviews = []
            payload = json.loads(prompt.split("검수 자료: ", 1)[1])
            self.assertLessEqual(len(payload["cases"]), 4)
            for case in payload["cases"]:
                industry = case["industry"]
                item = review([d["id"] for d in self.documents[industry]], "insufficient")
                item["name"] = case["case_id"]
                # A real source from another industry is still inadmissible.
                item["evidence"].append(review(["doc999"])["evidence"][0])
                reviews.append(item)
            return {"reviews": reviews}, {"usage": {}, "schema_version": audit.provider.SCHEMA_VERSION}, set()
        with patch.object(audit.provider, "_request", side_effect=respond) as request:
            report = audit.review_saved_markets(DAY, self.data, max_requests=2)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(report["requests_used"], 2)
        for industry in INDUSTRIES:
            state = read_json(latest_path(self.data, industry))
            self.assertEqual(state["records"][0]["status"], "candidate")
            self.assertEqual(state["records"][0]["metrics"]["recent_source_count"], 0)
            corpus = read_json(self.data / "corpus" / DAY.isoformat() / (industry + ".json"))
            self.assertEqual({d["id"] for d in corpus["documents"]}, {d["id"] for d in self.documents[industry]})

    def test_unknown_extra_topic_cannot_trigger_paid_request(self):
        with patch.object(audit.provider, "_request") as request:
            with self.assertRaises(ValueError):
                audit.review_saved_markets(DAY, self.data, extra_topics=["cafe-dessert:없는 항목"])
        request.assert_not_called()

    def test_balanced_rediscovery_uses_mini_then_strong_review_under_shared_budget(self):
        def discover(industry, day, documents, config):
            self.assertEqual(config["model"], "gpt-5.4-mini")
            return {"candidates": [{"name": "말차 라떼", "aliases": []}], "usage": {}}
        def judge(industry, day, candidates, documents, config):
            self.assertEqual(config["model"], "gpt-5.4")
            return {"reviews": [review([d["id"] for d in documents])], "usage": {}}
        with patch.object(audit.provider, "discover", side_effect=discover), patch.object(audit.provider, "judge", side_effect=judge):
            result = audit.review_saved_markets(DAY, self.data, max_requests=2, rediscover_industry="accommodation")
        self.assertEqual(result["requests_used"], 2)
        self.assertEqual(result["industries"]["accommodation"]["reviewed"], 1)
