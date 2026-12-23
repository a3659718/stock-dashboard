"""
holdings_tracker.py
持倉相關的追蹤功能:

1) save_predictions(holdings_results)
   每次 Gemini 跑完, 紀錄每檔的 action / next_day_up_prob / stop_loss / 當時價
   用於隔日驗證 + 停損監控

2) evaluate_pending_predictions()
   檢查昨天 (或更早) 的預測, 對照今天收盤, 算準確率

3) accuracy_summary()
   過去 30 天的準確率 (整體 + 分 action / 分機率區間)

4) update_stop_loss_state(holdings_results)
   每次 Gemini 跑完同步更新停損價到 state, 給 check_stop_loss_breaches 用

5) check_stop_loss_breaches()
   當前價跟停損價比對, 跌破就回傳 alert list (給 tw_open / tw_mid / monitor 用)

State key: monitor_state["holdings_tracker"]
"""

from __future__ import annotations

from radar.core import market_code as _mcode  # 代號 → TW / US (6 碼 / 帶字母的 ETF)
import datetime as dt
from typing import Dict, List, Optional

from radar.core import clock
from radar.data import data_sources as ds
from radar.core import watchlist_store


# ---------------------------------------------------------------------------
# 1) 紀錄預測
# ---------------------------------------------------------------------------
def save_predictions(holdings_results: List[Dict]) -> int:
    """把 Gemini 預測存進 state, 給隔日驗證用. 回傳存了幾筆."""
    if not holdings_results:
        return 0
    state = watchlist_store.load_monitor_state()
    tracker = state.setdefault("holdings_tracker", {})
    preds = tracker.setdefault("predictions", {})

    today_str = clock.tpe_today_str()
    today_preds = preds.setdefault(today_str, {})

    saved = 0
    for h in holdings_results:
        sid = str(h.get("stock_id", ""))
        if not sid:
            continue
        tech = h.get("tech", {}) or {}
        adv = h.get("advice", {}) or {}
        today_preds[sid] = {
            "action": adv.get("action"),
            "next_day_up_prob": adv.get("next_day_up_prob", 50),
            "target_short": adv.get("target_short"),
            "target_mid": adv.get("target_mid"),
            "stop_loss": adv.get("stop_loss"),
            "confidence": adv.get("confidence"),
            # 2026-12-12: AI 或規則式備案 (備案的機率是 50±分數×5 湊出來的, 不能算進 AI 準確率)
            "source": adv.get("source", "unknown"),
            "current_when_predicted": tech.get("current"),
            "predicted_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "validated": False,
        }
        saved += 1

    # 只保留最近 60 天 (避免無限長)
    cutoff = (clock.tpe_today() - dt.timedelta(days=60)).strftime("%Y-%m-%d")
    for d in list(preds.keys()):
        if d < cutoff:
            del preds[d]

    tracker["predictions"] = preds
    state["holdings_tracker"] = tracker
    watchlist_store.save_monitor_state(state)
    return saved


# ---------------------------------------------------------------------------
# 2) 驗證預測 (隔日)
# ---------------------------------------------------------------------------
def _daily_closes(stock_id: str, market: str) -> Dict[str, float]:
    """最近一個月日線收盤 {YYYY-MM-DD (交易所當地日期): close}."""
    suffixes = [".TW", ".TWO"] if market == "TW" else [""]
    for suffix in suffixes:
        df = ds.fetch_yf_history(f"{stock_id}{suffix}", period="1mo", interval="1d")
        if df is None or df.empty:
            continue
        try:
            import pandas as pd
            if "Date" in df.columns:
                dates = pd.to_datetime(df["Date"])
            elif "Datetime" in df.columns:
                dates = pd.to_datetime(df["Datetime"])
            else:
                dates = pd.to_datetime(df.index)
            out: Dict[str, float] = {}
            for d, c in zip(list(dates), df["Close"].astype(float).tolist()):
                if c == c and c > 0:  # 排除 NaN
                    out[d.date().isoformat()] = float(c)
            if out:
                return out
        except Exception as e:
            print(f"[holdings_tracker] {stock_id}{suffix} 日線解析失敗: {e}", flush=True)
            continue
    return {}


