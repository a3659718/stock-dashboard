"""2026-12-23 第四輪隱藏 bug 稽核的 12 項修正 — 離線回歸測試 (全部用假資料, 不打網路)。"""
import datetime as dt
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from test_hidden_bugs_1221 import _MemState  # noqa: E402

UTC = dt.timezone.utc


def _bars(last_utc: str, price: float) -> pd.DataFrame:
    t = pd.Timestamp(last_utc, tz="UTC")
    return pd.DataFrame({"Datetime": [t - pd.Timedelta(minutes=5), t], "Close": [price, price]})


class _TmpCwd:
    """本機檔 (watchlist.json / holdings.json / tracking_history.csv) 都是相對路徑 → 換到暫存目錄。"""

    def __enter__(self):
        self._old = os.getcwd()
        self._d = tempfile.TemporaryDirectory()
        os.chdir(self._d.name)

    def __exit__(self, *a):
        os.chdir(self._old)
        self._d.cleanup()


class StopLossCoverageTests(unittest.TestCase):
    """#1 #3 #4 #5"""

    def _check(self, holdings, df, now):
        from radar.alerts import holdings_tracker as ht
        from radar.core import clock, holdings_store
        with patch.object(holdings_store, "load_holdings", return_value=holdings), \
             patch.object(ht.ds, "fetch_yf_history", return_value=df), \
             patch.object(clock, "_utc_now", return_value=dt.datetime.fromisoformat(now).replace(tzinfo=UTC)):
            return ht.check_stop_loss_breaches()

    @staticmethod
    def _sl(sid, stop, **kw):
        return {"holdings_tracker": {"stop_loss": {sid: {"stop_loss": stop, "set_date": "2026-12-20", **kw}}}}

    def test_monitor_and_closes_check_stops(self):
        src = (ROOT / "scripts/market_open_alert.py").read_text(encoding="utf-8")
        for tag in ('"monitor"', '"tw_close"', '"us_close"', "market"):
            self.assertIn(f"_push_stop_loss_breaches({tag})", src)

    def test_us_session_across_taipei_midnight_pushes_once(self):
        h = [{"stock_id": "NVDA", "market": "US"}]
        with _MemState(self._sl("NVDA", 180.0, source="tg_button")):
            first = self._check(h, _bars("2026-12-22 15:40", 175), "2026-12-22T15:45")   # 台北 23:45
            again = self._check(h, _bars("2026-12-22 16:10", 174), "2026-12-22T16:15")   # 台北隔天 00:15
            next_morning = self._check(h, _bars("2026-12-22 20:55", 174), "2026-12-23T01:32")
        self.assertEqual([a["alert_type"] for a in first], ["breach"])
        self.assertEqual(again + next_morning, [])

    def test_stale_bar_not_checked(self):
        with _MemState(self._sl("2330", 950.0)):
            got = self._check([{"stock_id": "2330", "market": "TW"}], _bars("2026-12-22 05:25", 900),
                              "2026-12-23T01:05")
        self.assertEqual(got, [])

    def test_send_failure_rolls_back(self):
        import market_open_alert as moa
        from radar.alerts import holdings_tracker as ht
        from radar.notify import notifier
        a = [{"stock_id": "2330", "alert_type": "breach", "current": 900, "stop_loss": 950, "breach_pct": -5}]
        with _MemState(self._sl("2330", 950.0, fired_date="2026-12-23", fired_stop=950.0)) as m, \
             patch.object(ht, "check_stop_loss_breaches", return_value=a), \
             patch.object(notifier, "send_message", return_value=(False, "x")):
            moa._push_stop_loss_breaches("monitor")
            self.assertEqual(m.state["holdings_tracker"]["stop_loss"]["2330"]["fired_date"], "")

    def test_intraday_module_no_longer_judges_stop(self):
        from radar.alerts import holdings_intraday_alert as hi
        now = pd.Timestamp.now(tz="UTC").floor("min")
        df = pd.DataFrame({"Datetime": [now - pd.Timedelta(days=1), now, now],
                           "Open": [950.0] * 3, "High": [950.0] * 3, "Close": [950.0, 945, 940]})
        with patch.object(hi, "_is_tw_session", return_value=True), \
             patch.object(hi.ds, "fetch_yf_history", return_value=df):
            self.assertIsNone(hi._eval_holding_intraday({"stock_id": "2330", "market": "TW", "stop_price": 945}))

    def test_rebought_holding_ignores_old_stop(self):
        with _MemState(self._sl("2330", 1400.0)) as m:
            got = self._check([{"stock_id": "2330", "market": "TW", "added_date": "2026-12-23"}],
                              _bars("2026-12-23 02:00", 1000), "2026-12-23T02:05")
            self.assertEqual(got, [])
            self.assertNotIn("2330", m.state["holdings_tracker"]["stop_loss"])

    def test_remove_holding_clears_stop(self):
        from radar.core import holdings_store as hs
        with _TmpCwd(), _MemState(self._sl("2330", 1400.0, source="tg_button")) as m, \
             patch.object(hs, "_get_sheet", return_value=_Sheet([{"stock_id": "2330"}])):
            self.assertTrue(hs.remove_holding("2330"))
            self.assertEqual(m.state["holdings_tracker"]["stop_loss"], {})

    def test_stop_resets_only_once_after_breach(self):
        from radar.alerts import holdings_tracker as ht
        from radar.core import clock
        got = []
        with _MemState(self._sl("2330", 930.0, fired_date="2026-12-21")) as m:
            for day, sug in (("2026-12-21", 840), ("2026-12-22", 800), ("2026-12-23", 770)):
                with patch.object(clock, "tpe_today_str", return_value=day):
                    ht.update_stop_loss_state([{"stock_id": "2330", "advice": {"stop_loss": sug}}])
                got.append(m.state["holdings_tracker"]["stop_loss"]["2330"]["stop_loss"])
        self.assertEqual(got, [840.0, 840.0, 840.0])

    def test_very_old_prediction_not_validated_with_wrong_day(self):
        from radar.alerts import holdings_tracker as ht
        from radar.core import clock
        idx = pd.bdate_range("2026-11-23", "2026-12-22")
        st = {"holdings_tracker": {"predictions": {"2026-11-09": {"NVDA": {"current_when_predicted": 200.0}}}}}
        with _MemState(st), patch.object(clock, "tpe_today", return_value=dt.date(2026, 12, 23)), \
             patch.object(ht.ds, "fetch_yf_history", return_value=pd.DataFrame({"Close": [300.0] * len(idx)}, index=idx)):
            self.assertEqual(ht.evaluate_pending_predictions(), 0)


