"""push_seen.py — 推播「內容」去重 (2026-12-30)。

push_dedup 擋的是「同一封推兩次」; 這裡處理「不同封講同一件事」: 晨報 / 盤前 / 開盤都印美股隔夜、
中盤把開盤的名單整份再列一次、同一則 Trump 言論一天出現四次。

原則:
  - 送出成功後才記 (mark), 沒送到就不算看過 → 下一封會印完整內容, 不會漏資訊。
  - 讀寫失敗一律當作「沒看過」照印: 寧可重複也不漏。
狀態: monitor_state["push_seen"] = {kind: {key: [epoch 分鐘, 值]}}
"""
from __future__ import annotations

import hashlib
import re
import time
from typing import Dict, Iterable, List, Union

_STATE_KEY = "push_seen"
_KEEP_HOURS = 80          # 週五 15:00 → 週一 08:00 = 65 小時
_MAX_PER_KIND = 60        # monitor_state 只有一個儲存格 (5 萬字), 不能無限長


def text_key(text) -> str:
    """文字 → 短 key (忽略空白 / 標點 / 大小寫)。"""
    s = re.sub(r"[\W_]+", "", str(text or "").lower())
    return hashlib.md5(s.encode("utf-8")).hexdigest()[:10] if s else ""


def warn_key(text) -> str:
    """警語 key: 忽略數字 (「半導體 62%」→「63%」算同一件事)。"""
    return text_key(re.sub(r"\d+(\.\d+)?", "", str(text or "")))