def _market_closed_for(market: str, date_str: str) -> bool:
    """date_str 那天的收盤是不是已經定案 (不是盤中還在跳的 K 棒)."""
    today = clock.market_today(market)
    if date_str < today.isoformat():
        return True
    if date_str > today.isoformat():
        return False
    now = clock.et_now() if market == "US" else clock.tpe_now()
    mins = now.hour * 60 + now.minute
    return mins >= (16 * 60 + 15 if market == "US" else 13 * 60 + 45)


def _next_session_close(closes: Dict[str, float], pred_date: str, market: str):
    """預測日之後第一個「有 K 棒」的交易日收盤 → (date_str, close) 或 None.

    Bug fix (2026-12-21): 原本 _fetch_close 找不到該日就退回「該日以前最後一根」→
    隔天剛好假日、或收盤時今天的 K 棒還沒出來, 會拿預測當天的收盤驗收 (漲跌 ≈ 0%);
    而且只試 .TW / .TWO, 美股持倉永遠驗收不到。
    台股: 預測在台股收盤後做, current_when_predicted 是預測日收盤 → 要找 > 預測日。
    美股: 預測在台北下午 (美東凌晨) 做, 當時最新是美東「前一天」收盤 → 找 ≥ 預測日。
    """
    for d in sorted(closes):
        if (d > pred_date) if market == "TW" else (d >= pred_date):
            if not _market_closed_for(market, d):
                return None
            return d, closes[d]
    return None


def evaluate_pending_predictions() -> int:
    """檢查歷史預測, 對照實際走勢算對錯. 回傳新驗證的筆數."""
    state = watchlist_store.load_monitor_state()
    tracker = state.setdefault("holdings_tracker", {})
    preds = tracker.setdefault("predictions", {})

    today = clock.tpe_today()  # 台北日期 (#16); 呼叫端都在台股盤中/盤後
    validated = 0
    cache: Dict[str, Dict[str, float]] = {}

    for date_str, day_preds in list(preds.items()):
        try:
            pred_date = dt.datetime.strptime(date_str, "%Y-%m-%d").date()
        except Exception:
            continue
        # 預測日 + 1 天才能驗證 (要等隔日收盤)
        if (today - pred_date).days < 1:
            continue
        for sid, p in day_preds.items():
            if p.get("validated") or (today - pred_date).days > 25:
                continue  # 太舊: 1 個月的日線已經涵蓋不到隔天, 會拿到好幾週後的收盤
            cur_when_pred = p.get("current_when_predicted")
            if not cur_when_pred:
                continue
            market = _mcode.detect_market(sid)
            if market not in ("TW", "US"):
                continue
            key = f"{market}:{sid}"
            if key not in cache:
                cache[key] = _daily_closes(sid, market)
            hit = _next_session_close(cache[key], date_str, market)
            if hit is None:
                continue
            next_date_str, next_close = hit
            actual_pct = (next_close / cur_when_pred - 1) * 100 if cur_when_pred > 0 else 0
            actual_up = actual_pct > 0
            predicted_up = (p.get("next_day_up_prob", 50) > 50)
            p["actual_close"] = round(next_close, 2)
            p["actual_pct"] = round(actual_pct, 2)
            p["actual_up"] = actual_up
            p["correct_direction"] = (actual_up == predicted_up)
            p["validated"] = True
            p["validated_date"] = next_date_str
            validated += 1

    tracker["predictions"] = preds
    state["holdings_tracker"] = tracker
    watchlist_store.save_monitor_state(state)
    return validated