class _Sheet:
    def __init__(self, rows, read_err=False, write_err=False):
        self.rows, self.read_err, self.write_err, self.writes = rows, read_err, write_err, []

    def get_all_records(self, **_k):
        if self.read_err:
            raise RuntimeError("429 read quota")
        return [dict(r) for r in self.rows]

    def update(self, values=None, range_name=None):
        if self.write_err:
            raise RuntimeError("429 write quota")
        self.writes.append(values)
        self.rows = [dict(zip(values[0], v)) for v in values[1:] if v[0]]

    def append_row(self, v):
        self.appended = getattr(self, "appended", []) + [v]

    def append_rows(self, vs):
        from radar.core import tracker
        self.batches = getattr(self, "batches", 0) + 1
        self.rows += [dict(zip(tracker.SNAPSHOT_COLUMNS, v)) for v in vs]


class ListWipeTests(unittest.TestCase):
    """#2 讀不到雲端就不能存檔; 寫失敗不能說成功。"""

    def _stores(self):
        from radar.core import holdings_store as hs, watchlist_store as ws
        return [(hs, lambda s: patch.object(hs, "_get_sheet", return_value=s), hs.add_holding, hs.remove_holding,
                 hs.load_holdings),
                (ws, lambda s: patch.object(ws, "_get_sheet", return_value=s), ws.add_to_watchlist,
                 ws.remove_from_watchlist, ws.load_watchlist)]

    def _run(self, sheet, fn, patcher, configured=True):
        from radar.core import watchlist_store as ws
        with _TmpCwd(), _MemState(), patcher(sheet), patch("time.sleep"), \
             patch.object(ws, "sheets_configured", return_value=configured):
            return fn()

    def test_read_failure_never_writes(self):
        for _m, p, add, rm, _l in self._stores():
            for fn in (lambda: add("2317"), lambda: rm("2454")):
                sh = _Sheet([{"stock_id": "2330"}, {"stock_id": "2454"}], read_err=True)
                self.assertFalse(self._run(sh, fn, p))
                self.assertEqual(sh.writes, [])

    def test_cannot_connect_is_failure(self):
        for _m, p, add, _rm, _l in self._stores():
            self.assertFalse(self._run(None, lambda: add("2317"), p))

    def test_write_failure_reported_and_local_untouched(self):
        for m, p, add, _rm, _l in self._stores():
            f = getattr(m, "HOLDINGS_FILE", None) or m.WATCHLIST_FILE

            def fn():
                return add("2317"), f.exists()
            self.assertEqual(self._run(_Sheet([{"stock_id": "2330"}], write_err=True), fn, p), (False, False))

    def test_normal_add_keeps_others(self):
        for _m, p, add, rm, _l in self._stores():
            sh = _Sheet([{"stock_id": "2330"}, {"stock_id": "0050"}])
            self.assertTrue(self._run(sh, lambda: add("2317"), p))
            self.assertEqual([r["stock_id"] for r in sh.rows], ["2330", "0050", "2317"])
            self.assertTrue(self._run(sh, lambda: rm("0050"), p))
            self.assertEqual([r["stock_id"] for r in sh.rows], ["2330", "2317"])

    def test_local_only_still_works(self):
        for _m, p, add, _rm, load in self._stores():
            got = self._run(None, lambda: (add("2330"), [x["stock_id"] for x in load()]), p, configured=False)
            self.assertEqual(got, (True, ["2330"]))


