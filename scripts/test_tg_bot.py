"""Telegram 互動指令 (radar/notify/tg_bot.py + scripts/tg_callback_listener.py) 離線測試。"""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
from radar.notify import tg_bot  # noqa: E402
import tg_callback_listener as L  # noqa: E402

SNAP = {"current": 152.55, "prev_close": 150.49, "today_pct": 1.37, "vol_ratio": 0.6, "rsi14": 39.3,
        "ma20_dist_pct": -8.5, "ma60_dist_pct": -25.2, "from_52w_high_pct": -37.3,
        "from_52w_low_pct": 22.5, "trend": "downtrend"}
DATA = {"snap": SNAP, "fund": {"pe": 16.4, "pe_label": "16.4 (合理)", "eps_yoy_pct": 104.6,
                               "marketcap": "$3.68T", "earnings_date": "2027-02-25"},
        "rs": 15.2, "peers": {"sector": "Technology", "sector_avg_pct": 1.9, "up_ratio": 0.71,
                              "peers": [{"stock_id": "AVGO", "today_pct": 3.8}]},
        "peers_done": True, "name": "",
        "verdict": {"verdict": "WAIT", "verdict_emoji": "🟡", "score": 65, "reasons": ["✅ <強>"],
                    "position_action": "持有", "position_emoji": "🟢", "position_detail": "x"}}


class ParseTests(unittest.TestCase):
    def test_commands(self):
        P = tg_bot.parse_command
        self.assertEqual(P("/q 2330"), ("q", "2330"))
        self.assertEqual(P("/quote@MyBot nvda"), ("q", "nvda"))
        self.assertEqual(P("2330"), ("q", "2330"))
        self.assertEqual(P("NVDA"), ("q", "NVDA"))
        self.assertEqual(P("$aapl"), ("q", "aapl"))
        self.assertEqual(P("台積電"), ("q", "台積電"))
        self.assertEqual(P("/start"), ("help", ""))
        self.assertEqual(P("/chip 2330"), ("chip", "2330"))
        self.assertEqual(P("/foo"), ("unknown", "foo"))
        self.assertIsNone(P("hello there"))
        self.assertIsNone(P("hi"))  # 小寫英文不當 ticker, 避免閒聊被當查詢

    def test_resolve(self):
        with patch.object(tg_bot, "tw_name", return_value="台積電"):
            self.assertEqual(tg_bot.resolve("2330"), {"market": "TW", "sid": "2330", "name": "台積電"})
        self.assertEqual(tg_bot.resolve("nvda")["sid"], "NVDA")
        self.assertEqual(tg_bot.resolve("brk.b")["market"], "US")
        self.assertIn("error", tg_bot.resolve(""))

    def test_callbacks(self):
        self.assertEqual(L.parse_callback("qt:US:NVDA"), ("qt", "US", "NVDA"))
        self.assertEqual(L.parse_callback("ch:TW:2330"), ("ch", "TW", "2330"))
        self.assertIsNone(L.parse_callback("tv:2330"))
        for row in tg_bot.quote_keyboard("TW", "2330")["inline_keyboard"]:
            for b in row:
                if "callback_data" in b:
                    self.assertLessEqual(len(b["callback_data"].encode()), 64)
                    self.assertIsNotNone(L.parse_callback(b["callback_data"]))


class FormatTests(unittest.TestCase):
    def test_quote_card_escapes_and_has_sections(self):
        t = tg_bot.fmt_quote("US", "NVDA", DATA)
        for s in ("NVDA", "$152.55", "WAIT", "65", "RSI 39.3", "Technology", "EPS YoY +104.6%", "&lt;強&gt;"):
            self.assertIn(s, t)
        self.assertNotIn("<強>", t)

    def test_no_price(self):
        t = tg_bot.fmt_quote("TW", "9999", {"snap": {"current": None}})
        self.assertIn("抓不到", t)


def _n(title, src, ts):
    return {"title": title, "source": src, "ts": ts, "date": "12/01", "link": ""}


