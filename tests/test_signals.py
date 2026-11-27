from datetime import date, timedelta
import json
from pathlib import Path
import tempfile
import unittest

from server.trend_pipeline.signals import classify_signal, load_information_documents

TODAY = date(2026, 9, 8)
NAME = "버터떡"
INDUSTRY = "cafe-dessert"


def document(index, day=None, **updates):
    day = day or TODAY - timedelta(days=index % 7)
    experiences = ["우유와 함께 먹었더니 고소해서 좋았다", "따뜻할 때 먹어봤는데 부드러운 식감이었다",
                   "아침에 직접 구매하고 커피와 함께 즐겼다", "퇴근길에 주문했는데 겉이 바삭했다",
                   "친구와 방문했더니 작은 포장 상자에 담아 줬다", "주말 나들이에서 먹어본 솔직한 후기다",
                   "오븐에서 갓 구운 제품을 맛봤는데 버터 향이 진했다", "오후에 들러 주문해 봤고 남은 것은 포장했다",
                   "집 근처 매장에 다녀왔고 간단한 간식으로 먹었다"]
    result = {"id": "doc_{}".format(index), "url": "https://blog.naver.com/author{}/12345".format(index),
              "title": "버터떡 후기 {}".format(index), "text": "버터떡 " + experiences[index % len(experiences)],
              "published_at": day.isoformat(), "collected_at": TODAY.isoformat(),
              "publisher_id": "naver-blog:author{}".format(index), "source_type": "consumer",
              "publisher": "방문자 {}".format(index), "is_promotional": False}
    result.update(updates)
    return result


class RollingInformationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name) / "daily_market"
        self.record = {"name": NAME, "industry": INDUSTRY, "status": "candidate"}

    def result(self, docs=None, **kwargs):
        return classify_signal(kwargs.get("record", self.record), kwargs.get("industry", INDUSTRY),
                               kwargs.get("data_dir", self.data), kwargs.get("today", TODAY), documents=docs)

    def save(self, path, documents, **extra):
        target = self.data / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(dict(documents=documents, **extra), ensure_ascii=False), encoding="utf-8")

    def test_count_thresholds_and_all_counted_sources(self):
        for count, expected in [(0, "watch"), (1, "watch"), (2, "watch"), (3, "steady"),
                                (6, "steady"), (7, "rising"), (9, "rising")]:
            with self.subTest(count=count):
                result = self.result([document(i) for i in range(count)])
                self.assertEqual(result["signal_status"], expected)
                self.assertEqual(result["signal_basis"]["information_count"], count)
                self.assertEqual(len(result["signal_basis"]["sources"]), count)
                self.assertEqual(sum(x["count"] for x in result["signal_basis"]["daily_counts"]), count)

    def test_window_is_september_two_to_eight_and_rolls_without_research(self):
        docs = [document(0, date(2026, 9, 2)), document(1, date(2026, 9, 3)), document(2, date(2026, 9, 8)),
                document(3, date(2026, 9, 1)), document(4, date(2026, 9, 9))]
        result = self.result(docs)
        self.assertEqual(result["signal_status"], "steady")
        self.assertEqual(result["signal_basis"]["window_start"], "2026-09-02")
        self.assertEqual(result["signal_basis"]["window_end"], "2026-09-08")
        self.assertEqual(result["signal_basis"]["information_count"], 3)
        tomorrow = self.result(docs, today=date(2026, 9, 9))
        self.assertEqual(tomorrow["signal_basis"]["information_count"], 3)
        self.assertEqual([x["published_at"] for x in tomorrow["signal_basis"]["sources"]],
                         ["2026-09-03", "2026-09-08", "2026-09-09"])

    def test_collection_date_does_not_make_old_or_undated_information_new(self):
        docs = [document(0, date(2026, 8, 1)), document(1, published_at=""),
                document(2, published_at="invalid"), document(3, collected_at="2026-09-09")]
        result = self.result(docs)
        self.assertEqual(result["signal_basis"]["information_count"], 0)
        self.assertIn("항목을 유지", result["signal_reason"])
        self.assertEqual(self.record["status"], "candidate")

    def test_seven_same_day_items_are_not_rising(self):
        result = self.result([document(i, TODAY) for i in range(7)])
        self.assertEqual(result["signal_status"], "watch")
        self.assertEqual(result["signal_basis"]["appearance_days"], 1)
        self.assertIn("하루", result["signal_reason"])

    def test_seven_items_over_two_days_are_enough(self):
        result = self.result([document(i, TODAY - timedelta(days=i % 2)) for i in range(7)])
        self.assertEqual(result["signal_status"], "rising")
        self.assertEqual(result["signal_basis"]["appearance_days"], 2)

    def test_three_mentions_do_not_require_a_second_day_or_reviews(self):
        docs = [document(i, TODAY, source_type="news", text="버터떡 " + detail) for i, detail in enumerate([
            "곡성의 디저트 소비 현황을 조사한 내용과 가격 분석", "서울 지역 매장에서 이뤄진 품질 관리 심층 인터뷰",
            "부산 베이커리 업계의 원재료 공급망과 생산 공정 해설"])]
        self.assertEqual(self.result(docs)["signal_status"], "steady")

    def test_single_brand_announcement_only_is_observation_even_from_many_publishers(self):
        docs = [document(i, TODAY - timedelta(days=i * 2), source_type="news", business_name="단일카페", text="버터떡 " + detail)
                for i, detail in enumerate(["단일카페가 신제품을 출시하고 제조 공정의 새로운 방식을 공개했다",
                                            "단일카페의 신규 포장 디자인과 가격에 관한 신메뉴 기획 인터뷰",
                                            "단일카페는 구매 고객을 위한 적립 프로그램을 신제품 출시와 함께 발표했다"])]
        result = self.result(docs)
        self.assertEqual(result["signal_basis"]["information_count"], 3)
        self.assertEqual(result["signal_status"], "watch")
        self.assertIn("한 사업자", result["signal_reason"])

    def test_multiple_businesses_or_independent_firsthand_reviews_establish_spread(self):
        docs = [document(i, source_type="news", business_name="회사{}".format(i % 2)) for i in range(7)]
        result = self.result(docs)
        self.assertEqual(result["signal_status"], "rising")
        self.assertEqual(result["signal_basis"]["business_count"], 2)
        self.assertEqual(result["signal_basis"]["consumer_review_count"], 0)
        unknown = [document(i, source_type="news") for i in range(7)]
        result = self.result(unknown)
        self.assertEqual(result["signal_status"], "watch")
        self.assertEqual(result["signal_basis"]["business_count"], 0)
        self.assertIn("확산 근거", result["signal_reason"])

    def test_known_names_do_not_turn_newspaper_publishers_into_brands(self):
        docs = [document(i, source_type="news", text=document(i)["text"] + (" 스타벅스 판매" if i % 2 else " 투썸플레이스 판매"))
                for i in range(7)]
        result = self.result(docs)
        self.assertEqual(result["signal_status"], "rising")
        self.assertEqual(result["signal_basis"]["business_count"], 2)

    def test_promotional_reviews_and_generic_blog_introductions_do_not_prove_spread(self):
        for updates in ({"is_promotional": True}, {"text": "버터떡 인기 메뉴 소개와 레시피 알아보기"}):
            docs = [document(i, **updates) for i in range(7)]
            result = self.result(docs)
            self.assertEqual(result["signal_status"], "watch")
            self.assertEqual(result["signal_basis"]["consumer_review_count"], 0)

    def test_urls_tracking_links_origins_and_mobile_naver_links_count_once(self):
        original = document(0)
        copies = [original, dict(original, id="copy", url=original["url"] + "?utm_source=copy"),
                  dict(original, id="mobile", url=original["url"].replace("blog.naver", "m.blog.naver")),
                  document(1, originallink=original["url"])]
        result = self.result(copies)
        self.assertEqual(result["signal_basis"]["information_count"], 1)
        self.assertEqual(result["signal_basis"]["duplicate_count"], 3)

    def test_same_author_different_information_counts_separately(self):
        docs = [document(i, url="https://blog.naver.com/sameauthor/{}".format(100 + i),
                         publisher_id="different_untrusted_metadata_{}".format(i)) for i in range(7)]
        result = self.result(docs)
        self.assertEqual(result["signal_basis"]["information_count"], 7)
        self.assertEqual(result["signal_basis"]["source_count"], 1)
        self.assertEqual(result["signal_basis"]["consumer_review_count"], 1)
        self.assertEqual(result["signal_status"], "watch")

    def test_same_press_release_with_changed_attribution_counts_once(self):
        body = "버터떡 판매 확대를 위해 다음 달부터 전국 매장에서 새로운 제품을 선보인다. 쌀가루와 발효 버터를 활용한 상품으로 소비자 편의와 다양한 취향을 반영한 포장 구성도 함께 준비했다. 관계자는 제품 품질을 지속적으로 높여 나갈 계획이라고 밝혔다."
        docs = [document(i, source_type="news", title="{} 신제품 버터떡 출시 소식".format(brand),
                         text=brand + " " + body, publisher_id="paper{}".format(i))
                for i, brand in enumerate(["가나식품", "가나푸드", "가나컴퍼니"])]
        result = self.result(docs)
        self.assertEqual(result["signal_basis"]["information_count"], 1)
        self.assertEqual(len(result["signal_basis"]["sources"][0]["grouped_urls"]), 3)

    def test_short_identical_review_titles_do_not_merge_distinct_experiences(self):
        docs = [document(i, title="버터떡 내돈내산 후기") for i in range(7)]
        self.assertEqual(self.result(docs)["signal_status"], "rising")

    def test_same_day_speaker_statement_is_one_origin_with_different_excerpts(self):
        record = {"name": "드론쇼", "industry": "festival"}
        docs = [document(0, TODAY, source_type="news", title="전영옥 시의원 드론쇼 키워야",
                         text="전영옥 시의원은 대표 야간관광 육성을 강조했다. 드론쇼 동선 개선이 필요하다."),
                document(1, TODAY, source_type="news", title="당진시의회 소식",
                         text="당진시의회 전영옥 의원이 드론쇼를 대표 브랜드로 키워야 한다고 했다. 상권 연계 분석을 제안했다.")]
        result = self.result(docs, record=record, industry="festival")
        self.assertEqual(result["signal_basis"]["information_count"], 1)

    def test_same_named_product_release_across_roundup_excerpts_counts_once(self):
        record = dict(self.record, name="요거트 찹쌀떡")
        snippets = ["CU 신제품 출시. 한정선의 대표 메뉴인 요거트 찹쌀떡을 냉동 디저트로 재해석했다. GS25는 정식 출시에 앞서 발표했다.",
                    "GS25, '한정선 요거트 찹쌀떡' 단독 출시. 가격은 3900원이다.",
                    "세븐일레븐 디저트 소개. 이번에 출시하는 신상품은 한정선 대표 메뉴 '요거트 찹쌀떡'이다."]
        docs = [document(i, TODAY, title="편의점 소식 {}".format(i), source_type="news", text=body)
                for i, body in enumerate(snippets)]
        self.assertEqual(self.result(docs, record=record)["signal_basis"]["information_count"], 1)

    def test_premerged_syndicated_urls_do_not_count_an_alias_again(self):
        first, second = document(0), document(1)
        first["syndicated_urls"] = [second["url"]]
        result = self.result([first, second])
        self.assertEqual(result["signal_basis"]["information_count"], 1)

    def test_alias_matches_but_old_evidence_id_cannot_bypass_relevance(self):
        record = dict(self.record, name="버터떡·버터모찌", aliases=["버터 떡"],
                      evidence=[{"document_id": "doc_2", "verified": False, "polarity": "neutral"}])
        docs = [document(0), document(1), document(2, title="방문 기록", text="해당 메뉴 이름은 생략한 후기")]
        result = self.result(docs, record=record)
        self.assertEqual(result["signal_basis"]["information_count"], 2)
        self.assertEqual(result["signal_status"], "watch")

    def test_irrelevant_missing_dates_and_wrong_industry_are_not_counted(self):
        docs = [document(0, title="휘낭시에", text="다른 디저트를 먹었음"), document(1, published_at=""),
                document(2, industry="restaurant")]
        self.assertEqual(self.result(docs)["signal_basis"]["information_count"], 0)
        for kwargs in ({"industry": "restaurant"}, {"record": dict(self.record, status="archived")}, {"today": "bad-date"}):
            self.assertEqual(self.result([document(3)], **kwargs)["signal_status"], "watch")

    def test_two_character_topic_does_not_match_inside_a_different_word(self):
        record = dict(self.record, name="우베")
        docs = [document(0, title="우베 후기", text="우베를 먹어 봤어요"),
                document(1, title="카우베리", text="카우베리를 먹었다")]
        self.assertEqual(self.result(docs, record=record)["signal_basis"]["information_count"], 1)

    def test_generic_festival_alias_requires_festival_context(self):
        record = {"name": "체험형 축제", "aliases": ["체험형"], "industry": "festival"}
        docs = [document(0, title="백화점 체험형 매장", text="백화점 체험형 공간에서 다녀온 경험"),
                document(1, title="직지문화축제", text="체험형 프로그램을 제공한다")]
        self.assertEqual(self.result(docs, record=record, industry="festival")["signal_basis"]["information_count"], 1)

    def test_category_descriptor_and_unrelated_roundup_brands_do_not_certify_adoption(self):
        record = dict(self.record, name="과일 찹쌀떡")
        docs = [document(0, title="요거트 신제품", text="과일 찹쌀떡 브랜드 한정선이 요거트 아이스를 출시했다")]
        self.assertEqual(self.result(docs, record=record)["signal_basis"]["information_count"], 0)
        docs = [document(i, title="CU와 세븐일레븐 소식. 버터떡 인기", text="CU 신제품 과자 소개. 세븐일레븐 샌드위치 기획. " + document(i)["text"])
                for i in range(7)]
        result = self.result(docs)
        self.assertEqual(result["signal_basis"]["business_count"], 0)
        self.assertEqual(result["signal_status"], "rising")

    def test_distinct_named_events_are_distribution_and_one_release_is_one_item(self):
        record = {"name": "드론쇼", "industry": "festival"}
        docs = [document(i, title=event + " 드론쇼", source_type="news", text=event + " 드론쇼 " + document(i)["text"])
                for i, event in enumerate(["무주반딧불축제", "신정호별빛축제", "천안K컬처박람회", "한강빛축제",
                                           "보령해변축제", "안동탈춤축제", "진주유등축제"])]
        result = self.result(docs, record=record, industry="festival")
        self.assertEqual(result["signal_status"], "rising")
        self.assertEqual(result["signal_basis"]["business_count"], 7)
        releases = [document(0, TODAY, title="고성공룡엑스포 체험형 축제로 변신", source_type="news",
                             text="고성공룡엑스포가 체험형 축제로 바뀐다. 9월22일 개막하며 다양한 프로그램을 운영한다."),
                    document(1, TODAY, title="경남고성공룡세계엑스포, 새 운영 방향", source_type="news",
                             text="경남고성공룡세계엑스포가 체험형 축제로 전환한다. 공룡 퍼레이드와 야간 프로그램이 강화된다.")]
        record = {"name": "체험형 축제", "industry": "festival"}
        self.assertEqual(self.result(releases, record=record, industry="festival")["signal_basis"]["information_count"], 1)

    def test_shared_loader_merges_latest_snapshot_and_daily_journal_with_no_date_refresh(self):
        old = document(0, date(2026, 8, 1))
        self.save("corpus/2026-09-07/" + INDUSTRY + ".json", [old, document(1)])
        self.save("corpus/2026-09-06/" + INDUSTRY + ".json", [document(8)])
        self.save("corpus/2026-09-09/" + INDUSTRY + ".json", [document(9)])
        self.save("information/2026-09-08/" + INDUSTRY + ".json", [dict(old, published_at="2026-09-08"), document(2), document(3)])
        loaded = load_information_documents(INDUSTRY, self.data, TODAY)
        self.assertEqual(len(loaded), 4)
        self.assertEqual(self.result()["signal_basis"]["information_count"], 3)
        self.assertEqual(next(d for d in loaded if d["id"] == old["id"])["published_at"], "2026-08-01")
        self.assertEqual(load_information_documents(INDUSTRY, self.data.parent / "isolated", TODAY), [])

    def test_google_archives_are_not_required_or_used(self):
        target = self.data / "signals" / (INDUSTRY + "_google_trends_2026-09-08.json")
        target.parent.mkdir(parents=True)
        target.write_text('{"candidates":[{"candidate":"버터떡","trendStatus":"rising"}]}', encoding="utf-8")
        result = self.result([])
        self.assertEqual(result["signal_status"], "watch")
        self.assertEqual(result["signal_basis"]["kind"], "rolling_information")
        self.assertNotIn("change_percent", result["signal_basis"])
        self.assertEqual(self.result([document(i) for i in range(7)])["signal_status"], "rising")

    def test_published_timestamp_uses_korean_calendar_day(self):
        docs = [document(0, published_at="2026-09-01T16:00:00Z"), document(1, published_at="2026-09-08T16:00:00Z")]
        result = self.result(docs)
        self.assertEqual(result["signal_basis"]["information_count"], 1)
        self.assertEqual(result["signal_basis"]["sources"][0]["published_at"], "2026-09-02")


if __name__ == "__main__":
    unittest.main()