class DataSourceTests(unittest.TestCase):
    """#6 #7 #8 #12"""

    def test_revenue_yoy_from_same_month_last_year(self):
        from radar.analysis import stock_deep_analyzer as sda
        rows = []
        for i in range(18):   # 營收月 2025-06 ~ 2026-11, 公布月 +1
            m0 = pd.Period("2025-06", "M") + i
            rows.append({"date": (m0 + 1).strftime("%Y-%m-01"), "revenue": 100 if m0.year == 2025 else 150,
                         "revenue_month": m0.month, "revenue_year": m0.year})
        with patch.object(sda.ds, "_finmind_get",
                          side_effect=lambda d, **k: pd.DataFrame(rows) if "Revenue" in d else pd.DataFrame()):
            f = sda.fetch_fundamental_metrics.__wrapped__("2330")
        self.assertEqual(f["latest_revenue_yoy"], 50.0)
        self.assertEqual(f["monthly_revenue"][-1]["date"], "2026-11")   # 營收所屬月, 不是公布月
        self.assertEqual(f["revenue_trend"], "平穩")

    _FORM = {"fields": ["序號", "抽籤日期", "證券名稱", "證券代號", "發行市場", "申購開始日", "申購結束日", "承銷股數",
                        "實際承銷股數", "承銷價(元)", "實際承銷價(元)", "撥券日期(上市、上櫃日期)", "主辦券商", "申購股數",
                        "總承銷金額(元)", "總合格件", "中籤率(%)", "取消公開抽籤 "],
             "data": [
        ["1", "", "饗賓", "7883", "初上市", "", "", "", "", "192", "188.55", "116/01/05", "", "", "", "", "", ""],
        ["2", "", "神達", "3706", "上市增資", "", "", "", "", "52", "52", "115/12/29", "", "", "", "", "", ""],
        ["3", "", "吉晟生", "7762", "初上櫃", "", "", "", "", "36.4", "---", "115/12/29", "", "", "", "", "", ""],
        ["4", "", "宏偉", "4565", "初上櫃", "", "", "", "", "72", "72", "115/12/23", "", "", "", "", "", ""],
        ["5", "", "宏偉", "4565", "初上櫃", "", "", "", "", "90", "---", "115/12/29", "", "", "", "", "", "取消申購"],
        ["6", "", "取消的", "7777", "初上市", "", "", "", "", "50", "---", "115/12/29", "", "", "", "", "", "取消申購"]]}

    def test_tw_new_listings_from_twse(self):
        from radar.alerts import ipo_calendar_alert as ipo
        got = {x["stock_id"]: (x["list_date"], x["offer_price"], x["board"]) for x in ipo._parse_public_form(self._FORM)}
        self.assertEqual(got, {"7883": ("2027-01-05", 188.55, "上市"), "7762": ("2026-12-29", 36.4, "上櫃"),
                               "4565": ("2026-12-23", 72.0, "上櫃")})
        with patch.object(ipo, "_tw_new_listings", return_value=ipo._parse_public_form(self._FORM)), \
             patch.object(ipo.clock, "tpe_today", return_value=dt.date(2026, 12, 23)):
            self.assertEqual([x["stock_id"] for x in ipo.check_today_listing()], ["4565"])
            self.assertEqual([x["stock_id"] for x in ipo.check_next_week_listings()], ["7762"])

    def test_us_ipo_single_price(self):
        from radar.alerts import ipo_calendar_alert as ipo

        class R:
            status_code = 200

            @staticmethod
            def json():
                return {"ipoCalendar": [{"symbol": s, "date": "2026-12-29", "price": p} for s, p in
                                        (("A", "10.00"), ("B", "18.00-20.00"), ("C", ""), ("D", None), ("E", 12))]}
        with patch("requests.get", return_value=R()), \
             patch("radar.data.data_sources.get_finnhub_token", return_value="t"):
            got = {x["stock_id"]: (x["offer_price_low"], x["offer_price_high"]) for x in ipo.check_us_ipos_next_week()}
        self.assertEqual(got, {"A": (10, 10), "B": (18, 20), "C": (0, 0), "D": (0, 0), "E": (12, 12)})

    def test_holdings_news_uses_market_suffix(self):
        from radar.analysis import holdings_analyzer as ha
        calls = []

        def fake(sym, max_n=6):
            calls.append(sym)
            return [{"title": "t", "publisher": "p", "link": "u"}] if sym in ("NVDA", "8069.TWO") else []
        with patch.object(ha.ds, "fetch_yahoo_news", side_effect=fake):
            self.assertEqual(len(ha._fetch_news("NVDA", "")), 1)
            self.assertEqual(len(ha._fetch_news("8069", "")), 1)
        self.assertEqual(calls, ["NVDA", "8069.TW", "8069.TWO"])

    def test_cancel_clears_all_closed_marks(self):
        from radar.core import holiday_check as hc
        from radar.notify import tg_bot
        d = dt.date(2026, 12, 23)
        self.assertEqual(tg_bot.parse_closed_arg("取消", d), ("all", False))
        self.assertEqual(tg_bot.parse_closed_arg("取消 明天", d), ("2026-12-24", False))
        with _MemState({"market_closed_override": {"TW": ["2099-01-01"]}}):
            self.assertEqual(hc.set_manual_closed("TW", "all", False), [])