class NewsDedupeTests(unittest.TestCase):
    """2026-12-01 實際新聞標題: 同一事件不同媒體要合併, 雜訊要去掉, 不同事件不能被併在一起。"""

    def test_same_event_different_wording_merged(self):
        items = [
            _n("鴻海率先於美國量產輝達DSX POD，明年初問世", "MoneyDJ", 10),
            _n("Nvidia AI 工廠邁入模組化時代，鴻海將率先於美國投產 DSX POD", "TechNews", 9),
            _n("鴻海成輝達DSX POD首家製造商 劉揚偉：已做好規模化量產準備", "鉅亨網", 8),
            _n("鴻海搶攻輝達模組化AI工廠 劉揚偉：已做好量產準備", "自由財經", 7),
            _n("鴻海EV事業面臨考驗 關潤表態不放棄進軍日本乘用車", "Yahoo股市", 6),
            _n("「00919妹妹」00946換股！「12進12出」砍鴻海、廣達 增群聯、元太", "Yahoo股市", 5),
            _n("鴻海11月營收創同期新高 雲端網路產品強勁", "經濟日報", 4),
            _n("鴻海(2317) 個股概覽", "CMoney", 3),
            _n("2317 鴻海 - 投信+87 緯創+3,246 - 股市爆料同學會", "CMoney", 2),
        ]
        out = tg_bot.dedupe_news(items, "TW", "2317", "鴻海", max_n=20)
        titles = [c["title"] for c in out]
        self.assertEqual(out[0]["n"], 4)                                 # DSX POD 四家合成一則
        self.assertEqual(out[0]["sources"], ["MoneyDJ", "TechNews", "鉅亨網", "自由財經"])
        self.assertEqual(len(out), 4)                                    # + EV、換股、營收 三個不同事件
        self.assertFalse(any("個股概覽" in t or "爆料同學會" in t for t in titles))

    def test_different_events_not_merged(self):
        items = [_n("傳選前新加坡主權基金大賣台積電…國科會說話了", "A", 3),
                 _n("台積電A14 AI設計套件首度公開！ADK、傳統PDK五大差異比一比", "B", 2),
                 _n("誰在狂殺台積電？外資今年賣超134萬張 謝金河揭絕佳好買點", "C", 1)]
        self.assertEqual(len(tg_bot.dedupe_news(items, "TW", "2330", "台積電")), 3)

    def test_us_noise_filtered(self):
        items = [_n("Apple Inc. $AAPL Shares Sold by Providence First Trust Co", "MarketBeat", 5),
                 _n("Apple Inc. $AAPL Stock: Alta Advisers Ltd Boosts Stake", "MarketBeat", 4),
                 _n("International Assets Investment Management LLC Sells 16,573 Shares of Apple", "MarketBeat", 3),
                 _n("Apple (AAPL) Sees $439.3 Million in Net ETF Buying on Nov. 27", "GuruFocus", 2),
                 _n("Apple Stock Faces Fresh Scrutiny After Major Insider Sale", "TradingView", 1)]
        out = tg_bot.dedupe_news(items, "US", "AAPL", "Apple")
        self.assertEqual([c["source"] for c in out], ["TradingView"])

    def test_title_cleanup_and_names(self):
        self.assertEqual(tg_bot.clean_title("輝達擴大美國製造鴻海：模組化AI工廠明年初交付| 全球財經| 全球"),
                         "輝達擴大美國製造鴻海：模組化AI工廠明年初交付")
        self.assertEqual(tg_bot.clean_title("鴻海率先於美國量產輝達DSX POD，明年初問世- 新聞"),
                         "鴻海率先於美國量產輝達DSX POD，明年初問世")
        self.assertEqual(tg_bot.us_short_name("NVIDIA Corporation"), "NVIDIA")
        self.assertEqual(tg_bot.us_short_name("Apple Inc."), "Apple")


class MobileViewTests(unittest.TestCase):
    def test_html_conversion_keeps_pre_blocks(self):
        from radar.ui import mobile_view
        out = mobile_view.tg_html_to_web("<b>A</b>\nB\n<pre>x  1\ny  2</pre>\nC")
        self.assertEqual(out, "<b>A</b><br>B<br><pre>x  1\ny  2</pre><br>C")

    def test_app_routes_view_m_before_dashboard(self):
        src = (ROOT / "app.py").read_text(encoding="utf-8")
        self.assertLess(src.index("mobile_view.render()"), src.index("def _style_pct"))


