"""Gemini 用量控制 (2026-12-12): 每分鐘上限、每日用量紀錄、持倉 / IPO 批次、催化劑快取。"""
import sys
import json
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from radar.analysis import gemini_client as g  # noqa: E402


class _Resp:
    def __init__(self, text):
        self.text = text


class ThrottleTests(unittest.TestCase):
    def setUp(self):
        g._sent.clear()
        g.STATS["waited_sec"] = 0

    def test_waits_when_limit_reached(self):
        clock = {"t": 1000.0}
        slept = []

        def fake_sleep(sec):
            slept.append(sec)
            clock["t"] += sec

        with patch.object(g.time, "monotonic", side_effect=lambda: clock["t"]), \
             patch.object(g.time, "sleep", side_effect=fake_sleep), \
             patch.dict("os.environ", {"GEMINI_RPM": "3"}):
            for _ in range(3):
                g._throttle()
            self.assertEqual(slept, [])            # 前 3 次不用等
            g._throttle()                          # 第 4 次要等到第 1 次滿 60 秒
        self.assertEqual(len(slept), 1)
        self.assertAlmostEqual(slept[0], 60.05, places=2)

    def test_old_requests_expire(self):
        with patch.object(g.time, "monotonic", side_effect=[0, 61, 61]), \
             patch.object(g.time, "sleep") as sl, patch.dict("os.environ", {"GEMINI_RPM": "1"}):
            g._throttle()
            g._throttle()                          # 61 秒後, 第一筆已過期
        sl.assert_not_called()