# ---------------------------------------------------------------------------
# 3) 準確率摘要
# ---------------------------------------------------------------------------
def accuracy_summary(lookback_days: int = 30) -> Dict:
    """過去 N 天的方向預測準確率."""
    state = watchlist_store.load_monitor_state()
    tracker = state.setdefault("holdings_tracker", {})
    preds = tracker.get("predictions", {})

    today = clock.tpe_today()  # 台北日期 (#16); 呼叫端都在台股盤中/盤後
    cutoff = (today - dt.timedelta(days=lookback_days)).strftime("%Y-%m-%d")

    total = 0
    correct = 0
    by_action: Dict[str, Dict[str, int]] = {}
    by_prob: Dict[str, Dict[str, int]] = {
        ">=70%": {"total": 0, "correct": 0},
        "50-70%": {"total": 0, "correct": 0},
        "<50%": {"total": 0, "correct": 0},
    }

    for date_str, day_preds in preds.items():
        if date_str < cutoff:
            continue
        for sid, p in day_preds.items():
            if not p.get("validated"):
                continue
            if p.get("source") == "rule":
                continue  # 規則式備案的「機率」不是 AI 給的, 不算進 AI 準確率
            total += 1
            ok = bool(p.get("correct_direction"))
            if ok:
                correct += 1
            act = p.get("action", "—")
            by_action.setdefault(act, {"total": 0, "correct": 0})
            by_action[act]["total"] += 1
            if ok:
                by_action[act]["correct"] += 1
            prob = p.get("next_day_up_prob", 50)
            if prob >= 70:
                bucket = ">=70%"
            elif prob >= 50:
                bucket = "50-70%"
            else:
                bucket = "<50%"
            by_prob[bucket]["total"] += 1
            if ok:
                by_prob[bucket]["correct"] += 1

    return {
        "total": total,
        "correct": correct,
        "accuracy_pct": round(correct / total * 100, 1) if total else 0,
        "by_action": by_action,
        "by_prob_range": by_prob,
        "lookback_days": lookback_days,
    }


