"""2026-12-21 第三輪隱藏 bug 稽核的 9 項修正 — 離線回歸測試 (全部用假資料, 不打網路)。"""
import datetime as dt
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

UTC = dt.timezone.utc


class _MemState:
    """把 monitor_state 換成記憶體 dict."""

    def __init__(self, init=None):
        self.state = init or {}

    def __enter__(self):
        from radar.core import watchlist_store as ws
        import copy
        self._p = [
            patch.object(ws, "load_monitor_state", side_effect=lambda: copy.deepcopy(self.state)),
            patch.object(ws, "save_monitor_state",
                         side_effect=lambda s, immediate=False: setattr(self, "state", copy.deepcopy(s))),
        ]
        for p in self._p:
            p.start()
        return self

    def __exit__(self, *a):
        for p in self._p:
            p.stop()


def _price_df(price):
    return pd.DataFrame({"Close": [price, price]})


class StopLossRatchetTests(unittest.TestCase):
    """#1 停損只能上調; TG 手動停損不被覆蓋; 持倉自己的 stop_price 要被讀。"""

    def _update(self, sid, stop, day):
        from radar.alerts import holdings_tracker as ht
        from radar.core import clock
        with patch.object(clock, "tpe_today_str", return_value=day):
            ht.update_stop_loss_state([{"stock_id": sid, "name": "X", "advice": {"stop_loss": stop}}])

    def _check(self, holdings, price, day):
        from radar.alerts import holdings_tracker as ht
        from radar.core import clock, holdings_store
        from radar.data import data_sources as ds
        with patch.object(holdings_store, "load_holdings", return_value=holdings), \
             patch.object(ds, "fetch_yf_history", return_value=_price_df(price)), \
             patch.object(clock, "tpe_today_str", return_value=day):
            return ht.check_stop_loss_breaches()

    def test_rule_stop_does_not_trail_price_down(self):
        with _MemState() as m:
            for day, close in (("2026-12-14", 1000), ("2026-12-15", 960), ("2026-12-16", 925)):
                self._update("2330", round(close * 0.93, 2), day)
            self.assertEqual(m.state["holdings_tracker"]["stop_loss"]["2330"]["stop_loss"], 930.0)
            alerts = self._check([{"stock_id": "2330", "market": "TW"}], 905, "2026-12-17")
            self.assertEqual([a["alert_type"] for a in alerts], ["breach"])

    def test_stop_moves_up(self):
        with _MemState() as m:
            self._update("2330", 930, "2026-12-14")
            self._update("2330", 980, "2026-12-15")
            self.assertEqual(m.state["holdings_tracker"]["stop_loss"]["2330"]["stop_loss"], 980.0)

    def test_tg_button_stop_kept(self):
        init = {"holdings_tracker": {"stop_loss": {"2330": {
            "stop_loss": 950.0, "set_date": "2026-12-14", "source": "tg_button"}}}}
        with _MemState(init) as m:
            self._update("2330", 880, "2026-12-15")
            self.assertEqual(m.state["holdings_tracker"]["stop_loss"]["2330"]["stop_loss"], 950.0)

    def test_breached_and_fired_stop_can_reset(self):
        init = {"holdings_tracker": {"stop_loss": {"2330": {
            "stop_loss": 930.0, "set_date": "2026-12-14", "fired_date": "2026-12-16"}}}}
        with _MemState(init) as m:
            self._update("2330", 840, "2026-12-16")
            self.assertEqual(m.state["holdings_tracker"]["stop_loss"]["2330"]["stop_loss"], 840.0)

    def test_holding_stop_price_is_checked(self):
        with _MemState():
            alerts = self._check([{"stock_id": "2330", "market": "TW", "stop_price": 950}], 940, "2026-12-17")
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0]["stop_loss"], 950.0)