class FlowTests(unittest.TestCase):
    """模擬 Telegram API: 指令 → 先送「查詢中」→ 原地更新成結果卡片。"""

    def setUp(self):
        self.calls = []

        def fake_api(method, payload, timeout=35):
            self.calls.append((method, dict(payload)))
            if method == "sendMessage":
                return {"ok": True, "result": {"message_id": 77}}
            return {"ok": True}
        self.p = [patch.object(L, "_api", side_effect=fake_api),
                  patch.object(L, "_allowed_chats", return_value={"123"}),
                  patch.object(tg_bot, "get_data", return_value=DATA),
                  patch.object(tg_bot, "tw_name", return_value="")]
        for p in self.p:
            p.start()

    def tearDown(self):
        for p in self.p:
            p.stop()

    def _msg(self, text, chat=123):
        import time
        return {"chat": {"id": chat}, "text": text, "date": int(time.time())}

    def test_quote_sends_then_edits(self):
        L.handle_message(self._msg("/q nvda"))
        methods = [m for m, _ in self.calls]
        self.assertEqual(methods[0], "sendMessage")
        self.assertIn("editMessageText", methods)
        ed = [p for m, p in self.calls if m == "editMessageText"][-1]
        self.assertEqual(ed["message_id"], 77)
        self.assertIn("NVDA", ed["text"])
        self.assertIn("inline_keyboard", ed["reply_markup"])

    def test_all_replies_silent(self):
        L.handle_message(self._msg("/help"))
        sends = [p for m, p in self.calls if m == "sendMessage"]
        self.assertTrue(sends and all(p["disable_notification"] for p in sends))

    def test_unauthorized_chat_ignored(self):
        L.handle_message(self._msg("/q 2330", chat=999))
        self.assertEqual(self.calls, [])
        L.handle_callback({"id": "c1", "data": "wl:TW:2330", "message": {"chat": {"id": 999}}})
        self.assertEqual([m for m, _ in self.calls], ["answerCallbackQuery"])
        self.assertIn("權限", self.calls[0][1]["text"])

    def test_stale_message_skipped(self):
        L.handle_message({"chat": {"id": 123}, "text": "/q 2330", "date": 1})
        self.assertEqual(self.calls, [])

    def test_refresh_button_edits_card_in_place(self):
        kb = tg_bot.quote_keyboard("US", "NVDA")
        L.handle_callback({"id": "c2", "data": "qt:US:NVDA",
                           "message": {"chat": {"id": 123}, "message_id": 55, "reply_markup": kb}})
        self.assertEqual(self.calls[0][0], "answerCallbackQuery")
        self.assertNotIn("sendMessage", [m for m, _ in self.calls])
        self.assertTrue(all(p["message_id"] == 55 for m, p in self.calls if m == "editMessageText"))

    def test_watchlist_button_sends_new_card(self):
        L.handle_callback({"id": "c3", "data": "qt:US:NVDA",
                           "message": {"chat": {"id": 123}, "message_id": 9,
                                       "reply_markup": {"inline_keyboard": [[{"text": "NVDA",
                                                                              "callback_data": "qt:US:NVDA"}]]}}})
        self.assertIn("sendMessage", [m for m, _ in self.calls])

    def test_card_auto_updates_when_peers_finish(self):
        import threading
        import time
        pending = dict(DATA, peers_done=False, peers={})
        done = dict(DATA, peers_done=True)
        with patch.object(tg_bot, "get_data", return_value=pending), \
             patch.dict(tg_bot._CACHE, {("US", "NVDA"): pending}, clear=True):
            L.handle_message(self._msg("/q NVDA"))
            n_edits = sum(1 for m, _ in self.calls if m == "editMessageText")
            self.assertIn("族群比較計算中", [p for m, p in self.calls if m == "editMessageText"][-1]["text"])
            tg_bot._CACHE[("US", "NVDA")] = done
            for _ in range(30):
                if sum(1 for m, _ in self.calls if m == "editMessageText") > n_edits:
                    break
                time.sleep(0.2)
        last = [p for m, p in self.calls if m == "editMessageText"][-1]
        self.assertIn("Technology 平均", last["text"])
        self.assertEqual(last["message_id"], 77)
        self.assertTrue(threading.active_count() >= 1)

    def test_plain_fallback_has_no_html_left(self):
        """HTML 被拒收時的純文字版不能出現 &amp; / <b> (2026-12-12)。"""
        sent = []

        def fake_api(m, p, timeout=20):
            sent.append(dict(p))
            if len(sent) == 1:
                return {"ok": False, "description": "Bad Request: can't parse entities"}
            return {"ok": True, "result": {"message_id": 9}}
        with patch.object(L, "_api", side_effect=fake_api):
            mid = L.send(123, "AT&T 財報 **重點** R&D\n* 營收 &lt;預期")
        self.assertEqual(mid, 9)
        fb = sent[1]
        self.assertNotIn("parse_mode", fb)
        self.assertEqual(fb["text"], "AT&T 財報 重點 R&D\n• 營收 <預期")

    def test_drain_dispatches_messages_and_callbacks(self):
        import time
        resp = {"ok": True, "result": [
            {"update_id": 5, "message": {"chat": {"id": 123}, "text": "/help", "date": int(time.time())}},
            {"update_id": 6, "callback_query": {"id": "x", "data": "zz", "message": {"chat": {"id": 123}}}}]}
        with patch.object(L, "_api", side_effect=lambda m, p, timeout=35: resp if m == "getUpdates"
                          else {"ok": True, "result": {"message_id": 1}}):
            L._OFFSET = 0
            self.assertEqual(L.drain_once(0), 2)
            self.assertEqual(L._OFFSET, 7)


if __name__ == "__main__":
    unittest.main()