# ---------------------------------------------------------------------------
# 4) 同步停損價
# ---------------------------------------------------------------------------
def _f(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _ratchet_stop(existing: Dict, suggested: float) -> Optional[float]:
    """決定新的停損價. None = 保留現有 (不更新).

    Bug fix (2026-12-21): 原本每天收盤直接用當日建議覆蓋 → 規則式備案是「現價 × 0.93」,
    股價每天小跌, 停損就跟著往下移, 永遠不會被「跌破」; TG「🛡️ 設停損」也隔天就被蓋掉。
    規則:
      - 用戶手動設的 (source == "tg_button") → 不覆蓋
      - 其餘只能上調不能下調 (trailing stop)
      - 例外: 「現在這個停損價」已經被跌破且推過警報 (fired_stop == 停損價) → 用戶已知情,
        允許重設一次, 否則之後每天都會重推同一個跌破警報。
        2026-12-23: 原本比 fired_date ≥ set_date, 重設當天兩者相等 → 隔天又能再下移一次。
    """
    if not isinstance(existing, dict) or not existing:
        return suggested
    if existing.get("source") == "tg_button":
        return None
    old = _f(existing.get("stop_loss"))
    if old <= 0:
        return suggested
    if _current_stop_fired(existing):
        return suggested
    return max(old, suggested)


def _current_stop_fired(info: Dict) -> bool:
    """目前這個停損價是不是已經推過跌破警報。"""
    if not info.get("fired_date"):
        return False
    if "fired_stop" in info:
        return abs(_f(info.get("fired_stop")) - _f(info.get("stop_loss"))) < 1e-6
    # 2026-12-23 以前的紀錄沒有 fired_stop
    return str(info["fired_date"]) >= str(info.get("set_date") or "")


def update_stop_loss_state(holdings_results: List[Dict]) -> int:
    """從 Gemini 結果同步每檔的停損價到 state, 給 check_stop_loss_breaches 用."""
    if not holdings_results:
        return 0
    state = watchlist_store.load_monitor_state()
    tracker = state.setdefault("holdings_tracker", {})
    sl_state = tracker.setdefault("stop_loss", {})
    today_str = clock.tpe_today_str()
    n = 0
    for h in holdings_results:
        sid = str(h.get("stock_id", ""))
        if not sid:
            continue
        adv = h.get("advice", {}) or {}
        sl = adv.get("stop_loss")
        try:
            sl = float(sl) if sl else 0.0
        except (TypeError, ValueError):
            sl = 0.0
        if sl > 0:
            existing = sl_state.get(sid) or {}
            new_sl = _ratchet_stop(existing, sl)
            if new_sl is None:
                continue  # 用戶在 TG 手動設的停損, 不讓每日建議覆蓋
            sl_state[sid] = {
                "stop_loss": new_sl,
                "name": h.get("name", "") or existing.get("name", ""),
                # 停損沒變就保留原設定日 (警報裡顯示「X 日設定」才對)
                "set_date": (existing.get("set_date") or today_str)
                            if new_sl == _f(existing.get("stop_loss")) else today_str,
                # 保留 fired 紀錄, 避免 Gemini 重設停損後同日再推一次
                "fired_date": existing.get("fired_date", ""),
                "fired_stop": _f(existing.get("fired_stop")) or
                              (_f(existing.get("stop_loss")) if _current_stop_fired(existing) else 0.0),
                "near_stop_fired_date": existing.get("near_stop_fired_date", ""),
                "suggested": sl,  # 當天建議值 (診斷用)
            }
            n += 1
    tracker["stop_loss"] = sl_state
    state["holdings_tracker"] = tracker
    watchlist_store.save_monitor_state(state)
    return n


# ---------------------------------------------------------------------------
# 5) 檢查停損是否跌破
# ---------------------------------------------------------------------------
def _last_price_today(sid: str, market: str) -> Optional[float]:
    """該市場「今天」的最新價; 今天沒有 K 棒 (休市 / 還沒開盤 / 資料過期) 回 None."""
    import pandas as pd
    for interval in ("5m", "1d"):
        for suffix in ([".TW", ".TWO"] if market == "TW" else [""]):
            df = ds.fetch_yf_history(f"{sid}{suffix}", period="2d", interval=interval)
            if df is None or df.empty:
                continue
            try:
                col = next((c for c in ("Datetime", "Date") if c in df.columns), None)
                if col:
                    df = df.set_index(pd.DatetimeIndex(pd.to_datetime(df[col])))
                if not clock.last_bar_is_today(df, market):
                    continue
                cur = float(df["Close"].astype(float).iloc[-1])
                if cur == cur and cur > 0:
                    return cur
            except Exception as e:
                print(f"[holdings_tracker] {sid}{suffix} {interval} 現價解析失敗: {e}", flush=True)
    return None


def check_stop_loss_breaches() -> List[Dict]:
    """掃所有持倉, 抓即時價, 跌破停損就回傳 alert.
    一天最多 1 次 per 股票 (用 fired_date 去重, 日期 = 該市場的當地日期).

    2026-12-23: 台股開盤 / 中盤 / 收盤、美股收盤、以及盤中每 30 分的 monitor 都會呼叫 (原本只有
    09:32 / 11:02 兩次 → 11 點後跌破、美股晚上跌破都不會當天提醒)。所有停損 (網頁 stop_price /
    TG 設停損 / 每日建議) 都只由這裡推, holdings_intraday_alert 不再判停損, 避免同一次跌破推兩封。

    回傳 alert dict 多帶 "alert_type":
      - "breach" — 已跌破停損
      - "near_stop" — 距停損 ≤ 2% (預警, 還沒破)
    """
    try:
        from radar.core import holdings_store
    except ImportError:
        return []
    holdings = holdings_store.load_holdings()
    if not holdings:
        return []

    state = watchlist_store.load_monitor_state()
    tracker = state.setdefault("holdings_tracker", {})
    sl_state = tracker.setdefault("stop_loss", {})

    alerts: List[Dict] = []
    for h in holdings:
        sid = str(h.get("stock_id", ""))
        if not sid:
            continue
        _mk = str(h.get("market") or _mcode.detect_market(sid)).upper()
        # 美股盤中會跨過台北午夜, 用台北日期去重會同一場推兩次 → 用該市場當地日期
        today_str = clock.market_today(_mk).isoformat()
        sl_info = sl_state.get(sid) or sl_state.get(sid.upper())
        # 賣掉再買回: 每日建議的停損比這次買進還早 → 是上一次持有留下的, 丟掉
        if (isinstance(sl_info, dict) and sl_info.get("source") != "tg_button"
                and sl_info.get("set_date") and h.get("added_date")
                and str(sl_info["set_date"]) < str(h["added_date"])[:10]):
            sl_state.pop(sid, None)
            sl_state.pop(sid.upper(), None)
            sl_info = None
        # Bug fix (2026-12-21): 原本只看 Gemini / TG 寫進 state 的停損, 完全不讀持倉自己的
        # stop_price (網頁「持倉」設定的停損) → 用戶設了停損卻只有 intraday 模組偶爾會提。
        # 優先序: 持倉 stop_price > state 裡的停損; TG「設停損」也是用戶設的 → 兩者取較高 (先觸發) 的。
        user_stop = _f(h.get("stop_price"))
        if user_stop > 0:
            if not isinstance(sl_info, dict):
                sl_info = {"name": h.get("name", ""), "set_date": ""}
                sl_state[sid] = sl_info
            stop_loss = user_stop
            if sl_info.get("source") == "tg_button":
                stop_loss = max(user_stop, _f(sl_info.get("stop_loss")))
        elif not sl_info or not _f(sl_info.get("stop_loss")):
            continue  # 還沒設過停損 (Gemini 沒跑過)
        else:
            stop_loss = _f(sl_info["stop_loss"])
        # fired_date 對 breach 是「真的破」, near_stop_fired_date 是「預警」
        fired_breach = sl_info.get("fired_date") == today_str
        fired_near = sl_info.get("near_stop_fired_date") == today_str

        # 即時價 (5m 線最後一根, fallback daily), 只認該市場今天的 K 棒
        cur = _last_price_today(sid, _mk)
        if cur is None:
            continue

        if cur <= stop_loss:
            if fired_breach:
                continue
            breach_pct = (cur / stop_loss - 1) * 100 if stop_loss > 0 else 0
            alerts.append({
                "stock_id": sid,
                "name": h.get("name", "") or sl_info.get("name", ""),
                "current": round(cur, 2),
                "stop_loss": round(stop_loss, 2),
                "breach_pct": round(breach_pct, 2),
                "set_date": sl_info.get("set_date", ""),
                "alert_type": "breach",
            })
            sl_info["fired_date"] = today_str
            sl_info["fired_stop"] = stop_loss
        else:
            # 預警: 距停損 ≤ 2% (還沒破, 但很接近)
            distance_pct = (cur / stop_loss - 1) * 100 if stop_loss > 0 else 999
            if 0 < distance_pct <= 2 and not fired_near and not fired_breach:
                alerts.append({
                    "stock_id": sid,
                    "name": h.get("name", "") or sl_info.get("name", ""),
                    "current": round(cur, 2),
                    "stop_loss": round(stop_loss, 2),
                    "distance_pct": round(distance_pct, 2),
                    "breach_pct": 0,  # 還沒破
                    "set_date": sl_info.get("set_date", ""),
                    "alert_type": "near_stop",
                })
                sl_info["near_stop_fired_date"] = today_str

    tracker["stop_loss"] = sl_state
    state["holdings_tracker"] = tracker
    # 有警報 → claim 立刻寫出去 (monitor 是批次存檔, 否則並行的 run 會再推一次)
    watchlist_store.save_monitor_state(state, immediate=bool(alerts))
    return alerts


def unmark_stop_loss_fired(alerts: List[Dict]) -> None:
    """回滾 check_stop_loss_breaches() 已蓋的 fired 章 — 推播送出失敗時呼叫。

    Bug fix: check_stop_loss_breaches() 在「回傳之前」就寫了 fired_date /
    near_stop_fired_date (那是每檔每天只推 1 次的去重欄位) 並 save_monitor_state。
    呼叫端若 send_message 三次 retry 全失敗 (TG 503 / HTML parse 失敗), 當天 tw_open 與
    tw_mid 都不會再推這檔的停損警報, 而 log 只印「持倉停損警報: N 檔跌破」看起來像推成功。
    這是風控最高優先的推播, 必須可回滾 (同 chip_anomaly / volume_breakout 的 unmark 模式)。
    """
    if not alerts:
        return
    try:
        state = watchlist_store.load_monitor_state()
        tracker = state.setdefault("holdings_tracker", {})
        sl_state = tracker.setdefault("stop_loss", {})
        for a in alerts:
            sid = str(a.get("stock_id", ""))
            info = sl_state.get(sid)
            if not isinstance(info, dict):
                continue
            if a.get("alert_type") == "breach":
                info["fired_date"] = ""
                info["fired_stop"] = 0.0
            else:
                info["near_stop_fired_date"] = ""
            sl_state[sid] = info
        tracker["stop_loss"] = sl_state
        state["holdings_tracker"] = tracker
        watchlist_store.save_monitor_state(state)
    except Exception as e:
        print(f"[holdings_tracker] unmark_stop_loss_fired failed: {e}", flush=True)