class IntradayCapTests(unittest.TestCase):
    """#2 早上推過「今日大跌」, 下午跌破停損仍要推; #3 冷卻中跌破停損也要推。"""

    def _run(self, state, alert):
        from radar.alerts import holdings_intraday_alert as hi
        from radar.analysis import entry_label_helper as el
        from radar.core import holiday_check
        with _MemState(state), \
             patch.object(hi, "_is_tw_session", return_value=True), \
             patch.object(holiday_check, "is_market_closed_today", return_value=False), \
             patch.object(hi.holdings_store, "load_holdings", return_value=[{"stock_id": "2330"}]), \
             patch.object(hi, "_eval_holding_intraday", return_value=dict(alert)), \
             patch.object(el, "batch_evaluate", return_value={}):
            return hi.check_holdings_intraday_risk()

    def _alert(self):
        return {"stock_id": "2330", "market": "TW", "triggers": ["今日大跌 -4%", "跌破停損 950"],
                "trigger_kinds": ["drop", "stop"]}

    def _today(self):
        return dt.datetime.now(UTC).strftime("%Y-%m-%d")

    def test_stop_after_drop_is_pushed(self):
        st = {"holdings_intraday_alert": {"date": self._today(), "stocks_alerted": ["2330|drop"],
                                          "last_batch_at": None}}
        got = self._run(st, self._alert())
        self.assertEqual(got[0]["trigger_kinds"], ["stop"])
        self.assertEqual(got[0]["triggers"], ["跌破停損 950"])

    def test_legacy_record_does_not_block_stop(self):
        st = {"holdings_intraday_alert": {"date": self._today(), "stocks_alerted": ["2330"],
                                          "last_batch_at": None}}
        self.assertEqual(self._run(st, self._alert())[0]["trigger_kinds"], ["stop"])

    def test_cooldown_lets_stop_through(self):
        recent = (dt.datetime.now(UTC) - dt.timedelta(minutes=5)).isoformat()
        st = {"holdings_intraday_alert": {"date": self._today(), "stocks_alerted": [],
                                          "last_batch_at": recent}}
        self.assertEqual(self._run(st, self._alert())[0]["trigger_kinds"], ["stop"])

    def test_cooldowns_shorter_than_monitor_interval(self):
        from radar.alerts import holdings_intraday_alert as hi, news_event_alert as ne
        self.assertLess(hi.HI_COOLDOWN_MIN, 30)
        self.assertLess(ne.NEWS_COOLDOWN_MIN, 30)

    def test_mark_records_kinds(self):
        from radar.alerts import holdings_intraday_alert as hi
        with _MemState() as m:
            hi.mark_alerts_sent([{"stock_id": "2330", "trigger_kinds": ["stop"]}])
            self.assertEqual(m.state["holdings_intraday_alert"]["stocks_alerted"], ["2330|stop"])


class NewsCapBeforeGeminiTests(unittest.TestCase):
    """#4 新聞警報: 先看每日上限, 滿了就不跑 Gemini。"""

    def test_cap_checked_before_impact_analysis(self):
        src = (ROOT / "scripts/market_open_alert.py").read_text(encoding="utf-8")
        i_cap = src.index('would_allow("news_event")')
        i_ai = src.index("analyze_news_impact(news_event_alerts)")
        self.assertLess(i_cap, i_ai)


class ValidationCloseTests(unittest.TestCase):
    """#5 驗收要用「預測日之後第一個真的有 K 棒」的收盤, 美股也要驗。"""

    def test_tw_skips_holiday_and_never_uses_same_day(self):
        from radar.alerts import holdings_tracker as ht
        closes = {"2026-12-14": 100.0, "2026-12-16": 103.0}   # 12/15 假日沒 K 棒
        with patch.object(ht, "_market_closed_for", return_value=True):
            self.assertEqual(ht._next_session_close(closes, "2026-12-14", "TW"), ("2026-12-16", 103.0))
            self.assertIsNone(ht._next_session_close({"2026-12-14": 100.0}, "2026-12-14", "TW"))

    def test_todays_live_bar_not_used(self):
        from radar.alerts import holdings_tracker as ht
        with patch.object(ht, "_market_closed_for", return_value=False):
            self.assertIsNone(ht._next_session_close({"2026-12-15": 101.0}, "2026-12-14", "TW"))

    def test_us_uses_same_et_date(self):
        from radar.alerts import holdings_tracker as ht
        closes = {"2026-12-14": 200.0, "2026-12-15": 210.0}
        with patch.object(ht, "_market_closed_for", return_value=True):
            self.assertEqual(ht._next_session_close(closes, "2026-12-15", "US"), ("2026-12-15", 210.0))

    def test_us_holding_validated(self):
        from radar.alerts import holdings_tracker as ht
        from radar.core import clock
        st = {"holdings_tracker": {"predictions": {"2026-12-15": {"NVDA": {
            "current_when_predicted": 200.0, "next_day_up_prob": 70, "validated": False}}}}}
        idx = pd.to_datetime(["2026-12-14", "2026-12-15"])
        df = pd.DataFrame({"Close": [200.0, 210.0]}, index=idx)
        with _MemState(st) as m, \
             patch.object(ht.ds, "fetch_yf_history", return_value=df), \
             patch.object(ht, "_market_closed_for", return_value=True), \
             patch.object(clock, "tpe_today", return_value=dt.date(2026, 12, 16)):
            self.assertEqual(ht.evaluate_pending_predictions(), 1)
            p = m.state["holdings_tracker"]["predictions"]["2026-12-15"]["NVDA"]
            self.assertTrue(p["correct_direction"])
            self.assertEqual(p["validated_date"], "2026-12-15")