class WebTests(unittest.TestCase):
    """#9 #10 #12 — app.py 是整頁腳本, 只取出要測的那幾段執行。"""

    SRC = (ROOT / "app.py").read_text(encoding="utf-8")

    def _block(self, start, end):
        import textwrap
        i = self.SRC.index(start)
        i = self.SRC.rindex("\n", 0, i) + 1
        return textwrap.dedent(self.SRC[i:self.SRC.index(end, i)])

    def test_stop_reference_below_price(self):
        code = self._block("            stop_px = None\n", "            # 短期目標: R:R 2:1")
        for px, ma, want in ((100, 111.11, 93.0), (100, 95, 92.15), (100, None, 93.0), (None, 95, None)):
            ns = {"ma20": ma, "cur_px": px}
            exec(code, ns)
            self.assertEqual(ns["stop_px"], want)

    def test_letter_etfs_are_tw(self):
        from radar.analysis import stock_analyzer as sa
        ns = {}
        exec(self._block("def parse_watchlist", "watchlist = parse_watchlist"), ns)
        self.assertEqual(ns["parse_watchlist"]("2330, 00981a 00679B NVDA 12"), ["2330", "00981A", "00679B"])
        self.assertFalse(sa.is_us_symbol("00981A"))
        self.assertTrue(sa.is_us_symbol("NVDA"))

    def test_banner_closed_on_holiday(self):
        code = self._block("def _is_holiday", "st.markdown(\n    f\"<div class='date-banner'>")
        for day, want in ((25, "🔴"), (24, "✅")):
            ns = {"_tw_now": dt.datetime(2026, 12, day, 10, 0), "_us_now": dt.datetime(2026, 12, day, 11, 0)}
            from radar.core import holiday_check as hc
            with patch.object(hc, "_manual_closed_days", return_value=set()):
                exec(code, ns)
            self.assertTrue(ns["_tw_state"].startswith(want))
            self.assertTrue(ns["_us_state"].startswith(want))


