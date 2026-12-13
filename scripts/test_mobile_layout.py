"""推播手機排版 (radar/notify/mobile_layout.py) 離線測試。"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from radar.notify import mobile_layout as ml  # noqa: E402


class WidthTests(unittest.TestCase):
    def test_cjk_and_emoji_are_double(self):
        self.assertEqual(ml.width("abc"), 3)
        self.assertEqual(ml.width("台積電"), 6)
        self.assertEqual(ml.width("📈"), 2)
        self.assertEqual(ml.visible_width("<b>台積</b> &amp; x"), 8)


class TidyTests(unittest.TestCase):
    def test_long_line_wraps_at_separators_without_splitting_items(self):
        line = ("<b>台積電</b> 2330 · 今日 +1.25% · 5日 +3.40% · 量比 1.35x · RSI 62.1 · "
                "距 MA20 +3.18% · 外資連買 5 日 · 投信 +1,234 張")
        out = ml.tidy(line).split("\n")
        self.assertGreater(len(out), 2)
        for o in out:
            self.assertLessEqual(ml.visible_width(o), ml.PHONE_COLS + 4, o)
        joined = " ".join(o.strip() for o in out)
        for item in ("今日 +1.25%", "量比 1.35x", "RSI 62.1", "距 MA20 +3.18%", "投信 +1,234 張"):
            self.assertIn(item, joined)                     # 每個項目完整留在同一行
        self.assertTrue(all(o.startswith("  ") for o in out[1:]))   # 續行縮 2 格

    def test_short_lines_untouched(self):
        s = "<b>加權指數</b> 23,456 · +0.52%\n  • 2330 台積電 +1.2%"
        self.assertEqual(ml.tidy(s), s)

    def test_indent_capped_and_alignment_spaces_collapsed(self):
        self.assertEqual(ml.tidy("       vs 開盤 23,000:   ▲120 點"), "    vs 開盤 23,000: ▲120 點")
        self.assertEqual(ml.tidy("   x"), "  x")

    def test_pre_and_code_untouched(self):
        pre = "<pre>日期    外資    投信\n12-01  +1,234   -56</pre>"
        self.assertEqual(ml.tidy("表\n" + pre), "表\n" + pre)
        self.assertEqual(ml.tidy("代號 <code>A   B</code>  x"), "代號 <code>A   B</code> x")

    def test_tag_spanning_separator_is_not_split(self):
        line = "<b>" + " · ".join(f"項目{i} +{i}.00%" for i in range(12)) + "</b>"
        self.assertEqual(ml.tidy(line), line)                # 拆開會產生不成對的 <b>, 寧可不動

    def test_link_kept_whole(self):
        line = " · ".join(f'<a href="https://example.com/{i}">新聞標題第{i}則</a>' for i in range(8))
        out = ml.tidy(line)
        self.assertEqual(out.count("<a href"), 8)
        self.assertEqual(out.count("</a>"), 8)
        for o in out.split("\n"):
            self.assertEqual(o.count("<a href"), o.count("</a>"))

    def test_dashed_section_header_becomes_bold_bar(self):
        self.assertEqual(ml.tidy("------ 美股隔夜行情 (參考) ------"), "<b>▍美股隔夜行情 (參考)</b>")
        self.assertEqual(ml.tidy("------ ⚠ 今日避開 (Top 5) ------"), "<b>▍⚠ 今日避開 (Top 5)</b>")
        self.assertEqual(ml.tidy("-----------"), "-----------")          # 純分隔線不動
        self.assertEqual(ml.tidy("漲跌 -3.2% --- 參考"), "漲跌 -3.2% --- 參考")

    def test_long_floats_rounded(self):
        self.assertEqual(ml.tidy("現價 226.49999999 · 台股 +1.2345678%"), "現價 226.50 · 台股 +1.23%")
        self.assertEqual(ml.tidy("RSI 52.1 · 0.12345"), "RSI 52.1 · 0.12")        # 4 位以下不動 / 5 位進位
        link = '<a href="https://x.com/a?v=1.123456789">標題 1.123456789</a>'
        self.assertEqual(ml.tidy(link), '<a href="https://x.com/a?v=1.123456789">標題 1.12</a>')
        self.assertEqual(ml.tidy("2026.12.10 版本 1.2.34567"), "2026.12.10 版本 1.2.34567")  # 日期 / 版本號不動

    def test_bare_ampersand_escaped(self):
        self.assertEqual(ml.tidy("S&P 500 · CNN F&G 29"), "S&amp;P 500 · CNN F&amp;G 29")
        self.assertEqual(ml.tidy("A &amp; B &lt;x&gt; &#39;"), "A &amp; B &lt;x&gt; &#39;")   # 已跳脫的不動
        self.assertEqual(ml.tidy('<a href="https://x.com/?a=1&b=2">R&D</a>'),
                         '<a href="https://x.com/?a=1&b=2">R&amp;D</a>')

    def test_ai_markdown_rendered(self):
        ai = "## 結論\n**WAIT**：等拉回\n* 進場：2,250 附近\n- 停損：跌破 MA20\n  * 子項目"
        self.assertEqual(ml.tidy(ai), "<b>結論</b>\n<b>WAIT</b>：等拉回\n• 進場：2,250 附近\n• 停損：跌破 MA20\n  • 子項目")
        # 不該被當成 Markdown 的: 負數、乘號、已經是 HTML 的
        self.assertEqual(ml.tidy("-3.2% · 2*3=6"), "-3.2% · 2*3=6")
        self.assertEqual(ml.tidy("<b>已粗體</b> **x**"), "<b>已粗體</b> <b>x</b>")

    def test_bold_not_converted_inside_tags_or_math(self):
        link = '<a href="https://x.com/**a**">連結</a> **重點**'
        self.assertEqual(ml.tidy(link), '<a href="https://x.com/**a**">連結</a> <b>重點</b>')
        self.assertEqual(ml.tidy("2**10 和 3**2"), "2**10 和 3**2")
        self.assertEqual(ml.tidy("結論**偏多**看待"), "結論<b>偏多</b>看待")

    def test_small_numbers_and_code_not_destroyed(self):
        self.assertEqual(ml.tidy("價格 0.0000123456"), "價格 0.000012")
        self.assertEqual(ml.tidy("<code>0.1234567</code> 與 226.49999999"), "<code>0.1234567</code> 與 226.50")
        self.assertEqual(ml.tidy("漲 1.2345678%"), "漲 1.23%")
        self.assertEqual(ml.tidy("比率 0.1234567"), "比率 0.12")

    def test_failure_returns_original(self):
        self.assertEqual(ml.tidy(""), "")
        self.assertEqual(ml.tidy(None), None)


class UsEarningsLineTests(unittest.TestCase):
    """美股開盤推播的財報提示: 只在快公布 / 剛公布時顯示。"""

    def test_only_near_events_shown(self):
        import datetime as dt
        from unittest.mock import patch
        from radar.notify import notifier as n
        from radar.core import clock
        today = dt.date(2026, 12, 10)
        with patch.object(clock, "market_today", return_value=today):
            far = {"days_until_next": 43, "next_earnings": dt.date(2027, 1, 22),
                   "last_earnings": dt.date(2026, 10, 28)}
            self.assertEqual(n._us_earnings_line(far), "")
            soon = dict(far, days_until_next=5, next_earnings=dt.date(2026, 12, 15))
            self.assertEqual(n._us_earnings_line(soon), "📅 財報 12/15（5 天後）")
            self.assertEqual(n._us_earnings_line(dict(soon, days_until_next=0)), "📅 財報 12/15（今天）")
            just = dict(far, last_earnings=dt.date(2026, 12, 8), last_surprise_pct=7.25)
            self.assertEqual(n._us_earnings_line(just), "📅 剛公布財報 12/08 · 驚喜 +7.2%")
            self.assertEqual(n._us_earnings_line({}), "")


if __name__ == "__main__":
    unittest.main()
