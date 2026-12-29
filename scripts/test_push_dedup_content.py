"""推播內容去重 (2026-12-30) 離線測試: 同一封不重複、前一封送過的下一封不再印、沒送到則照印。"""
import copy
import sys
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from radar.alerts import pre_market_alert as pm  # noqa: E402
from radar.alerts import tw_post_market_summary as post  # noqa: E402
from radar.analysis import chip_price_divergence as cpd  # noqa: E402
from radar.core import push_dedup, push_seen, watchlist_store  # noqa: E402
from radar.notify import notifier  # noqa: E402
import morning_brief as mb  # noqa: E402


class StateCase(unittest.TestCase):
    """monitor_state 換成記憶體, 不碰本機檔 / Google Sheets。"""

    def setUp(self):
        self.state = {}
        self.patch(watchlist_store, "load_monitor_state", lambda: copy.deepcopy(self.state))
        self.patch(watchlist_store, "save_monitor_state",
                   lambda s, immediate=False: self.state.update(copy.deepcopy(s)))
        mb._news_pool.cache_clear()

    def patch(self, obj, name, new):
        p = mock.patch.object(obj, name, new)
        p.start()
        self.addCleanup(p.stop)


def tw_data(extra=()):
    rows = [("2330", "台積電"), ("2454", "聯發科"), *extra]
    return {
        "twii_close": 23000, "us_overnight": {"SPY": {"pct": 1.1}, "QQQ": {"pct": 1.2}, "DIA": {"pct": 0.3}},
        "regime": {"regime": "bull", "regime_label": "多頭", "market": "TW", "score": 70},
        "external_signals": {"trump": [{"text": "Tariffs are great!"}]},
        "picks": [{"theme": "AI", "stocks": pd.DataFrame(
            [{"stock_id": s, "stock_name": n, "今日%": 2.5, "量比": 1.8, "5日%": 4.0} for s, n in rows])}],
        "laggards": {"AI": {"theme_avg": 3, "laggards": pd.DataFrame(
            [{"stock_id": "3711", "stock_name": "日月光", "今日%": 0.2, "量比": 1.0}])}},
        "emerging": [{"theme": "矽光子", "score": 80, "reasons": ["量增"], "leading_stocks": []}],
    }


def pot(sid, name):
    return {"stock_id": sid, "name": name, "theme": "AI", "current": 100, "entry_low": 98, "entry_high": 100,
            "target_price": 120, "stop_loss": 94, "target_pct": 20, "stop_pct": -5}


class SessionTests(StateCase):
    def send(self, data, slot, fmt):
        d = push_seen.trim_session(data, slot)
        msg = fmt(d)
        push_seen.remember_session(d, slot, msg)
        push_dedup.force_claim(slot)
        return msg

    def test_tw_mid_only_prints_new_stocks(self):
        first = self.send(tw_data(), "tw_open", notifier.fmt_tw_open_picks)
        self.assertIn("2330", first)
        self.assertIn("量增", first)
        mid = self.send(tw_data([("3017", "奇鋐")]), "tw_mid", notifier.fmt_tw_open_picks)
        self.assertIn("• <b><code>3017</code>", mid)
        self.assertNotIn("• <b><code>2330</code>", mid)
        self.assertIn("開盤名單現況", mid)
        self.assertIn("2330 台積電 +2.50%", mid)       # 仍看得到現況
        self.assertEqual(mid.count("3711"), 1)
        self.assertNotIn("Tariffs", mid)
        self.assertNotIn("量增", mid)
        self.assertLess(len(mid), len(first))

    def test_tw_mid_is_full_when_open_was_not_delivered(self):
        mid = notifier.fmt_tw_open_picks(push_seen.trim_session(tw_data(), "tw_mid"))
        self.assertIn("• <b><code>2330</code>", mid)
        self.assertIn("Tariffs", mid)
        self.assertNotIn("開盤名單現況", mid)

    def test_us_overnight_dropped_only_after_a_morning_push(self):
        self.assertTrue(push_seen.trim_session(tw_data(), "tw_open")["us_overnight"])
        push_dedup.force_claim("morning_brief")
        self.assertEqual(push_seen.trim_session(tw_data(), "tw_open")["us_overnight"], {})

    def test_truncated_items_are_not_marked_as_seen(self):
        push_seen.remember_session(tw_data(), "tw_open", "2330 台積電 …(截斷)")
        self.assertEqual(set(push_seen.seen("tw_picks", 10)), {"2330"})

    def test_original_data_not_modified(self):
        self.send(tw_data(), "tw_open", notifier.fmt_tw_open_picks)
        data = tw_data()
        push_seen.trim_session(data, "tw_mid")
        self.assertEqual(len(data["picks"][0]["stocks"]), 2)
        self.assertEqual(data["emerging"][0]["reasons"], ["量增"])

    def test_state_failure_sends_full_version(self):
        self.patch(watchlist_store, "load_monitor_state", mock.Mock(side_effect=RuntimeError("x")))
        self.assertEqual(len(push_seen.trim_session(tw_data(), "tw_mid")["picks"][0]["stocks"]), 2)

    def test_potential_picks_not_repeated_at_us_close(self):
        self.send({"potential_picks": [pot("2330", "台積電")]}, "us_open", notifier.fmt_us_open_picks)
        with mock.patch("radar.analysis.rsi_divergence.scan_holdings_for_divergence", return_value=[]), \
                mock.patch("radar.analysis.portfolio_risk.analyze_portfolio_risk", return_value={}):
            msg = notifier.fmt_us_close_analysis(push_seen.trim_session(
                {"spy_pct": 1, "potential_picks": [pot("2330", "台積電"), pot("2454", "聯發科")]}, "us_close"))
        self.assertIn("2454 聯發科</b>", msg)
        self.assertNotIn("2330 台積電</b>", msg)
        self.assertIn("稍早已列過: 2330 台積電", msg)


