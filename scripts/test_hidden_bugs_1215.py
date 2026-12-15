"""2026-12-15 隱藏 bug 稽核的 9 項修正 — 離線回歸測試 (全部用假資料, 不打網路)。"""
import datetime as dt
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

UTC = dt.timezone.utc


class SlotDedupPruneTests(unittest.TestCase):
    """#1 存檔時的聯集不能把已清掉的舊 claim 加回來 (state 只增不減 → 撐爆 Sheets 單格)。"""

    def test_union_drops_old_claims(self):
        from radar.core import watchlist_store as ws, push_dedup as pd_
        now = dt.datetime(2026, 12, 15, 2, 0)
        persisted = {"slot_dedup": {"tw_open@2026-11-01": "2026-11-01T01:32:00",
                                    "tw_open@2026-12-15": "2026-12-15T01:32:00"}}
        ours = {"slot_dedup": {"tw_mid@2026-12-15": "2026-12-15T01:50:00"}}
        written = []
        with patch.object(pd_, "_now", return_value=now), \
             patch.object(ws, "_read_persisted_raw", return_value=persisted), \
             patch.object(ws, "_atomic_write_text", side_effect=lambda p, b: written.append(b)), \
             patch.object(ws, "_get_sheet", return_value=None):
            ws._flush_state(ours)
        sd = json.loads(written[-1])["slot_dedup"]
        self.assertEqual(set(sd), {"tw_open@2026-12-15", "tw_mid@2026-12-15"})


class MonitorConcurrencyTests(unittest.TestCase):
    """#2 準時排程器的 monitor 跟 cron 的 monitor 要在同一個 concurrency 組。"""

    def test_dispatch_monitor_joins_sd_monitor(self):
        y = (ROOT / ".github/workflows/market_open_alert.yml").read_text(encoding="utf-8")
        group = next(l for l in y.splitlines() if l.strip().startswith("group:"))
        self.assertIn("github.event.inputs.market == 'monitor' && 'sd-monitor'", group)


def _daily_df(last_day: str, tz=None):
    idx = pd.bdate_range(end=last_day, periods=70, tz=tz)
    close = np.full(70, 100.0)
    close[-1] = 105.0
    vol = np.full(70, 1e6)
    vol[-1] = 4e6
    return pd.DataFrame({"Close": close, "Volume": vol, "High": close, "Low": close}, index=idx)


class StaleBarTests(unittest.TestCase):
    """#3 最後一根 K 棒不是今天 (休市 / 剛開盤還沒出) → 不能當今天的突破推。"""

    def _scan(self, df, now):
        from radar.alerts import volume_breakout_alert as vb
        from radar.core import clock
        from radar.data import data_sources as ds
        with patch.object(ds, "fetch_yf_history", return_value=df), \
             patch.object(clock, "_utc_now", return_value=now):
            return vb._scan_one_stock("2330", "TW")

    def test_yesterday_bar_not_alerted(self):
        now = dt.datetime(2026, 12, 15, 1, 5, tzinfo=UTC)           # 台北 12/15 09:05
        self.assertIsNone(self._scan(_daily_df("2026-12-14"), now))
        hit = self._scan(_daily_df("2026-12-15"), now)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["today_pct"], 5.0)

    def test_last_bar_helper_timezones(self):
        from radar.core import clock
        now_us = dt.datetime(2026, 12, 14, 15, 0, tzinfo=UTC)       # 美東 12/14 10:00
        df_us = _daily_df("2026-12-14", tz="America/New_York")
        self.assertTrue(clock.last_bar_is_today(df_us, "US", now_us))
        self.assertFalse(clock.last_bar_is_today(df_us.iloc[:-1], "US", now_us))
        with patch.object(clock, "ET_TZ", None):                    # 沒 tzdata 的備援
            self.assertTrue(clock.last_bar_is_today(df_us, "US", now_us))
        self.assertFalse(clock.last_bar_is_today(pd.DataFrame(), "TW", now_us))


class MorningBriefUsDateTests(unittest.TestCase):
    """#4 晨報 (台北 08:00) 判斷「今晚美股」要用台北日期, 不是紐約現在的日期。"""

    def test_uses_taipei_date(self):
        import morning_brief as mb
        from radar.core import holiday_check
        calls = []

        def spy(market, today=None):
            calls.append((market, today))
            return False
        fake_now = dt.datetime(2026, 12, 14, 0, 1)                   # UTC → 台北週一 08:01
        with patch.object(holiday_check, "is_market_closed_today", side_effect=spy), \
             patch.object(mb.dt, "datetime", wraps=dt.datetime) as m_dt:
            m_dt.utcnow.return_value = fake_now
            mb._section_today_focus()
        self.assertIn(("US", dt.date(2026, 12, 14)), calls)

    def test_holiday_results(self):
        from radar.core import holiday_check as hc
        got = {d: hc.is_market_closed_today("US", today=dt.date.fromisoformat(d))
               for d in ("2026-11-26", "2026-11-27", "2026-12-14", "2026-12-25")}
        self.assertEqual(got, {"2026-11-26": True, "2026-11-27": False,
                               "2026-12-14": False, "2026-12-25": True})