class HeartbeatPushFailTests(unittest.TestCase):
    """#6 過去 24h 推播失敗 → 健康日報不能說全部正常; 而且日報要在準時排程裡。"""

    def test_push_failure_marks_unhealthy(self):
        from radar.core import heartbeat as hb, system_health as sh
        now = dt.datetime.now(UTC).replace(tzinfo=None).isoformat()
        st = {"push_history": [{"ts": now, "type": "tw_open", "ok": False}]}
        with _MemState(st), \
             patch.object(hb, "_probe_yfinance", return_value=(True, "ok")), \
             patch.object(hb, "_probe_finmind", return_value=(True, "ok")), \
             patch.object(hb, "_probe_gemini", return_value=(True, "ok")), \
             patch.object(hb, "_probe_telegram_config", return_value=(True, "ok")), \
             patch.object(hb, "_check_state_persistence", return_value=(True, "ok")), \
             patch.object(hb, "_check_etf_freshness", return_value=[]), \
             patch.object(sh, "fmt_gemini_usage_line", return_value=""), \
             patch.object(sh, "gemini_usage", return_value={}):
            msg, healthy = hb.build_heartbeat_message()
        self.assertFalse(healthy)
        self.assertIn("1 失敗", msg)

    def test_heartbeat_in_punctual_slots(self):
        import json
        slots = json.loads((ROOT / "scripts/punctual_slots.json").read_text(encoding="utf-8"))["slots"]
        self.assertIn("heartbeat", [s["inputs"].get("market") for s in slots])


class InsiderKeyTests(unittest.TestCase):
    """#7 同一天兩位內部人申報, 要各推各的。"""

    def test_two_insiders_same_day_distinct(self):
        from radar.alerts import analyst_insider_alert as ai
        a = {"type": "insider_buy", "symbol": "AAPL", "filing_date": "2026-12-18", "name": "Tim Cook"}
        b = dict(a, name="Jeff Williams")
        self.assertNotEqual(ai._alert_key(a), ai._alert_key(b))
        self.assertEqual(len(ai._prune_keys([ai._alert_key(a)])), 1)  # 仍能依日期 prune


class HolidayTests(unittest.TestCase):
    """#8 2027 春節只辦交割日不交易; 颱風假可手動標記。"""

    def test_2027_settlement_days_closed(self):
        from radar.core import holiday_check as hc
        with patch.object(hc, "_manual_closed_days", return_value=set()):
            self.assertTrue(hc.is_market_closed_today("TW", dt.date(2027, 2, 2)))
            self.assertTrue(hc.is_market_closed_today("TW", dt.date(2027, 2, 3)))
        self.assertNotIn("2027-02-11", hc.TW_HOLIDAYS_FALLBACK)
        self.assertNotIn("2027-05-01", hc.TW_HOLIDAYS_FALLBACK)

    def test_manual_typhoon_day(self):
        from radar.core import holiday_check as hc
        hc._override_cache.update({"ts": 0.0, "data": {}})
        with _MemState({"market_closed_override": {"TW": ["2026-12-22"]}}):
            self.assertTrue(hc.is_market_closed_today("TW", dt.date(2026, 12, 22)))
        hc._override_cache.update({"ts": 0.0, "data": {}})

    def test_closed_command_args(self):
        from radar.notify import tg_bot
        d = dt.date(2026, 12, 21)
        self.assertEqual(tg_bot.parse_closed_arg("", d), ("2026-12-21", True))
        self.assertEqual(tg_bot.parse_closed_arg("明天", d), ("2026-12-22", True))
        self.assertEqual(tg_bot.parse_closed_arg("取消 2026-12-22", d), ("2026-12-22", False))
        self.assertEqual(tg_bot.parse_command("/closed 明天"), ("closed", "明天"))


class SchedulerResumeTests(unittest.TestCase):
    """#9 沒有 after (被 cron / push 的 run 接手) 時, 從上一輪結束處接, 不重觸發。"""

    def test_latest_run_end(self):
        import punctual_scheduler as ps
        runs = [
            {"id": 1, "conclusion": "success", "run_started_at": "2026-12-21T00:00:00Z",
             "updated_at": "2026-12-21T05:45:10Z"},
            {"id": 2, "conclusion": "cancelled", "run_started_at": "2026-12-21T02:00:00Z",
             "updated_at": "2026-12-21T05:50:05Z"},   # 排隊被取代 (顯示跑了 3 小時, 其實沒跑), 不算
        ]
        self.assertEqual(ps.latest_run_end(runs), dt.datetime(2026, 12, 21, 5, 45, 10, tzinfo=UTC))

    def test_no_refire_after_takeover(self):
        import punctual_scheduler as ps
        # 2026-11-30 (週一) 00:29 UTC 觸發過 pre_market_830; 上一輪 00:31 結束, 新一輪 00:31:30 開跑
        clock = {"now": dt.datetime(2026, 11, 30, 0, 31, 30, tzinfo=UTC)}
        calls = []

        def disp(repo, token, wf, ref, inputs):
            calls.append(inputs)
            return True, "204"
        ps.run(5, "o/r", "t", "main", now_fn=lambda: clock["now"],
               sleep_fn=lambda s: clock.__setitem__("now", clock["now"] + dt.timedelta(seconds=s)),
               dispatch_fn=disp, self_chain=False,
               prev_end_fn=lambda: dt.datetime(2026, 11, 30, 0, 31, 0, tzinfo=UTC))
        self.assertNotIn("pre_market_830", [c.get("slot") for c in calls])


if __name__ == "__main__":
    unittest.main()