class TrackerTests(unittest.TestCase):
    """#11"""

    CSV = ("snapshot_date,stock_id,base_price\n2026/12/22,0050,100\n2026/12/22,0050,101\n2026/12/22,2330,900\n").encode()

    def test_rescan_counts_once_and_batches(self):
        from radar.core import tracker as t
        df = pd.DataFrame([{"stock_id": "0050", "現價": 100}, {"stock_id": "2330", "現價": 900}])
        sh = _Sheet([])
        with _TmpCwd(), patch.object(t, "_get_gsheet_client", return_value=sh):
            for _ in range(3):
                self.assertTrue(t.save_snapshot(df, "2026-12-23")["ok"])
            h = t.load_history()
        self.assertEqual(sh.batches, 3)
        self.assertEqual(h["stock_id"].tolist(), ["0050", "2330"])

    def test_import_keeps_zeros_and_reaches_sheet(self):
        from radar.core import tracker as t
        for sh in (None, _Sheet([{"snapshot_date": "2026-12-22", "stock_id": "2330", "base_price": "880"}])):
            with _TmpCwd(), patch.object(t, "_get_gsheet_client", return_value=sh):
                self.assertTrue(t.import_history_from_csv(self.CSV)["ok"])
                self.assertTrue(t.import_history_from_csv(self.CSV)["ok"])   # 重複匯入不增加
                h = t.load_history()
            self.assertEqual(sorted(h["stock_id"]), ["0050", "2330"])
            if sh:
                self.assertEqual(len(sh.rows), 2)
                self.assertEqual(h.set_index("stock_id")["base_price"]["2330"], "880")   # 原有的不被蓋掉

    def test_import_rejects_other_csv(self):
        from radar.core import tracker as t
        with _TmpCwd(), patch.object(t, "_get_gsheet_client", return_value=None):
            self.assertFalse(t.import_history_from_csv(b"a,b\n1,2\n")["ok"])


def _py312_only_fstrings(src: str) -> list:
    """GitHub Actions 跑 Python 3.11: f-string 的 {} 裡不能用同一種引號或反斜線 (3.12+ 才行)。"""
    import io
    import tokenize
    bad, stack = [], []
    for t in tokenize.generate_tokens(io.StringIO(src).readline):
        name = tokenize.tok_name[t.type]
        if name == "FSTRING_END":
            stack.pop()
            continue
        if name not in ("FSTRING_START", "STRING"):
            continue
        q = t.string.lstrip("rRfFbBuU")
        q = q[:3] if q[:3] in ('"""', "'''") else q[:1]
        if stack and (q in stack or (name == "STRING" and "\\" in t.string)):
            bad.append(t.start[0])
        if name == "FSTRING_START":
            stack.append(q)
    return bad


@unittest.skipIf(sys.version_info < (3, 12), "3.11 直接就會 SyntaxError")
class Py311SyntaxTests(unittest.TestCase):
    def test_no_py312_only_fstrings(self):
        self.assertEqual(_py312_only_fstrings('x = f"{f"{1}"}"\n'), [1])
        for f in [ROOT / "app.py", *ROOT.glob("radar/**/*.py"), *ROOT.glob("scripts/*.py")]:
            self.assertEqual(_py312_only_fstrings(f.read_text(encoding="utf-8-sig")), [], f)


if __name__ == "__main__":
    unittest.main()