class BreakoutPickNormalizeTests(unittest.TestCase):
    """#5 AI 隔日上漲 Top 3: 代號整理、丟掉編造的代號、0.62 → 62%。"""

    def test_ids_and_probabilities(self):
        from radar.analysis import closing_analyzer as ca, ai_analyzer, gemini_client

        class R:
            text = ('{"results":[{"stock_id":"3017.TW","up_prob":0.62,"target_pct":"1.2%","reason":"r"},'
                    '{"stock_id":"9999","up_prob":70},'
                    '{"stock_id":"2330 台積電","up_prob":"55","target_pct":1,"reason":"r"}]}')

        class M:
            def __init__(self, *a, **k):
                pass

            def generate_content(self, *a, **k):
                return R()
        m = dict(current=100.0, today_pct=1.0, ma20=98, ma20_dist_pct=2.0, ma20_uptrend=True,
                 vol_compression=0.8, range_compression=0.5, pct_5d=1, pct_20d=2, today_vol_ratio=1.2)
        cands = [{"stock_id": "3017", "name": "奇鋐", "score": 7, "metrics": m},
                 {"stock_id": "2330", "name": "台積電", "score": 6, "metrics": m}]
        with patch.object(ai_analyzer, "gemini_available", return_value=True), \
             patch.object(ai_analyzer, "get_gemini_key", return_value="x"), \
             patch.object(gemini_client, "configure"), \
             patch.object(gemini_client, "GenerativeModel", M):
            out = ca._gemini_finalize_breakout(cands, 3)
        self.assertEqual([(o["stock_id"], o["name"], o["current"], o["up_prob"]) for o in out],
                         [("3017", "奇鋐", 100.0, 62), ("2330", "台積電", 100.0, 55)])
        self.assertEqual(out[0]["target_pct"], 1.2)

    def test_prob_helper(self):
        from radar.analysis import closing_analyzer as ca
        self.assertEqual([ca._prob_pct(v) for v in (0.62, 62, "65%", None, "高", 130)],
                         [62, 62, 65, 50, 50, 100])


class TimeoutAtexitTests(unittest.TestCase):
    """#6 卡住的 check 不能拖住 atexit (monitor 的 claim / 上限只在 atexit 寫入)。"""

    def test_atexit_not_blocked(self):
        code = r'''
import ast, atexit, time
src = open(r"%s", encoding="utf-8").read()
fn = next(n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == "_run_with_timeout")
ns = {}; exec(compile(ast.Module([fn], []), "x", "exec"), ns)
t0 = time.time()
atexit.register(lambda: print("ATEXIT %%.1f" %% (time.time() - t0), flush=True))
print("R", ns["_run_with_timeout"](lambda: time.sleep(8), "stuck", timeout_sec=1, default="D"), flush=True)
print("R", ns["_run_with_timeout"](lambda: 1 / 0, "err", timeout_sec=1, default="E"), flush=True)
print("R", ns["_run_with_timeout"](lambda: 42, "ok", timeout_sec=1), flush=True)
''' % (ROOT / "scripts/market_open_alert.py").as_posix()
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                             encoding="utf-8", timeout=30).stdout
        self.assertIn("R D", out)
        self.assertIn("R E", out)
        self.assertIn("R 42", out)
        t = float(out.split("ATEXIT")[1].split()[0])
        self.assertLess(t, 4.0)                                      # 以前要等到 8 秒


class MarketCodeTests(unittest.TestCase):
    """#7 6 碼 / 帶字母的台股 ETF 要認成 TW。"""

    def test_detect(self):
        from radar.core.market_code import detect_market
        from radar.analysis import entry_evaluator as ee
        for code, mk in [("2330", "TW"), ("0050", "TW"), ("006208", "TW"), ("00981A", "TW"),
                         ("00679B", "TW"), ("1234A", "TW"), ("NVDA", "US"), ("BRK.B", "US"), ("", "UNKNOWN")]:
            self.assertEqual(detect_market(code), mk, code)
            self.assertEqual(ee.detect_market(code), mk, code)


class AsofDedupTests(unittest.TestCase):
    """#8 同一檔、同一訊號、同一個價格基準日只記一筆 (跨台北午夜的 us_open / us_mid)。"""

    def test_same_asof_next_day_not_recorded_twice(self):
        from radar.core import signal_tracker as st_
        records = []

        def fake_mutate(fn):
            return fn(records)
        spec = {"stock_id": "2330", "name": "台積電", "current": 1000}
        with patch.object(st_, "_mutate_signals_atomically", side_effect=fake_mutate):
            with patch.object(st_, "_today_str", return_value="2026-12-15"):
                st_.record_batch("potential_pick", [spec], market="TW", asof="2026-12-15")
            with patch.object(st_, "_today_str", return_value="2026-12-16"):
                st_.record_batch("potential_pick", [spec], market="TW", asof="2026-12-15")
                st_.record_batch("potential_pick", [spec], market="TW", asof="2026-12-16")
        self.assertEqual(len(records), 2)
        self.assertEqual(sorted(r["extras"]["asof"] for r in records), ["2026-12-15", "2026-12-16"])


class PreOpenRecordTests(unittest.TestCase):
    """#9 台股 09:00 前 / 休市日不記開盤訊號。"""

    def test_session_gate(self):
        from radar.screeners import market_open_picks as mop
        from radar.core import clock, holiday_check

        def at(h, m=0):
            return dt.datetime(2026, 12, 15, h, m, tzinfo=clock.TPE_TZ)
        with patch.object(holiday_check, "is_market_closed_today", return_value=False):
            with patch.object(clock, "tpe_now", return_value=at(8, 40)):
                self.assertFalse(mop._tw_session_started_today())
            with patch.object(clock, "tpe_now", return_value=at(9, 32)):
                self.assertTrue(mop._tw_session_started_today())
        with patch.object(holiday_check, "is_market_closed_today", return_value=True), \
             patch.object(clock, "tpe_now", return_value=at(10)):
            self.assertFalse(mop._tw_session_started_today())


if __name__ == "__main__":
    unittest.main()