class SeenTests(StateCase):
    def test_expiry_and_cap(self):
        push_seen.mark("k", [str(i) for i in range(100)])
        self.assertEqual(len(push_seen.seen("k", 1)), 60)
        self.state["push_seen"]["k"]["99"][0] -= 120
        self.assertNotIn("99", push_seen.seen("k", 1))

    def test_movers_once_a_day_unless_much_bigger(self):
        push_seen.remember_movers("tw_strong", [{"stock_id": "2330", "today_pct": 3.1}])
        f = lambda p: push_seen.drop_repeated_movers("tw_strong", [{"stock_id": "2330", "today_pct": p}])  # noqa: E731
        self.assertEqual(f(4.0), [])
        self.assertEqual(len(f(6.2)), 1)
        push_seen.remember_movers("tw_weak", [{"stock_id": "2330", "today_pct": -3.0}])
        self.assertEqual(push_seen.drop_repeated_movers("tw_weak", [{"stock_id": "2330", "today_pct": -4}]), [])

    def test_warn_key_ignores_numbers(self):
        self.assertEqual(push_seen.warn_key("🔴 半導體 62.1% 過高"), push_seen.warn_key("🔴 半導體 63% 過高"))
        self.assertNotEqual(push_seen.warn_key("🔴 半導體 62%"), push_seen.warn_key("🔴 航運 62%"))

    def test_chip_summary_keys_match_printed_rows(self):
        res = {str(i): {"stock_id": str(i), "strength": "warning", "pattern": "P", "raw": {}} for i in range(1101, 1109)}
        txt = cpd.fmt_summary_tg(res)
        for s in res:
            self.assertEqual(f"<code>{s}</code>" in txt, f"{s}|P" in cpd.summary_keys(res))

    def test_news_titles_match_printed_rows(self):
        al = [{"title": f"headline{i}", "urgency": "MED", "symbol": "X"} for i in range(5)]
        txt = notifier.fmt_news_event_alerts(al)
        for a in al:
            self.assertEqual(a["title"] in txt, a["title"] in notifier.shown_news_titles(al))