def _now_min() -> int:
    return int(time.time() // 60)


def seen(kind: str, hours: float) -> Dict[str, object]:
    """hours 內送過的 {key: 值}; 讀不到回 {}。"""
    try:
        from radar.core import watchlist_store
        table = ((watchlist_store.load_monitor_state() or {}).get(_STATE_KEY) or {}).get(kind) or {}
        limit = _now_min() - hours * 60
        return {k: v[1] for k, v in table.items() if v[0] >= limit}
    except Exception as e:
        print(f"[push_seen] 讀取 {kind} 失敗, 當作沒送過: {e}", flush=True)
        return {}


def mark(kind: str, keys: Union[Dict[str, object], Iterable[str]], replace: bool = False) -> None:
    """記下「已經送出」的內容。replace=True: 換成這一批 (每天第一封用)。"""
    items = dict(keys) if isinstance(keys, dict) else {k: 1 for k in keys}
    items = {str(k): v for k, v in items.items() if k}
    if not items and not replace:
        return
    try:
        from radar.core import watchlist_store
        state = watchlist_store.load_monitor_state()
        now = _now_min()
        root = {}
        for kd, tb in (state.get(_STATE_KEY) or {}).items():
            kept = {k: v for k, v in tb.items() if v[0] >= now - _KEEP_HOURS * 60}
            if kept:
                root[kd] = kept
        table = {} if replace else dict(root.get(kind) or {})
        for k, v in items.items():
            table.pop(k, None)
            table[k] = [now, v]
        root[kind] = dict(list(table.items())[-_MAX_PER_KIND:])
        state[_STATE_KEY] = root
        watchlist_store.save_monitor_state(state)
    except Exception as e:
        print(f"[push_seen] 記錄 {kind} 失敗 (non-fatal): {e}", flush=True)


def slot_sent(slot: str, hours: float) -> bool:
    """某一封固定推播在 hours 內是否已成功送達。"""
    from radar.core import push_dedup
    return push_dedup.was_claimed_recently(slot, window_min=int(hours * 60))


# ---------------------------------------------------------------------------
# 盤中強勢 / 弱勢股: 同一檔一天只推一次, 除非漲跌幅再擴大 3 個百分點
# ---------------------------------------------------------------------------
def drop_repeated_movers(kind: str, picks: List[Dict], step: float = 3.0) -> List[Dict]:
    prev = seen(kind, hours=7)
    out = []
    for p in picks:
        old = prev.get(str(p.get("stock_id", "")))
        if old is None or abs(float(p.get("today_pct") or 0)) >= abs(float(old)) + step:
            out.append(p)
    return out


def remember_movers(kind: str, picks: List[Dict]) -> None:
    mark(kind, {str(p.get("stock_id", "")): round(float(p.get("today_pct") or 0), 2) for p in picks})


# ---------------------------------------------------------------------------
# 開盤 → 中盤 → 收盤: 後面的只印新的
# ---------------------------------------------------------------------------
_MID_HOURS = 10


def _sid(row) -> str:
    return str(row.get("stock_id") or row.get("symbol") or "")


def _split_df(df, known, carry: List[str]):
    """df 去掉 known 裡的股票, 去掉的寫成一句「代號 名稱 今日%」放進 carry。"""
    if df is None or getattr(df, "empty", True):
        return df
    old = [_sid(r) in known for _, r in df.iterrows()]
    for (_, r), dup in zip(df.iterrows(), old):
        if dup:
            pct = r.get("今日%")
            try:
                tail = f" {float(pct):+.2f}%" if float(pct) == float(pct) else ""
            except (TypeError, ValueError):
                tail = ""
            text = f"{_sid(r)} {r.get('stock_name') or ''}".strip() + tail
            if text not in carry:
                carry.append(text)
    return df[[not d for d in old]]


def trim_session(data: Dict, slot: str) -> Dict:
    """回傳「拿掉前面幾封已送過的內容」的新 data (不改原本的)。slot: tw_open/tw_mid/us_open/us_mid/us_close。"""
    d = dict(data or {})
    try:
        ext = d.get("external_signals")
        if ext and ext.get("trump") and text_key(ext["trump"][0].get("text")) in seen("trump", 48):
            d["external_signals"] = ext = dict(ext, trump=[])
        if slot in ("tw_open", "tw_mid") and any(
                slot_sent(s, 6) for s in ("morning_brief", "pre_market_815", "pre_market_830")):
            d["us_overnight"] = {}
        if slot in ("us_mid", "us_close"):
            known = seen("potential", _MID_HOURS)
            picks = d.get("potential_picks") or []
            d["potential_repeat"] = [f"{_sid(p)} {p.get('name') or ''}".strip() for p in picks if _sid(p) in known]
            d["potential_picks"] = [p for p in picks if _sid(p) not in known]
        if slot in ("tw_mid", "us_mid"):
            mk = slot[:2]
            if slot_sent(f"{mk}_open", _MID_HOURS):
                carry: List[str] = []
                known = seen(f"{mk}_picks", _MID_HOURS)
                for key in ("picks", "sector_picks"):
                    if d.get(key):
                        groups = [dict(g, stocks=_split_df(g.get("stocks"), known, carry)) for g in d[key]]
                        d[key] = [g for g in groups if g["stocks"] is not None and not g["stocks"].empty]
                if d.get("growth") is not None:
                    d["growth"] = _split_df(d["growth"], known, carry)
                lag_known = seen(f"{mk}_laggards", _MID_HOURS)
                lag = {t: dict(i, laggards=_split_df(i.get("laggards"), lag_known, carry))
                       for t, i in (d.get("laggards") or {}).items()}
                d["laggards"] = {t: i for t, i in lag.items()
                                 if i["laggards"] is not None and not i["laggards"].empty}
                d["carry_over"] = carry
                themes = seen(f"{mk}_emerging", _MID_HOURS)
                d["emerging"] = [dict(e, reasons=[], leading_stocks=[]) if str(e.get("theme")) in themes else e
                                 for e in (d.get("emerging") or [])]
                if (d.get("regime") or {}).get("regime") in seen(f"{mk}_regime", _MID_HOURS):
                    d["regime"] = {}
                # 油價 / 美元 / 殖利率是 5 日變化, 兩小時內不會有新意義
                d["external_signals"] = {"trump": (ext or {}).get("trump") or []}
        return d
    except Exception as e:
        print(f"[push_seen] {slot} 內容去重失敗, 送完整版: {type(e).__name__}: {e}", flush=True)
        return data


def remember_session(data: Dict, slot: str, msg: str) -> None:
    """slot 送達後呼叫 (傳 trim 過的 data 與實際送出的文字): 記下這封印了什麼。
    只記真的出現在 msg 裡的 —— 訊息太長被截掉的部分, 下一封要照印。"""
    try:
        mk, first = slot[:2], slot.endswith("_open")
        ext = data.get("external_signals") or {}
        if ext.get("trump"):
            mark("trump", [text_key(ext["trump"][0].get("text"))])

        def shown(keys):
            return [k for k in keys if k and k in msg]
        if slot in ("tw_open", "tw_mid", "us_open", "us_mid"):
            frames = [g.get("stocks") for k in ("picks", "sector_picks") for g in (data.get(k) or [])]
            growth = data.get("growth")
            frames.append(growth.head(5) if growth is not None else None)
            mark(f"{mk}_picks", shown(_sid(r) for df in frames if df is not None for _, r in df.iterrows()), first)
            from radar.notify import notifier
            mark(f"{mk}_laggards", shown(
                r["sid"] for i in (data.get("laggards") or {}).values()
                for r in notifier.laggard_rows(i, data.get("laggards_ai") or {})), first)
            mark(f"{mk}_emerging", [str(e.get("theme")) for e in (data.get("emerging") or [])], first)
            if (data.get("regime") or {}).get("regime"):
                mark(f"{mk}_regime", [data["regime"]["regime"]], first)
        if slot in ("us_open", "us_mid"):
            from radar.notify import notifier
            mark("potential", shown(
                _sid(p) for p, _ in notifier.visible_potential_picks(data.get("potential_picks") or [])), first)
    except Exception as e:
        print(f"[push_seen] {slot} 記錄失敗 (non-fatal): {type(e).__name__}: {e}", flush=True)