class UsageRecordTests(unittest.TestCase):
    def test_daily_usage_accumulates_and_formats(self):
        from radar.core import system_health as sh
        state = {}
        with patch.object(sh.watchlist_store, "load_monitor_state", side_effect=lambda: state), \
             patch.object(sh.watchlist_store, "save_monitor_state", side_effect=lambda s, immediate=False: state.update(s)):
            sh.record_gemini_usage({"calls": 30, "ok": 29, "fail": 1, "fallback": 2, "retry": 0, "waited_sec": 12})
            sh.record_gemini_usage({"calls": 20, "ok": 20, "fail": 0, "fallback": 0, "retry": 1, "waited_sec": 0})
            day = next(iter(state["gemini_usage"]))
            u = sh.gemini_usage(day)
            self.assertEqual((u["calls"], u["fail"], u["fallback"], u["runs"]), (50, 1, 2, 2))
            line = sh.fmt_gemini_usage_line(day)
        self.assertEqual(line, "🤖 Gemini 昨日 50 次 · 失敗 1 · 用備援 2 · 排隊 12 秒")

    def test_concurrent_runs_both_counted(self):
        """兩個 run 讀到同一份舊 state 後各自存檔: 合併後兩次都要算到 (2026-12-14)。"""
        from radar.core import system_health as sh
        import datetime as dt
        now = dt.datetime(2026, 12, 14, 3, 0)            # 台北 12/14 11:00
        base = {"gemini_usage": {"2026-12-14": {"calls": 5, "ok": 5, "runs": 1}}}   # 舊格式
        saved = []
        with patch.object(sh, "_now_utc", return_value=now), \
             patch.object(sh.watchlist_store, "load_monitor_state", side_effect=lambda: json.loads(json.dumps(base))), \
             patch.object(sh.watchlist_store, "save_monitor_state",
                          side_effect=lambda s, immediate=False: saved.append(s["gemini_usage"])):
            sh.record_gemini_usage({"calls": 30, "ok": 30})
            sh.record_gemini_usage({"calls": 20, "ok": 19, "fail": 1})
            merged = sh.merge_gemini_usage(saved[0], saved[1])    # 後存的那個跟已存的合併
            with patch.object(sh.watchlist_store, "load_monitor_state",
                              return_value={"gemini_usage": merged}):
                u = sh.gemini_usage("2026-12-14")
        self.assertEqual((u["calls"], u["fail"], u["runs"]), (55, 1, 3))

    def test_flush_state_unions_usage(self):
        """實際存檔路徑 (_flush_state) 也要聯集, 不是後寫的蓋掉先寫的。"""
        from radar.core import watchlist_store as ws, system_health as sh
        import datetime as dt
        persisted = {"gemini_usage": {"2026-12-14": {"t": {}, "r": {"A": [30, 30, 0, 0, 0, 0]}}}, "other": 1}
        ours = {"gemini_usage": {"2026-12-14": {"t": {}, "r": {"B": [20, 20, 0, 0, 0, 0]}}}}
        written = []
        with patch.object(sh, "_now_utc", return_value=dt.datetime(2026, 12, 14, 3, 0)), \
             patch.object(ws, "_read_persisted_raw", return_value=persisted), \
             patch.object(ws, "_atomic_write_text", side_effect=lambda path, blob: written.append(blob)), \
             patch.object(ws, "_get_sheet", return_value=None):
            ws._flush_state(ours)
        out = json.loads(written[-1])
        self.assertEqual(set(out["gemini_usage"]["2026-12-14"]["r"]), {"A", "B"})
        self.assertEqual(out["other"], 1)

    def test_old_days_folded_and_not_double_counted(self):
        from radar.core import system_health as sh
        import datetime as dt
        now = dt.datetime(2026, 12, 14, 3, 0)
        raw = {"2026-12-10": {"t": {}, "r": {"a": [10, 10, 0, 0, 0, 0], "b": [5, 4, 1, 0, 0, 0]}},
               "2026-12-13": {"t": {}, "r": {"c": [7, 7, 0, 0, 0, 0]}}}
        with patch.object(sh, "_now_utc", return_value=now):
            folded = sh.merge_gemini_usage({}, raw)
            self.assertEqual(folded["2026-12-10"]["r"], {})                # 前天以前收成合計
            self.assertEqual(folded["2026-12-10"]["t"]["calls"], 15)
            self.assertEqual(folded["2026-12-13"]["r"], raw["2026-12-13"]["r"])   # 昨天保留明細
            again = sh.merge_gemini_usage(folded, raw)                     # 舊快照的明細不能再加一次
        self.assertEqual(sh._gu_total(again["2026-12-10"])["calls"], 15)
        days = {f"2026-11-{d:02d}": {"calls": 1} for d in range(1, 29)}
        with patch.object(sh, "_now_utc", return_value=now):
            self.assertEqual(len(sh.merge_gemini_usage(days, {})), sh.GEMINI_USAGE_KEEP_DAYS)

    def test_no_calls_not_recorded(self):
        from radar.core import system_health as sh
        with patch.object(sh.watchlist_store, "save_monitor_state") as sv:
            sh.record_gemini_usage({"calls": 0})
        sv.assert_not_called()


