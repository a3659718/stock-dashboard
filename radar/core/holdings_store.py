"""
holdings_store.py
台股持倉清單 — 跟 watchlist 完全分開.

差別:
  watchlist  = 觀察名單, 只在價格穿越門檻時推警報
  holdings   = 已持有, 每天 tw_close 做完整分析 (技術+籌碼+新聞+Gemini)

最多 15 檔 TW, 持久化到 Google Sheets (跟 watchlist 共用 service account).
"""

from __future__ import annotations

from radar.core import market_code as _mcode  # 代號 → TW / US (6 碼 / 帶字母的 ETF)
import datetime as dt
from radar.core import clock
import json
from pathlib import Path
from typing import Dict, List, Optional


HOLDINGS_FILE = Path("holdings.json")
MAX_HOLDINGS = 15


# ---------------------------------------------------------------------------
# Google Sheets backend (重用 watchlist 的 _get_sheet)
# ---------------------------------------------------------------------------
def _get_sheet():
    try:
        from radar.core import watchlist_store
        return watchlist_store._get_sheet("holdings")
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 正規化
# ---------------------------------------------------------------------------
def _normalize(d: Dict) -> Dict:
    out = {
        "stock_id": str(d.get("stock_id", "")).strip().upper(),
        "name": str(d.get("name", "")).strip(),
        "entry_price": d.get("entry_price"),
        "shares": d.get("shares"),
        "note": str(d.get("note", "")).strip(),
        "added_date": str(d.get("added_date", "")).strip(),
        # HIGH-C1 fix: 保留 market + stop_price 給 holdings_intraday_alert 用
        # market: 沒設則用 stock_id 自動判 (4-5 碼數字 → TW, 否則 US)
        "market": (str(d.get("market", "")).strip().upper() or
                   _mcode.detect_market(d.get("stock_id", ""))),
        "stop_price": d.get("stop_price"),
    }
    try:
        out["entry_price"] = float(out["entry_price"]) if out["entry_price"] not in (None, "", 0, 0.0) else None
    except Exception:
        out["entry_price"] = None
    try:
        out["shares"] = int(out["shares"]) if out["shares"] not in (None, "", 0, 0.0) else None
    except Exception:
        out["shares"] = None
    try:
        out["stop_price"] = float(out["stop_price"]) if out["stop_price"] not in (None, "", 0, 0.0) else None
    except Exception:
        out["stop_price"] = None
    return out


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------
def load_holdings() -> List[Dict]:
    sheet = _get_sheet()
    if sheet is not None:
        try:
            data = sheet.get_all_records(numericise_ignore=["all"])  # 保留 0050 這類前導零代號
            if data:
                return [_normalize(d) for d in data][:MAX_HOLDINGS]
        except Exception:
            pass
    if HOLDINGS_FILE.exists():
        try:
            data = json.loads(HOLDINGS_FILE.read_text(encoding="utf-8"))
            return [_normalize(d) for d in data][:MAX_HOLDINGS]
        except Exception:
            return []
    return []


def save_holdings(items: List[Dict]) -> bool:
    items = items[:MAX_HOLDINGS]
    items = [_normalize(d) for d in items]
    try:
        # Bug fix: 改用 atomic 寫入 (寫 tmp 再 os.replace), 避免併發 cron/Streamlit 讀到半寫的壞檔.
        from radar.core import watchlist_store
        watchlist_store._atomic_write_text(
            HOLDINGS_FILE,
            json.dumps(items, ensure_ascii=False, indent=2),
        )
    except Exception:
        pass
    sheet = _get_sheet()
    if sheet is not None:
        try:
            # Bug fix (race condition): 原本 clear() 後逐列 append_row(), 中間有空窗,
            # 併發 reader 會讀到清空後、尚未寫完的表, 把持倉當成空清單; 中途失敗也會
            # 永久留下不完整資料。改用跟 watchlist_store 一致的單次 update() 整格覆寫,
            # 不 clear(), 詳見 watchlist_store._write_sheet_grid 註解。
            from radar.core import watchlist_store
            # Bug fix: 原本 cols 只有 A:F, 而 _normalize() 刻意保留的 market / stop_price
            # (holdings_intraday_alert.py 真的拿 stop_price 當停損判斷) 不在裡面 →
            # _write_sheet_grid 只覆寫 A1:F16, G 欄原地不動。一旦 remove_holding() 刪掉
            # 中間一檔, A:F 整體上移一列而手動加在 G 欄的 stop_price 不動 → 每檔的停損價
            # 都掛到「別人」身上, 推出錯誤的「跌破停損 xxx」或該跌破時不推。
            # stop_price 放在第 7 欄 (G) —— 跟手動加欄最可能的位置一致, 值會從讀進來的
            # 紀錄原樣寫回, 不會掉。market 放第 8 欄 (H)。
            cols = ["stock_id", "name", "entry_price", "shares", "note", "added_date",
                    "stop_price", "market"]
            watchlist_store._write_sheet_grid(sheet, cols, items, MAX_HOLDINGS)
            return True
        except Exception:
            pass
    return True


def add_holding(stock_id: str, name: str = "", entry_price: Optional[float] = None,
                shares: Optional[int] = None, note: str = "",
                stop_price: Optional[float] = None,
                market: Optional[str] = None) -> bool:
    """新增 / 更新一檔持倉。

    stop_price: 使用者自訂停損價 — holdings_intraday_alert 與 holdings_tracker 會用它
      判斷「跌破停損」。原本 _normalize() 有保留這個欄位, 但沒有任何 API 寫得進去
      (唯一途徑是手動在 Google Sheet 加一欄, 而那會因為 A:F 覆寫而錯行), 現在補上。
    market: 不給就由 _normalize() 依代號自動判 (純數字 → TW, 其餘 → US)。
    """
    items = load_holdings()
    sid = str(stock_id).strip().upper()
    if not sid:
        return False
    found = False
    for i in items:
        if str(i.get("stock_id", "")).upper() == sid:
            i["name"] = name or i.get("name", "")
            if entry_price is not None:
                i["entry_price"] = entry_price
            if shares is not None:
                i["shares"] = shares
            if note:
                i["note"] = note
            if stop_price is not None:
                i["stop_price"] = stop_price
            if market:
                i["market"] = str(market).strip().upper()
            found = True
            break
    if not found:
        if len(items) >= MAX_HOLDINGS:
            return False
        new = {
            "stock_id": sid,
            "name": name,
            "entry_price": entry_price,
            "shares": shares,
            "note": note,
            "added_date": clock.tpe_today().isoformat(),  # 使用者看到的日期 = 台北 (#16)
            "stop_price": stop_price,
        }
        if market:
            new["market"] = str(market).strip().upper()
        items.append(new)
    return save_holdings(items)


def remove_holding(stock_id: str) -> bool:
    sid = str(stock_id).strip().upper()
    items = load_holdings()
    items = [x for x in items if x.get("stock_id") != sid]
    return save_holdings(items)
