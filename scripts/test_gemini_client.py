"""radar/analysis/gemini_client.py 離線測試: 備援模型、重試、舊介面相容、用量統計。"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from radar.analysis import gemini_client as g  # noqa: E402


class _Err(Exception):
    def __init__(self, code):
        super().__init__(f"HTTP {code}")
        self.code = code


class _Raw:
    def __init__(self, text):
        self.text = text
        self.candidates = [object()]


class _FakeModels:
    def __init__(self, script):
        self.script = list(script)   # 依序: ("raise", code) 或 ("ok", text)
        self.calls = []

    def generate_content(self, model, contents, config):
        self.calls.append(model)
        kind, val = self.script.pop(0)
        if kind == "raise":
            raise _Err(val)
        return _Raw(val)


class _FakeClient:
    def __init__(self, script):
        self.models = _FakeModels(script)


class GeminiClientTests(unittest.TestCase):
    def setUp(self):
        for k in g.STATS:
            g.STATS[k] = 0
        os.environ.pop("GEMINI_MODEL", None)

    def _run(self, script):
        fake = _FakeClient(script)
        with patch.object(g, "_get_client", return_value=fake), patch.object(g.time, "sleep"):
            try:
                resp = g.GenerativeModel("gemini-2.5-flash").generate_content(
                    "hi", generation_config={"temperature": 0.3, "max_output_tokens": 50})
            except _Err as e:
                resp = e
        return resp, fake.models.calls

    def test_ignores_hardcoded_retired_model(self):
        resp, calls = self._run([("ok", "答案")])
        self.assertEqual(calls, [g.DEFAULT_MODEL])
        self.assertEqual(resp.text, "答案")
        self.assertEqual(resp.model, g.DEFAULT_MODEL)

    def test_quota_or_missing_model_falls_back(self):
        for code in (429, 404):
            resp, calls = self._run([("raise", code), ("ok", "備援回答")])
            self.assertEqual(calls, [g.DEFAULT_MODEL, g.FALLBACK_MODEL])
            self.assertEqual(resp.model, g.FALLBACK_MODEL)
        self.assertEqual(g.STATS["fallback"], 2)

    def test_server_error_retried_once(self):
        resp, calls = self._run([("raise", 503), ("ok", "第二次成功")])
        self.assertEqual(calls, [g.DEFAULT_MODEL, g.DEFAULT_MODEL])
        self.assertEqual(resp.text, "第二次成功")
        self.assertEqual(g.STATS["retry"], 1)

    def test_bad_request_raises_without_fallback(self):
        resp, calls = self._run([("raise", 400)])
        self.assertIsInstance(resp, _Err)                  # 呼叫端的 try/except 會接住 → 規則式備案
        self.assertEqual(calls, [g.DEFAULT_MODEL])
        self.assertEqual(g.STATS["fail"], 1)

    def test_model_override_from_env(self):
        os.environ["GEMINI_MODEL"] = "gemini-4-hydrogen"
        try:
            _, calls = self._run([("ok", "x")])
            self.assertEqual(calls, ["gemini-4-hydrogen"])
        finally:
            os.environ.pop("GEMINI_MODEL", None)

    def test_empty_text_never_raises(self):
        resp, _ = self._run([("ok", None)])
        self.assertEqual(resp.text, "")

    def test_no_module_uses_old_sdk_or_hardcoded_model(self):
        root = Path(__file__).resolve().parents[1]
        for p in list((root / "radar").rglob("*.py")) + list((root / "scripts").glob("*.py")) + [root / "app.py"]:
            if p.name.startswith("test_") or p.name == "gemini_client.py":
                continue
            src = p.read_text(encoding="utf-8")
            self.assertNotIn("import google.generativeai", src, str(p))


class AiOutputHonestyTests(unittest.TestCase):
    """AI 數字 vs 規則式備案要分得出來, AI 機率要能被驗證。"""

    def test_rule_fallback_has_no_fake_probability(self):
        from radar.analysis import closing_analyzer as ca
        cands = [{"stock_id": "2330", "name": "台積電", "score": 9.5,
                  "metrics": {"current": 1000, "today_pct": 1.2, "vol_compression": 0.7,
                              "range_compression": 0.4, "ma20_dist_pct": 1.1, "ma20_uptrend": True}}]
        out = ca._fallback_breakout(cands, 1)[0]
        self.assertEqual(out["picked_by"], "rule")
        self.assertIsNone(out["up_prob"])
        self.assertIsNone(out["target_pct"])

    def test_push_labels_ai_and_rule_differently(self):
        from radar.notify import notifier as n
        base = {"stock_id": "2330", "name": "台積電", "current": 1000.0, "today_pct": 1.2, "reason": "量縮整理"}
        ai = n.fmt_tw_close_analysis({"twii_close": 1, "next_day_picks": [dict(base, picked_by="ai", up_prob=61,
                                                                                    target_pct=1.5)]})
        rule = n.fmt_tw_close_analysis({"twii_close": 1, "next_day_picks": [dict(base, picked_by="rule", up_prob=None,
                                                                                      score=9.5)]})
        self.assertIn("AI 估隔日上漲機率 <b>61%</b>", ai)
        self.assertIn("AI 挑選", ai)
        self.assertIn("規則篩選", rule)
        self.assertNotIn("上漲機率", rule)

    def test_calibration_compares_stated_vs_actual(self):
        import datetime as dt
        from radar.core import signal_tracker as st
        today = (dt.datetime.utcnow() + dt.timedelta(hours=8)).date().isoformat()
        recs = ([{"signal_type": "next_day_breakout", "hit": i < 2, "predicted_at": today,
                  "extras": {"picked_by": "ai", "up_prob": 70}} for i in range(5)]
                + [{"signal_type": "next_day_breakout", "hit": True, "predicted_at": today,
                    "extras": {"picked_by": "rule", "up_prob": None}}])
        with patch.object(st, "load_records", return_value=recs):
            cal = st.ai_probability_calibration()
            self.assertEqual(cal, {"n": 5, "avg_prob": 70.0, "hit_pct": 40.0})   # 規則式那筆不算
            with patch.object(st, "accuracy_summary", return_value={"n": 0, "hit": 0, "pct": None}):
                block = st.fmt_accuracy_block()
        self.assertIn("AI 隔日上漲機率: 平均說 70% · 實際 40% (n=5, 偏樂觀)", block)


if __name__ == "__main__":
    unittest.main()