class BatchingTests(unittest.TestCase):
    def test_holdings_one_call_per_five(self):
        from radar.analysis import holdings_analyzer as ha
        calls = []

        def fake_batch(entries):
            calls.append([e["item"]["stock_id"] for e in entries])
            # 故意漏回最後一檔 → 那一檔要改用規則式備案
            return {e["item"]["stock_id"]: {"action": "持有", "source": "ai"} for e in entries[:-1]}

        items = [{"stock_id": str(2300 + i), "name": f"股{i}"} for i in range(7)]
        fake_one = lambda item, with_ai=True: {"stock_id": item["stock_id"], "advice": None,  # noqa: E731
                                               "_raw": {"item": item, "tech": {"current": 100}, "chip": {}, "news": []}}
        with patch.object(ha.holdings_store, "load_holdings", return_value=items), \
             patch.object(ha, "_analyze_one", side_effect=fake_one), \
             patch.object(ha, "_gemini_batch_advice", side_effect=fake_batch):
            out = ha.analyze_all_holdings()
        self.assertEqual([len(c) for c in calls], [5, 2])          # 7 檔 → 2 次呼叫 (原本 7 次)
        sources = {r["stock_id"]: r["advice"].get("source") for r in out}
        self.assertEqual(sources["2304"], "rule")                  # 第一批漏回的那檔
        self.assertEqual(sources["2300"], "ai")
        self.assertTrue(all("_raw" not in r for r in out))

    def test_holdings_batch_bad_field_only_affects_that_field(self):
        """一檔回 "confidence":"高" 不能讓同批其他股票也退回規則建議 (2026-12-12)。"""
        from radar.analysis import holdings_analyzer as ha
        reply = ('[{"stock_id":"2330","action":"持有","confidence":80,"target_short":1100,'
                 '"stop_loss":980,"next_day_up_prob":55},'
                 '{"stock_id":"2317","action":"減碼","confidence":"高","target_short":"625~630",'
                 '"target_mid":"N/A","stop_loss":"1,050.5"}, "垃圾"]')

        class _R:
            text = reply
        entries = [{"item": {"stock_id": s, "name": s}, "tech": {"current": 100}, "chip": {}, "news": []}
                   for s in ("2330", "2317")]
        with patch("radar.analysis.ai_analyzer.gemini_available", return_value=True), \
             patch("radar.analysis.gemini_client.GenerativeModel") as GM:
            GM.return_value.generate_content.return_value = _R()
            out = ha._gemini_batch_advice(entries)
        self.assertEqual(set(out), {"2330", "2317"})
        self.assertEqual(out["2330"]["confidence"], 80)
        b = out["2317"]
        self.assertEqual((b["action"], b["confidence"], b["source"]), ("減碼", 50, "ai"))
        self.assertEqual((b["target_short"], b["target_mid"], b["stop_loss"]), (625.0, None, 1050.5))

    def test_ipo_batch_fills_cache(self):
        from radar.alerts import ipo_calendar_alert as ipo
        ipo._IPO_AI_CACHE.clear()
        reply = ('[{"stock_id":"7777","worth_buying":"yes","worth_reason":"題材熱"},'
                 '{"stock_id":"8888","worth_buying":"no","worth_reason":"估值貴"}]')

        class _M:
            n = 0

            def generate_content(self, prompt):
                _M.n += 1
                return _Resp(reply)
        with patch("radar.analysis.ai_analyzer.gemini_available", return_value=True), \
             patch("radar.analysis.ai_analyzer._get_model", return_value=_M()):
            ipos = [{"stock_id": "7777", "stock_name": "甲", "offer_price": 50},
                    {"stock_id": "8888", "stock_name": "乙", "offer_price": 80}]
            ipo._prefetch_ipo_analysis(ipos)
            a = ipo._gemini_analyze_ipo(ipos[0])
            b = ipo._gemini_analyze_ipo(ipos[1])
        self.assertEqual(_M.n, 1)                                  # 2 檔只問 1 次
        self.assertEqual((a["worth_buying"], b["worth_buying"]), ("yes", "no"))

    def test_catalyst_cache_only_asks_new_stocks(self):
        from radar.analysis import stock_catalyst as sc
        sc._CAT_CACHE.clear()
        asked = []

        def fake_batch(payload, market="TW"):
            asked.append([p["stock_id"] for p in payload])
            return {p["stock_id"]: f"{p['stock_id']} 催化劑" for p in payload}
        with patch.object(sc, "_gemini_batch_catalysts", side_effect=fake_batch), \
             patch.object(sc, "fetch_news_for_stock", return_value=[]):
            sc.annotate_picks_with_catalysts([{"stock_id": "2330"}, {"stock_id": "2317"}])
            out = sc.annotate_picks_with_catalysts([{"stock_id": "2330"}, {"stock_id": "2454"}])
        self.assertEqual(asked, [["2330", "2317"], ["2454"]])      # 2330 第二次用快取
        self.assertEqual(out, {"2330": "2330 催化劑", "2454": "2454 催化劑"})

    def test_tw_upside_no_longer_calls_target_estimator(self):
        from radar.screeners import upside_screener as us
        self.assertFalse(us.TW_GEMINI_TARGETS)


if __name__ == "__main__":
    unittest.main()