class PostMarketTests(StateCase):
    def build(self, main=None, gem="隔日策略內容", divs=()):
        with mock.patch("radar.core.holiday_check.is_market_closed_today", return_value=False), \
                mock.patch.object(post, "_twii_snap", return_value={
                    "current": 23000.0, "pct_vs_prev": 1.2, "low": 22800, "high": 23100, "range_pct": 1.3}), \
                mock.patch.object(post, "_sector_pulse_summary", return_value={
                    "top3": [{"sector": "半導體", "avg": 2.0, "up_ratio": 80}], "bot3": [{"sector": "航運", "avg": -1.0}]}), \
                mock.patch.object(post, "_market_breadth", return_value={"up": 600, "down": 300, "up_ratio_pct": 66}), \
                mock.patch.object(post, "_leader_stocks", return_value=[]), \
                mock.patch.object(post, "_post_tldr", return_value="定調句"), \
                mock.patch.object(post, "_gemini_next_day_advice", return_value=gem), \
                mock.patch("radar.analysis.rsi_divergence.scan_holdings_for_divergence", return_value=list(divs)), \
                mock.patch("radar.analysis.portfolio_risk.analyze_portfolio_risk", return_value={
                    "holdings_n": 1, "warnings": ["🔴 半導體 62% 過高"], "sectors": []}), \
                mock.patch("radar.core.signal_tracker.fmt_accuracy_block", return_value="準確率區塊"):
            return post.build_post_market_msg(main)

    def test_merged_does_not_repeat_first_half(self):
        m = self.build({"twii_close": 23000, "why_summary": "原因", "accuracy_block": "準確率區塊"})
        for gone in ("23,000.00", "定調句", "準確率區塊", "決策摘要"):
            self.assertNotIn(gone, m)
        for kept in ("振幅 1.30%", "600", "隔日策略內容"):
            self.assertIn(kept, m)
        self.assertEqual(m.count("半導體 均"), 1)
        self.assertEqual(m.count("航運"), 1)
        self.assertEqual(post.LAST_RISK_WARNINGS, ["🔴 半導體 62% 過高"])

    def test_standalone_keeps_everything(self):
        m = self.build()
        for kept in ("23,000.00", "定調句", "準確率區塊", "隔日策略內容"):
            self.assertIn(kept, m)

    def test_rule_based_recap_when_no_ai(self):
        self.assertIn("今日該做的", self.build(gem=""))

    def test_us_divergence_shown_if_us_close_not_delivered(self):
        divs = [{"market": "US", "symbol": "NVDA", "type": "bearish", "strength": 2}]
        self.assertIn("NVDA", self.build(divs=divs))
        push_dedup.force_claim("us_close")
        self.assertNotIn("NVDA", self.build(divs=divs))


class HoldingsTests(unittest.TestCase):
    @staticmethod
    def h(sid):
        return {"stock_id": sid, "name": "N" + sid, "tech": {"current": 123.4, "today_pct": 1.5},
                "advice": {"action": "續抱", "confidence": 70, "next_day_up_prob": 61}}

    def test_each_figure_printed_once(self):
        for rows in ([self.h("2330")], [self.h("2330"), self.h("2454")]):
            m = notifier.fmt_holdings_daily(rows)
            self.assertEqual(m.count("61%"), len(rows), m)
            self.assertEqual(m.count("(+1.50%)"), len(rows), m)


class PreMarketTests(StateCase):
    def build(self, slot):
        snap = {"pct_vs_prev": 1.0, "pct_vs_open": 0.8, "current": 100.0, "close": 100.0, "prev_close": 99.0}
        self.gem = mock.Mock(return_value="AI 建議")
        with mock.patch.object(pm, "_gemini_summary", self.gem), \
                mock.patch.object(pm, "_predict_tw_strong_sectors", return_value=[]) as sec, \
                mock.patch("radar.data.data_sources.fetch_fear_greed", return_value={"score": 60, "rating": "Greed"}), \
                mock.patch.object(pm, "_fetch_snap", return_value=snap), \
                mock.patch("radar.analysis.daily_outlook_advisor.predict_tw_outlook", return_value={}), \
                mock.patch("radar.screeners.upside_screener.screen_tw_upside", create=True, return_value=[]):
            msg = pm.build_pre_market_msg(slot)
        self.sectors_called = sec.called
        return msg

    def test_815_has_no_ai_and_us_block_depends_on_morning_brief(self):
        self.assertIn("美股昨夜", self.build("08:15"))
        self.gem.assert_not_called()
        push_dedup.force_claim("morning_brief")
        m = self.build("08:15")
        self.assertNotIn("美股昨夜", m)
        self.assertIn("日經", m)

    def test_830_skips_sectors_already_sent(self):
        self.assertIn("AI 建議", self.build("08:30"))
        self.assertTrue(self.sectors_called)
        push_dedup.force_claim("pre_market_815")
        self.build("08:30")
        self.assertFalse(self.sectors_called)


