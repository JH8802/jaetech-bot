import json
import os
import sys
import tempfile
import unittest

os.environ["BLOGDEX_MOCK"] = "1"
os.environ.setdefault("BLOGDEX_DB", os.path.join(tempfile.mkdtemp(), "test.db"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as A  # noqa: E402

import invest_guard
import market
import news
import postprocess as pp
import prompts

NAVER_HTML = '''<html><head><title>x</title><meta property="og:title" content="미 연준, 금리 동결">
<meta property="og:article:author" content="연합뉴스 | 네이버"></head><body>
<header><p>메뉴 메뉴 메뉴 메뉴 메뉴 메뉴 메뉴 메뉴 메뉴 메뉴 메뉴 메뉴</p></header>
<span data-date-time="2026-10-19 08:12:00"></span>
<article id="dic_area">미국 연방준비제도가 기준금리를 동결했다.<br>파월 의장은 "연내 인하 가능성"을 언급했다.<img src="a.jpg"><br>
<script>var a = 1;</script>나스닥은 1.2% 올랐다. 이 문장은 본문 길이를 채우기 위한 문장입니다.</article>
<div>관련 기사 광고 문구 관련 기사 광고 문구</div></body></html>'''


class NewsTest(unittest.TestCase):
    def test_parse_naver_article(self):
        a = news.parse_article(NAVER_HTML, "https://n.news.naver.com/article/001/1")
        self.assertEqual(a["title"], "미 연준, 금리 동결")
        self.assertEqual(a["source"], "연합뉴스")
        self.assertTrue(a["published"].startswith("2026-10-19"))
        self.assertIn("기준금리를 동결했다", a["text"])
        self.assertIn("나스닥은 1.2% 올랐다", a["text"])
        self.assertNotIn("var a", a["text"])
        self.assertNotIn("광고 문구", a["text"])

    def test_generic_site_uses_paragraphs_and_euc_kr(self):
        body = "<p>" + "경제 기사 문단입니다. " * 5 + "</p>"
        html = f'<html><head><meta charset="euc-kr"><title>제목</title></head><body>{body * 3}</body></html>'
        text = news._decode(html.encode("cp949"), "text/html")
        a = news.parse_article(text, "https://example.com/a")
        self.assertIn("경제 기사 문단입니다", a["text"])

    def test_url_check_rejects_bad_scheme_and_local(self):
        with self.assertRaises(news.FetchError):
            news.check_url("ftp://example.com")
        with self.assertRaises(news.FetchError):
            news.check_url("http://127.0.0.1/x")

    def test_read_news_list_limits(self):
        self.assertEqual(news.read_news_list(None), [])
        self.assertEqual(len(news.read_news_list([{"text": "a"}] * 7)), 7)  # 최대 7개
        with self.assertRaises(ValueError):
            news.read_news_list([{"text": "a"}] * 8)
        # 기사가 많으면 본문 합계가 MAX_NEWS_TOTAL 을 넘지 않게 기사당 길이를 나눠 줄임
        many = news.read_news_list([{"text": "가" * 9000}] * 7)
        self.assertLessEqual(sum(len(n["text"]) for n in many), news.MAX_NEWS_TOTAL)
        self.assertEqual(len(news.read_news_list([{"text": "가" * 9000}])[0]["text"]), news.MAX_TEXT)
        self.assertEqual(len(news.read_news_list([{"text": "본문", "title": "t"}, {"text": ""}])), 1)


class MarketTest(unittest.TestCase):
    CHART = {"chart": {"result": [{"meta": {"gmtoffset": 32400}, "timestamp": [1760900000, 1760986400, 1761072800],
                                   "indicators": {"quote": [{"close": [2600.0, None, 2613.0]}]}}]}}

    def test_parse_and_memo(self):
        q = market.parse_chart(self.CHART)
        self.assertAlmostEqual(q["pct"], 0.5)
        snap = market.fetch_snapshot(get_json=lambda url: self.CHART)
        memo = market.to_memo(snap)
        self.assertTrue(memo.startswith("[자동 시황 - "))
        self.assertIn("- 코스피 2,613.00 (+0.50%", memo)
        self.assertIn("원/달러 환율 2,613.0원", memo)

    def test_failures_are_listed(self):
        def boom(url):
            raise OSError("blocked")
        snap = market.fetch_snapshot(get_json=boom)
        self.assertEqual(snap["items"], [])
        self.assertEqual(len(snap["failed"]), len(market.SYMBOLS))


def _ts(y, mo, d, h, mi=0):
    from datetime import datetime, timezone
    return int(datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp())


class MarketLatestTest(unittest.TestCase):
    """2026-10-21 07:15(한국) 조회 상황: 한국 장은 10/20 종가, 미국은 현지 10/20 종가, 비트코인은 조회 시점 현재 값"""
    from datetime import datetime as _dt, timezone as _tz
    NOW = _dt(2026, 10, 20, 22, 15, tzinfo=_tz.utc)

    def chart(self, offset, bars, price=None, ptime=None):
        meta = {"gmtoffset": offset}
        if price is not None:
            meta.update(regularMarketPrice=price, regularMarketTime=ptime)
        return {"chart": {"result": [{"meta": meta, "timestamp": [t for t, _ in bars],
                                       "indicators": {"quote": [{"close": [c for _, c in bars]}]}}]}}

    def test_kospi_uses_latest_close_even_if_daily_bar_is_empty(self):
        # 일봉의 10/20 종가가 비어 있어도(None) 메타의 최신 값(10/20 15:30 KST)을 쓰고, 등락률은 10/19 종가 대비
        bars = [(_ts(2026, 10, 16, 0), 5600.0), (_ts(2026, 10, 19, 0), 5768.01), (_ts(2026, 10, 20, 0), None)]
        q = market.parse_chart(self.chart(32400, bars, 5800.0, _ts(2026, 10, 20, 6, 30)), self.NOW)
        self.assertEqual(q["close"], 5800.0)
        self.assertEqual(q["prev"], 5768.01)
        self.assertEqual(q["label"], "10/20 종가")

    def test_us_index_is_local_close(self):
        bars = [(_ts(2026, 10, 19, 13, 30), 7690.0), (_ts(2026, 10, 20, 13, 30), 7712.57)]
        q = market.parse_chart(self.chart(-14400, bars, 7712.57, _ts(2026, 10, 20, 20, 0)), self.NOW)
        self.assertEqual(q["label"], "현지 10/20 종가")
        self.assertEqual(q["prev"], 7690.0)

    def test_crypto_is_current_value(self):
        bars = [(_ts(2026, 10, 19, 0), 81000.0), (_ts(2026, 10, 20, 0), 82500.0)]
        q = market.parse_chart(self.chart(0, bars, 82920.0, _ts(2026, 10, 20, 22, 14)), self.NOW)
        self.assertEqual(q["label"], "10/21 07:14 현재")
        self.assertEqual(q["prev"], 81000.0)  # 오늘(UTC 10/20) 봉이 아니라 전날 종가 대비
        self.assertTrue(q["live"])

    def test_naver_wins_when_newer(self):
        stale = self.chart(32400, [(_ts(2026, 10, 16, 0), 5600.0), (_ts(2026, 10, 19, 0), 5768.01)], 5768.01, _ts(2026, 10, 19, 6, 30))
        naver = {"closePrice": "5,850.10", "fluctuationsRatio": "1.42", "localTradedAt": "2026-10-20T15:30:00+09:00", "marketStatus": "CLOSE"}

        def get(url):
            if "naver" in url:
                return naver
            if "%5EKS11" in url or "^KS11" in url:
                return stale
            raise OSError("skip")
        snap = market.fetch_snapshot(get_json=get, now=self.NOW)
        kospi = next(it for it in snap["items"] if it["name"] == "코스피")
        self.assertEqual(kospi["source"], "네이버 증권")
        self.assertEqual(kospi["label"], "10/20 종가")
        self.assertIn("코스피 5,850.10 (+1.42%, 10/20 종가)", market.to_memo(snap))
        self.assertIn("조회(한국 시간)", market.to_memo(snap))
        self.assertTrue(snap["fetched_at"].startswith("2026-10-21 07:15"))


class InvestFormatAndGuardTest(unittest.TestCase):
    RAW = ("요즘 시장이 불안해요. 그래도 원칙은 지킵니다! 나스닥이 1.2% 올랐다는 기사를 봤어요.\n\n1. 요즘 시장\n\n"
           "이 종목은 무조건 오릅니다. 지금이 기회라서 매수하세요. 저는 천천히 나눠 사려고 해요.\n\n"
           "한 줄 정리: 흔들려도 원칙대로 가려고요.\n\n#주식 #투자일기 #원칙 #시장 #마음")

    def test_one_sentence_per_line_and_source_block(self):
        news_list = [{"source": "연합뉴스", "title": "금리 동결", "published": "2026-10-19 08:12", "url": "https://x"}]
        body = pp.finalize("invest", self.RAW, None, [], news=news_list)["body"]
        self.assertIn("요즘 시장이 불안해요.\n그래도 원칙은 지킵니다!\n나스닥이 1.2% 올랐다는 기사를 봤어요.", body)
        paras = pp.split_paragraphs(body)
        self.assertTrue(paras[-2].startswith(pp.SOURCE_HEAD))
        self.assertIn("연합뉴스 「금리 동결」 (2026-10-19) https://x", paras[-2])
        # 다시 정리해도 참고 기사 문단은 하나뿐
        again = pp.finalize("invest", body, None, [], news=news_list)["body"]
        self.assertEqual(again.count(pp.SOURCE_HEAD), 1)

    def test_remove_violations_and_disclaimer(self):
        body = pp.finalize("invest", self.RAW, None, [])["body"]
        self.assertTrue(invest_guard.violations(body))
        cleaned, removed = invest_guard.remove_violations(body)
        self.assertEqual(len(removed), 2)
        self.assertEqual(invest_guard.violations(cleaned), [])
        self.assertIn("저는 천천히 나눠 사려고 해요.", cleaned)
        withd, added = invest_guard.ensure_disclaimer(cleaned)
        self.assertTrue(added)
        paras = pp.split_paragraphs(withd)
        i = next(i for i, p in enumerate(paras) if p.startswith("한 줄 정리"))
        self.assertIn(paras[i - 1], invest_guard.DISCLAIMERS)
        self.assertFalse(invest_guard.ensure_disclaimer(withd)[1])  # 이미 있으면 다시 넣지 않음

    def test_soft_context_does_not_hide_imperative(self):
        hits = invest_guard.violations("놓치지 않으려면 지금 매수하세요.")
        self.assertTrue(hits)
        self.assertEqual(invest_guard.violations("무조건 오른다고 단정하지 않습니다."), [])


class InvestOnlyFeaturesTest(unittest.TestCase):
    def test_hashtags_capped_at_five_for_invest_only(self):
        raw = "본문입니다.\n\n#a1 #a2 #a3 #a4 #a5 #a6 #a7 #a8"
        self.assertEqual(pp.finalize("invest", raw, None, [])["body"].split("\n\n")[-1].count("#"), 5)
        self.assertEqual(pp.finalize("info", raw, None, [])["body"].split("\n\n")[-1].count("#"), 8)
        import eval_style
        ev = eval_style.evaluate("invest", "본문입니다.\n\n#a1 #a2 #a3 #a4", [])
        tag = next(c for c in ev["checks"] if c["key"] == "hashtags")
        self.assertTrue(tag["ok"])
        self.assertEqual(tag["target"], "3~5개(중복 없음)")

    def test_generic_words_relaxed_only_in_invest(self):
        inv = prompts.build_system("invest", True, "strict")
        self.assertIn("일부러 없앨 필요는 없습니다", inv)
        self.assertNotIn("(1,000자당 3회 이하)", inv)
        self.assertIn("(1,000자당 3회 이하)", prompts.build_system("food", False, "strict"))

    def test_invest_images_use_their_own_rules(self):
        inv = prompts.build_system("invest", True, "strict", photo_count=2)
        self.assertIn("[이미지 자료 사용 규칙 - 투자 글]", inv)
        self.assertNotIn("[사진 사용 규칙]", inv)
        self.assertIs(prompts.vision_system("invest"), prompts.INVEST_VISION_SYSTEM)
        self.assertIs(prompts.vision_system("food"), prompts.VISION_SYSTEM)
        p = prompts.build_photo_analysis_prompt("invest", "제목", None, 2)
        self.assertIn("차트·그래프", p)
        self.assertNotIn("dish", p)
        self.assertIn("[이미지 자료", prompts.photo_block([{"n": 1, "category": "차트·그래프", "desc": "코스피 일봉"}], "invest"))
        import llm
        long_text = "가" * 500
        raw = '[{"n": 1, "category": "리포트·문서", "desc": "d", "text": "%s"}]' % long_text
        self.assertEqual(len(llm.parse_photo_notes(raw, 1, 1, text_max=400)[0]["text"]), 400)
        self.assertEqual(len(llm.parse_photo_notes(raw, 1)[0]["text"]), 100)


class InvestFlowTest(unittest.TestCase):
    def test_flows_have_different_shapes(self):
        self.assertGreaterEqual(len(prompts.INVEST_FLOWS), 5)
        blocks = {f: prompts.flow_block(f) for f in prompts.INVEST_FLOWS}
        for b in blocks.values():  # 고정 문체: 어느 흐름이든 소제목 없이
            self.assertIn("소제목: 쓰지 않음", b)
        self.assertIn("오늘의 한 줄", blocks["question"])
        up = prompts.build_article_prompt("invest", "t", [], "메모", None, flow="feeling")
        self.assertIn("[이번 글의 흐름 - 감정 고백형]", up)
        self.assertNotIn("[이번 글의 흐름", prompts.build_article_prompt("food", "t", [], "메모", None, flow="feeling"))

    def test_spec_no_longer_fixes_section_order(self):
        spec = prompts.KIND_SPECS["invest"]
        self.assertNotIn("'1. ' 요즘 내가 본 시장·뉴스", spec)
        self.assertIn("원인 → 생각 → 결론", spec)  # 메모 순서가 아니라 AI가 논리를 설계, 흐름은 시작·맺음만
        self.assertIn("시작 방식과 맺음 방식", prompts.flow_block("feeling"))

    def test_today_one_liner_and_label_less_ending(self):
        self.assertTrue(pp.ONE_LINER_RE.match("오늘의 한 줄: 흔들려도 괜찮아요."))
        body = "인트로입니다.\n\n1. 소제목\n\n본문입니다.\n\n결국 마음이 먼저라는 걸 배웠어요.\n\n#주식 #시장 #마음"
        out, added = invest_guard.ensure_disclaimer(body)
        paras = pp.split_paragraphs(out)
        self.assertTrue(added)
        self.assertIn(paras[-3], invest_guard.DISCLAIMERS)  # 라벨 없는 맺음 문장 바로 앞
        self.assertEqual(paras[-2], "결국 마음이 먼저라는 걸 배웠어요.")
        for d in invest_guard.DISCLAIMERS:  # 어떤 안내 문장이든 다시 넣지 않음
            self.assertTrue(invest_guard.DISCLAIMER_RE.search(d))

    def test_random_flow_differs_from_last(self):
        for _ in range(10):
            a = A.pick_invest_flow("random")
            b = A.pick_invest_flow("random")
            self.assertNotEqual(a, b)
        self.assertEqual(A.pick_invest_flow("diary"), "diary")
        self.assertEqual(A.pick_invest_flow("auto"), "ai")  # 자동: 원고 쓰기 직전에 AI가 메모를 읽고 고름

    def test_ai_picks_flow_from_memo(self):
        p = prompts.build_flow_pick_prompt("출근길에 계좌를 보다가 불안했다", [{"title": "금리 동결"}], None, last="feeling")
        self.assertIn("[글 흐름 고르기]", p)
        self.assertIn("금리 동결", p)
        self.assertIn("직전 글의 흐름은 feeling", p)
        for k in prompts.INVEST_FLOWS:
            self.assertIn(f"- {k}:", p)
        self.assertEqual(prompts.parse_flow_pick("question"), "question")
        self.assertEqual(prompts.parse_flow_pick("흐름: news 입니다"), "news")
        self.assertEqual(prompts.parse_flow_pick("모르겠어요"), "")
        from unittest import mock
        with mock.patch.object(A.llm, "ask_text", return_value="scene"):
            self.assertEqual(A.choose_flow_by_memo("출근길에", [], [], {}), ("scene", True))
        with mock.patch.object(A.llm, "ask_text", side_effect=RuntimeError("x")):  # 실패하면 무작위로
            flow, by_ai = A.choose_flow_by_memo("메모", [], [], {})
        self.assertIn(flow, prompts.INVEST_FLOWS)
        self.assertFalse(by_ai)


class ApiFlowTest(unittest.TestCase):
    def setUp(self):
        from unittest import mock
        patcher = mock.patch.dict(os.environ, {"BLOGDEX_MOCK": "1"})  # 다른 테스트가 환경을 바꿔도 샘플 모드로
        patcher.start()
        self.addCleanup(patcher.stop)
        self.app_mod = A
        self.c = A.app.test_client()

    def test_style_per_kind_falls_back_to_common(self):
        self.c.put("/api/style", json={"style_sample": "공통 말투"})
        self.c.put("/api/style", json={"scope": "invest", "style_sample": "투자 말투"})
        self.assertEqual(self.app_mod.style_for("invest"), "투자 말투")
        self.assertEqual(self.app_mod.style_for("food"), "공통 말투")
        d = self.c.get("/api/style").get_json()
        self.assertEqual(d["samples"]["invest"]["text"], "투자 말투")
        self.assertEqual(d["style_sample"], "공통 말투")
        self.c.put("/api/style", json={"scope": "invest", "style_sample": ""})
        self.assertEqual(self.app_mod.style_for("invest"), "공통 말투")
        self.assertEqual(self.c.put("/api/style", json={"scope": "bad", "style_sample": "x"}).status_code, 400)

    def test_invest_guard_is_forced_and_title_checked(self):
        c = self.app_mod.read_common({"kind": "invest", "guardrail": False})
        self.assertTrue(c["guardrail"])
        r = self.c.post("/api/articles/stream", json={"kind": "invest", "title": "무조건 오르는 종목", "memo": "메모"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("무조건", r.get_json()["error"])

    def test_market_and_news_preview_mock(self):
        d = self.c.get("/api/market").get_json()
        self.assertIn("[자동 시황", d["memo"])
        a = self.c.post("/api/news/preview", json={"url": "https://example.com"}).get_json()["article"]
        self.assertTrue(a["text"])

    def test_invest_titles_from_memo_when_title_empty(self):
        r = self.c.post("/api/titles", json={"kind": "invest", "keyword": "", "memo": "[자동 시황 - x]\n- 코스피 1\n\n[그걸 보고 든 내 감정]\n- 불안"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.get_json()["titles"]), 5)
        self.assertEqual(self.c.post("/api/titles", json={"kind": "invest", "keyword": "", "memo": ""}).status_code, 400)
        self.assertEqual(self.c.post("/api/titles", json={"kind": "info", "keyword": "", "memo": "메모"}).status_code, 400)

    def test_invest_title_prompt_skips_market_block(self):
        p = prompts.build_title_prompt("invest", "", "[자동 시황 - 2026]\n- 코스피 5,768.01 (+1.76%)\n\n불안한 하루", None, [], True)
        self.assertNotIn("5,768.01", p)
        self.assertIn("불안한 하루", p)
        self.assertIn("메모의 핵심 주제로", p)

    def test_invest_titles_all_filtered_gives_message(self):
        from unittest import mock
        with mock.patch.object(A.llm, "ask_text", return_value="무조건 오르는 종목\n지금이 기회입니다"):
            r = self.c.post("/api/titles", json={"kind": "invest", "keyword": "시장", "memo": "메모"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("다시 생성", r.get_json()["error"])

    def test_draft_save_load_delete(self):
        self.c.delete("/api/draft")
        self.assertIsNone(self.c.get("/api/draft").get_json()["draft"])
        d = {"kind": "invest", "title": "요즘 시장", "memo": "불안했다", "news": [{"title": "t", "text": "본문"}],
             "photos": [{"url": "data:image/png;base64,AAAA", "name": "a.png"}]}
        r = self.c.put("/api/draft", json={"draft": d})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["saved_at"])
        got = self.c.get("/api/draft").get_json()
        self.assertEqual(got["draft"]["memo"], "불안했다")
        self.assertEqual(got["draft"]["photos"][0]["name"], "a.png")
        self.assertEqual(self.c.put("/api/draft", json={"draft": {"kind": "bad"}}).status_code, 400)
        self.assertEqual(self.c.put("/api/draft", json={"draft": "x"}).status_code, 400)
        self.c.delete("/api/draft")
        self.assertIsNone(self.c.get("/api/draft").get_json()["draft"])

    def test_memo_limit_is_larger_for_invest_only(self):
        ok = self.c.post("/api/articles/stream", json={"kind": "invest", "title": "요즘 시장 생각", "memo": "가" * 15000})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(self.c.post("/api/articles/stream", json={"kind": "invest", "title": "요즘 시장 생각", "memo": "가" * 20001}).status_code, 400)
        self.assertEqual(self.c.post("/api/articles/stream", json={"kind": "info", "title": "정보글", "memo": "가" * 4001}).status_code, 400)

    def test_news_ignored_for_other_kinds(self):
        art = {"url": "https://x", "title": "금리 동결", "source": "연합뉴스", "published": "2026-10-19", "text": "기사 본문"}
        r = self.c.post("/api/articles/stream", json={"kind": "info", "title": "정보글 제목", "memo": "메모", "news": [art]})
        events = [b for b in r.get_data(as_text=True).strip().split("\n\n") if b.startswith("event: done")]
        done = json.loads(events[0].split("data: ", 1)[1])
        self.assertNotIn("참고한 기사", done["body"])

    def test_news_saved_with_article(self):
        art = {"url": "https://x", "title": "금리 동결", "source": "연합뉴스", "published": "2026-10-19", "text": "기사 본문"}
        r = self.c.post("/api/articles/stream", json={"kind": "invest", "title": "요즘 시장 생각", "memo": "불안했다", "news": [art]})
        self.assertEqual(r.status_code, 200)
        events = [b for b in r.get_data(as_text=True).strip().split("\n\n") if b.startswith("event: done")]
        done = json.loads(events[0].split("data: ", 1)[1])
        self.assertIn("참고한 기사", done["body"])
        full = self.c.get(f"/api/articles/{done['article_id']}").get_json()["article"]
        self.assertEqual(full["options"]["news"][0]["source"], "연합뉴스")
        self.assertIn("투자 판단과 책임", full["body"])  # 안내 문장 보장
        self.assertEqual(full["options"]["flow"], "feeling")  # 메모 '불안했다' → 샘플 AI가 감정 고백형을 고름
        self.assertIn("메모를 보고 AI가 고름", done["notes"][0])


if __name__ == "__main__":
    unittest.main()
