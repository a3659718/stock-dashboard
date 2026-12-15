"""股票代號 → 市場 (TW / US) 的唯一判斷 (2026-12-15)。

以前各模組各寫一份 `"TW" if sid.isdigit() else "US"`, 6 碼 + 字母的台股 ETF
(00981A 主動式、00679B 債券) 會被當成美股 → yfinance 抓不到、警報不會觸發。
"""
from __future__ import annotations

import re

_TW_RE = re.compile(r"^\d{4,6}[A-Z]?$")


def detect_market(symbol) -> str:
    """4-6 位數字 (可帶 1 個字母) → "TW"; 其他非空 → "US"; 空 → "UNKNOWN"。"""
    s = str(symbol or "").strip().upper()
    if not s:
        return "UNKNOWN"
    return "TW" if _TW_RE.match(s) else "US"