class MorningBriefTests(StateCase):
    NEWS = {
        "NVDA": [{"title": "Nvidia unveils new Rubin AI chip for data centers", "link": "https://a.example/1",
                  "publisher": "A", "providerPublishTime": 3}],
        "AMD": [{"title": "Nvidia unveils new Rubin AI chip for data centers", "link": "https://a.example/1",
                 "publisher": "A", "providerPublishTime": 3},
                {"title": "Retailer gains again after strong holiday season", "publisher": "B"}],
        "SPY": [{"title": "Fed holds interest rates steady as inflation cools", "publisher": "C",
                 "providerPublishTime": 2},
                {"title": "Nvidia unveils new Rubin AI chip for data centers", "publisher": "D"}],
    }

    def test_news_listed_once_across_sections(self):
        with mock.patch.object(mb.ds, "fetch_yahoo_news", side_effect=lambda s, max_n=6: self.NEWS.get(s, [])):
            ai, macro = mb._section_ai_news(), mb._section_macro_news()
        self.assertEqual((ai + macro).count("Rubin"), 1)
        self.assertIn("Fed holds", macro)
        self.assertNotIn("Retailer", ai + macro)

    def test_news_already_alerted_is_skipped(self):
        push_seen.mark("news_event", [push_seen.text_key("Nvidia unveils new Rubin AI chip for data centers")])
        with mock.patch.object(mb.ds, "fetch_yahoo_news", side_effect=lambda s, max_n=6: self.NEWS.get(s, [])):
            self.assertEqual(mb._section_ai_news(), "")

    def test_us_overnight_short_after_us_close(self):
        df = pd.DataFrame({"Close": [100.0, 101.0]})
        with mock.patch.object(mb.ds, "fetch_yf_history", return_value=df), \
                mock.patch.object(mb.ds, "fetch_fear_greed", return_value={"score": 60, "rating": "Greed"}):
            self.assertIn("Fear", mb._section_us_overnight())
            push_dedup.force_claim("us_close")
            m = mb._section_us_overnight()
        self.assertNotIn("Fear", m)
        self.assertIn("費半 +1.00%", m)


class WeekendTests(StateCase):
    def test_update_only_new_items(self):
        self.assertEqual(notifier.fmt_weekend_update({"news": [], "trump": [], "ai_text": ""}), "")
        m = notifier.fmt_weekend_update({"news": [{"title": "New thing", "source": "R"}], "trump": [], "ai_text": ""})
        self.assertIn("New thing", m)
        self.assertNotIn("SPY", m)

    def run_recap(self, last):
        import market_open_alert as moa
        from radar.core import clock
        self.state["weekend_recap_last_fired"] = last
        sent, calls = [], []
        full = mock.Mock(return_value={"news": [{"title": "Old", "source": "R"}], "spy_pct": 1})
        upd = mock.Mock(side_effect=lambda updates_only=False: calls.append(updates_only) or
                        {"news": [{"title": "Fresh", "source": "R"}], "trump": [], "ai_text": ""})
        import datetime as d
        env = {k: "x" for k in ("FINMIND_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")}
        with mock.patch.object(sys, "argv", ["x", "weekend_recap"]), mock.patch.dict("os.environ", env), \
                mock.patch.object(clock, "tpe_today", return_value=d.date(2026, 12, 27)), \
                mock.patch.object(clock, "tpe_today_str", return_value="2026-12-27"), \
                mock.patch("radar.core.schedule_guard.check_stale", return_value=""), \
                mock.patch("radar.core.schedule_guard.record_punctual_run"), \
                mock.patch("radar.core.system_health.record_cron_run"), \
                mock.patch("requests.get", side_effect=RuntimeError("offline")), \
                mock.patch("atexit.register"), \
                mock.patch("radar.alerts.ipo_calendar_alert.build_us_ipo_preview_msg", return_value=""), \
                mock.patch.object(moa.market_open_picks, "get_weekend_recap_summary", full), \
                mock.patch.object(moa.market_open_picks, "get_holiday_news_summary", upd), \
                mock.patch.object(moa.notifier, "send_message", side_effect=lambda m, **k: sent.append(m) or (True, "ok")):
            rc = moa.main()
        self.assertEqual(rc, 0)
        return sent, full.called, calls

    def test_sunday_sends_update_saturday_sends_full(self):
        sent, full, calls = self.run_recap("2026-12-26")
        self.assertEqual((len(sent), full, calls), (1, False, [True]))
        self.assertIn("週末更新", sent[0])
        self.assertIn(push_seen.text_key("Fresh"), push_seen.seen("holiday_news", 1))
        sent, full, calls = self.run_recap("2026-12-20")
        self.assertEqual((len(sent), full, calls), (1, True, []))


if __name__ == "__main__":
    unittest.main()
