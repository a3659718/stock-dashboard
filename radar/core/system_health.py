"""
system_health.py
系統健康度 / Admin Dashboard.

收集:
  - monitor_state 各 alert module 的 last_fired_at / cooldown / today count
  - FinMind API 額度 (api/v4/user_info)
  - Gemini API 可用性 (是否設 key)
  - 最近 24h 推播紀錄 (從 monitor_state["push_history"], notifier 寫入)
  - GH Actions cron 上次成功時間 (從 monitor_state[*]["last_run_at"] 推斷)

API:
  collect_health() -> Dict
  record_push(push_type, ok, error_msg=None) -> None  # notifier 呼叫
"""
from __future__ import annotations

import datetime as dt
from typing import Dict, List, Optional

from radar.core import clock
from radar.data import data_sources as ds
from radar.core import watchlist_store


# 推播紀錄上限 (避免 monitor_state 變超大)
# 500 筆夠涵蓋 7 天統計 (高頻日可能 50+/day)
PUSH_HISTORY_MAX = 500


def _now_utc() -> dt.datetime:
    """tz-naive UTC now (Py 3.12 安全)."""
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def _parse_iso(s: Optional[str]) -> Optional[dt.datetime]:
    if not s:
        return None
    try:
        d = dt.datetime.fromisoformat(s)
        if d.tzinfo:
            d = d.astimezone(dt.timezone.utc).replace(tzinfo=None)
        return d
    except Exception:
        return None


def _ago(d: Optional[dt.datetime]) -> str:
    if d is None:
        return "—"
    now = _now_utc()
    delta = (now - d).total_seconds()
    if delta < 0:
        return "未來"
    if delta < 60:
        return f"{int(delta)}s 前"
    if delta < 3600:
        return f"{int(delta/60)}m 前"
    if delta < 86400:
        return f"{delta/3600:.1f}h 前"
    return f"{delta/86400:.1f}d 前"


# === 1. 各 alert module 狀態 ===
def _extract_module_status(monitor_state: Dict) -> List[Dict]:
    """逐個 alert module 抽 state 摘要."""
    results = []

    # Bug fix (2026-09): 這張表原本 8 個模組有 6 個永遠顯示「🔵 未啟動」——
    #   1. strong_sector_alert / morning_brief / market_close_brief / tw_mid 根本不是
    #      monitor_state 的頂層 key, 它們是 push_dedup 的 slot 名稱 (存在 slot_dedup 裡)。
    #   2. intraday_reversal / weak_open 雖然有 state, 但 per-symbol 的時間欄位叫
    #      last_drawdown_at / last_rebound_at, 不在下面查表的候選清單裡。
    #   3. holdings_intraday_alert 的 count 欄位是 stocks_alerted, 不是 alerted。
    # 修法: 多一欄 slot (從 slot_dedup 取最後 claim 時間), 並補上缺的欄位名。
    slot_dedup = monitor_state.get("slot_dedup") or {}

    modules = [
        # (key, label, 內部時間鍵, 內部 count 鍵, push_dedup slot 名)
        ("intraday_reversal", "🔁 盤中反轉", "last_drawdown_at", None, None),
        ("weak_open", "📉 開盤即弱", "last_alert_at", None, None),
        ("strong_sector_alert", "🚀 強勢族群", "last_batch_at", "sectors_alerted", None),
        ("holdings_intraday_alert", "⚠️ 持倉風險", "last_alert_at", "stocks_alerted", None),
        ("news_event_alert", "📰 事件新聞", "last_batch_at", "alerted", None),
        ("morning_brief", "🌅 晨報", "last_sent_at", None, "morning_brief"),
        ("market_close_brief", "🌆 收盤摘要", "last_sent_at", None, "tw_close"),
        ("tw_mid", "🇹🇼 TW 中盤", "last_sent_at", None, "tw_mid"),
    ]

    for key, label, time_key, count_key, slot in modules:
        sub = monitor_state.get(key, {}) or {}
        if not sub and slot:
            # 這個模組沒有自己的 state, 但有 push_dedup slot → 用最後一次 claim 當「最後執行」
            _claim = slot_dedup.get(slot)
            _at = _parse_iso(_claim) if isinstance(_claim, str) else None
            results.append({
                "module": label, "key": key,
                "last_fired": _at.isoformat() if _at else None,
                "last_fired_ago": _ago(_at),
                "today_count": 1 if _at and (_now_utc() - _at).total_seconds() < 86400 else 0,
                "status": ("🟢 活躍" if _at and (_now_utc() - _at).total_seconds() < 1800
                            else "🟡 今日有跑" if _at and (_now_utc() - _at).total_seconds() < 86400
                            else "⚪ 閒置" if _at else "🔵 未啟動"),
            })
            continue
        if not sub:
            results.append({
                "module": label, "key": key,
                "last_fired": None, "last_fired_ago": "—",
                "today_count": 0, "status": "🔵 未啟動"
            })
            continue

        # 嘗試找 last fired (可能是 isoformat 或 nested)
        last_at = None
        # 補上 index_alerts 實際會寫的兩個時間欄位 (原本查不到 → 恆為「未啟動」)
        _TIME_KEYS = [time_key, "last_alert_at", "last_batch_at", "last_sent_at",
                      "last_fired_at", "last_drawdown_at", "last_rebound_at"]
        for tk in _TIME_KEYS:
            v = sub.get(tk) if isinstance(sub, dict) else None
            if isinstance(v, str):
                last_at = _parse_iso(v)
                break
        # Bug fix (2026-09-07): 真實 state 的形狀是 sub[symbol][last_drawdown_at],
        # 也就是「外層 symbol、內層時間欄位」。原本先做 sub.get(tk) 再往下鑽, 而 sub 的
        # key 是 "^TWII" 不是欄位名 -> v 恆為 None, 巢狀分支永遠進不去, intraday_reversal
        # 修完仍然顯示「🔵 未啟動」。改成直接走 sub 自己的 values()。
        if last_at is None and isinstance(sub, dict):
            for s_sub in sub.values():
                if not isinstance(s_sub, dict):
                    continue
                for tk in _TIME_KEYS:
                    sv = s_sub.get(tk)
                    if not isinstance(sv, str):
                        continue
                    d = _parse_iso(sv)
                    if d and (last_at is None or d > last_at):
                        last_at = d

        # today count
        today_count = 0
        if count_key:
            cv = sub.get(count_key)
            if isinstance(cv, list):
                today_count = len(cv)
            elif isinstance(cv, dict):
                today_count = len(cv)
        # 對 nested per-symbol state 估今日 count
        elif isinstance(sub, dict):
            today_str = clock.tpe_today_str()  # 診斷用 (#16); 美股/UTC 換日的 state 在台北早上可能少算
            cnt = 0
            for v in sub.values():
                if isinstance(v, dict) and v.get("date") == today_str:
                    cnt += 1
            today_count = cnt

        # status 判斷
        if last_at:
            ago_sec = (_now_utc() - last_at).total_seconds()
            if ago_sec < 1800:
                status = "🟢 活躍"
            elif ago_sec < 86400:
                status = "🟡 今日有跑"
            else:
                status = "⚪ 閒置"
        else:
            status = "🔵 未啟動"

        results.append({
            "module": label,
            "key": key,
            "last_fired": last_at.isoformat() if last_at else None,
            "last_fired_ago": _ago(last_at),
            "today_count": today_count,
            "status": status,
        })

    return results


# === 2. FinMind 額度 ===
def _check_finmind_quota() -> Dict:
    """call /api/v4/user_info 拿 user_count 與 api_request_limit."""
    out = {"available": False, "user_count": None, "limit": None, "pct_used": None, "err": None}
    token = ds.get_finmind_token()
    if not token:
        out["err"] = "未設 FINMIND_TOKEN"
        return out
    try:
        import requests
        r = requests.get("https://api.finmindtrade.com/api/v4/user_info",
                         params={"token": token}, timeout=10)
        r.raise_for_status()
        j = r.json() or {}
        # 不同版本 schema, 試常見鍵
        data = j.get("data") if isinstance(j.get("data"), dict) else j
        out["available"] = True
        out["user_count"] = data.get("user_count") or data.get("api_request_count")
        out["limit"] = data.get("api_request_limit") or data.get("user_count_limit") or 600
        if out["user_count"] is not None and out["limit"]:
            try:
                out["pct_used"] = round(float(out["user_count"]) / float(out["limit"]) * 100, 1)
            except Exception:
                pass
    except Exception as e:
        out["err"] = f"{type(e).__name__}: {str(e)[:100]}"
    return out


# === 3. Gemini 可用性 ===
def _check_gemini() -> Dict:
    out = {"available": False, "key_set": False, "err": None}
    try:
        from radar.analysis import ai_analyzer
        out["available"] = ai_analyzer.gemini_available()
        out["key_set"] = out["available"]
    except Exception as e:
        out["err"] = f"{type(e).__name__}: {str(e)[:80]}"
    return out


# === 4. Telegram 可用性 ===
def _check_telegram() -> Dict:
    out = {"available": False, "err": None}
    try:
        from radar.notify import notifier
        out["available"] = notifier.is_configured()
    except Exception as e:
        out["err"] = f"{type(e).__name__}: {str(e)[:80]}"
    return out


# === 5. GH Actions 上次跑時間 (從各 module last_fired 取最近) ===
def _guess_gh_actions_health(module_status: List[Dict]) -> Dict:
    """從各 alert module 的最後執行時間, 推斷 GH Actions monitor cron 是否還在跑."""
    fired_times = []
    for m in module_status:
        if m.get("last_fired"):
            d = _parse_iso(m["last_fired"])
            if d:
                fired_times.append(d)
    if not fired_times:
        return {"latest": None, "latest_ago": "—", "status": "🔴 從未執行"}
    latest = max(fired_times)
    ago_sec = (_now_utc() - latest).total_seconds()
    if ago_sec < 1200:  # < 20 min
        status = "🟢 正常 (monitor cron 在跑)"
    elif ago_sec < 7200:  # < 2 hr
        status = "🟡 警告 (>20min 沒新 alert; 可能是市場時段以外, 也可能 cron 失敗)"
    elif ago_sec < 86400:
        status = "🟠 危險 (今天有跑過, 但 >2hr 沒新訊號)"
    else:
        status = "🔴 故障 (>24hr 沒任何 alert; 檢查 GH Actions)"
    return {
        "latest": latest.isoformat(),
        "latest_ago": _ago(latest),
        "status": status,
    }


# === 6. 推播紀錄 (notifier 寫入) ===
def record_push(push_type: str, ok: bool, error_msg: Optional[str] = None) -> None:
    """notifier.send_message 每次呼叫後紀錄. 寫到 monitor_state["push_history"].
    結構: [{ts, type, ok, err}, ...] 最多 PUSH_HISTORY_MAX 筆.
    """
    try:
        state = watchlist_store.load_monitor_state()
        hist = state.get("push_history") or []
        if not isinstance(hist, list):
            hist = []
        hist.append({
            "ts": _now_utc().isoformat(),
            "type": str(push_type)[:50],
            "ok": bool(ok),
            "err": str(error_msg)[:200] if error_msg else None,
        })
        # 只保留最後 PUSH_HISTORY_MAX 筆
        if len(hist) > PUSH_HISTORY_MAX:
            hist = hist[-PUSH_HISTORY_MAX:]
        state["push_history"] = hist
        watchlist_store.save_monitor_state(state)
    except Exception as e:
        print(f"[system_health] record_push failed: {e}", flush=True)


GEMINI_USAGE_KEEP_DAYS = 14
_GU_FIELDS = ("calls", "ok", "fail", "fallback", "retry", "waited_sec")

# 格式 (2026-12-14): gemini_usage[台北日期] = {"t": {欄位: 合計}, "r": {run_id: [6 個數字]}}
#   - 以前是直接累加的合計, 兩個 run 幾乎同時結束時會 last-writer-wins 少算一次。
#     現在每個 run 寫自己的 r[run_id], 存檔時 watchlist_store 用 merge_gemini_usage 聯集 → 不會互蓋。
#   - 前天以前的日期不會再有人寫入, 存檔時把 r 收進 t (只剩一組合計), 保持 state 體積小。
#   - 舊格式 (日期底下直接是 {"calls": ..}) 讀寫時當成 t。


def _gu_day(v) -> Dict:
    """一天的紀錄正規化成 {"t": {...}, "r": {...}}。"""
    if not isinstance(v, dict):
        return {"t": {}, "r": {}}
    if "t" in v or "r" in v:
        t = v.get("t") if isinstance(v.get("t"), dict) else {}
        r = v.get("r") if isinstance(v.get("r"), dict) else {}
        return {"t": dict(t), "r": dict(r)}
    return {"t": dict(v), "r": {}}  # 舊格式


def _gu_total(day_rec: Dict) -> Dict:
    d = _gu_day(day_rec)
    out = {k: int(d["t"].get(k, 0) or 0) for k in _GU_FIELDS}
    out["runs"] = int(d["t"].get("runs", 0) or 0)
    for vals in d["r"].values():
        if isinstance(vals, list):
            for k, x in zip(_GU_FIELDS, vals):
                out[k] += int(x or 0)
            out["runs"] += 1
    return out


def _gu_compact(usage: Dict, today: str) -> Dict:
    """前天以前的日期把各 run 紀錄收成合計; 只留最近 GEMINI_USAGE_KEEP_DAYS 天。"""
    cutoff = (dt.date.fromisoformat(today) - dt.timedelta(days=1)).isoformat()
    out = {}
    for day in sorted(usage)[-GEMINI_USAGE_KEEP_DAYS:]:
        d = _gu_day(usage[day])
        out[day] = {"t": _gu_total(d), "r": {}} if day < cutoff else d
    return out


def merge_gemini_usage(persisted, ours) -> Dict:
    """存檔時合併 (watchlist_store._flush_state 呼叫): 同一天的各 run 紀錄取聯集。
    已經收成合計 (r 是空的) 的那一份優先 —— 那天不會再有新 run, 再加上另一邊的 r 會重複算。"""
    a = persisted if isinstance(persisted, dict) else {}
    b = ours if isinstance(ours, dict) else {}
    out = {}
    for day in set(a) | set(b):
        if day not in a or day not in b:
            out[day] = a.get(day, b.get(day))
            continue
        da, db = _gu_day(a[day]), _gu_day(b[day])
        for d in (da, db):
            if d["t"] and not d["r"]:
                out[day] = d
                break
        else:
            out[day] = {"t": da["t"] or db["t"], "r": {**da["r"], **db["r"]}}
    today = (_now_utc() + dt.timedelta(hours=8)).strftime("%Y-%m-%d")
    return _gu_compact(out, today)


def _run_id() -> str:
    import os
    import uuid
    rid = os.environ.get("GITHUB_RUN_ID", "local")
    return f"{rid}.{os.environ.get('GITHUB_RUN_ATTEMPT', '1')}.{uuid.uuid4().hex[:4]}"


def record_gemini_usage(stats: Dict) -> None:
    """每次執行結束時把這次的 Gemini 用量記到 monitor_state["gemini_usage"][台北日期] (2026-12-12)。
    健康日報用它顯示「昨日呼叫幾次 / 失敗幾次」, 才知道離免費額度上限多遠。"""
    try:
        if not stats or not stats.get("calls"):
            return
        day = (_now_utc() + dt.timedelta(hours=8)).strftime("%Y-%m-%d")
        state = watchlist_store.load_monitor_state()
        usage = state.get("gemini_usage")
        if not isinstance(usage, dict):
            usage = {}
        cur = _gu_day(usage.get(day))
        cur["r"][_run_id()] = [int(stats.get(k, 0) or 0) for k in _GU_FIELDS]
        usage[day] = cur
        state["gemini_usage"] = _gu_compact(usage, day)
        watchlist_store.save_monitor_state(state, immediate=True)
    except Exception as e:
        print(f"[system_health] record_gemini_usage failed: {e}", flush=True)


def gemini_usage(day: str) -> Dict:
    """某個台北日期 (YYYY-MM-DD) 的 Gemini 用量合計; 沒有紀錄回 {}。"""
    try:
        usage = watchlist_store.load_monitor_state().get("gemini_usage") or {}
        if day not in usage:
            return {}
        return _gu_total(usage[day])
    except Exception as e:
        print(f"[system_health] gemini_usage read failed: {e}", flush=True)
        return {}


def fmt_gemini_usage_line(day: Optional[str] = None) -> str:
    """'🤖 Gemini 昨日 57 次 · 失敗 0 · 備援 2' (晨報頁尾 / 健康日報用); 沒紀錄回 ""。"""
    if day is None:
        day = ((_now_utc() + dt.timedelta(hours=8)).date() - dt.timedelta(days=1)).strftime("%Y-%m-%d")
    u = gemini_usage(day)
    if not u.get("calls"):
        return ""
    parts = [f"🤖 Gemini 昨日 {u['calls']} 次", f"失敗 {u.get('fail', 0)}"]
    if u.get("fallback"):
        parts.append(f"用備援 {u['fallback']}")
    if u.get("waited_sec"):
        parts.append(f"排隊 {u['waited_sec']} 秒")
    return " · ".join(parts)


def record_dashboard_open() -> None:
    """用戶開啟健康度 tab 自動 call. 紀錄一筆 DASHBOARD_PING 到 push_history.
    用途: 提供「絕對時間錨」, 對比 cron 推播時間判斷 cron 是否活著.
    """
    record_push("DASHBOARD_PING", True)


def record_cron_run(mode: str) -> None:
    """Cron 每次跑時記錄 (不管有沒推播). 給 cron entry point 呼叫.

    Bug fix: 之前 diagnose_cron_health 用 push_history 判定, 但 monitor mode 沒新訊號就
    不推播, 不代表 cron 故障. 改用 cron_runs 判定「最近 cron 嘗試跑的時間」.
    """
    try:
        from radar.core import watchlist_store
        state = watchlist_store.load_monitor_state()
        runs = state.setdefault("cron_runs", [])
        if not isinstance(runs, list):
            runs = []
        runs.append({
            "ts": _now_utc().isoformat(),
            "mode": str(mode or "unknown"),
        })
        # 留最近 200 筆
        state["cron_runs"] = runs[-200:]
        watchlist_store.save_monitor_state(state)
    except Exception as e:
        print(f"[system_health] record_cron_run fail (non-fatal): {e}", flush=True)


def diagnose_cron_health(monitor_state: Dict) -> Dict:
    """根據 cron_runs (心跳) 計算 cron 健康度.
    Bug fix: 改用 cron_runs 而非 push_history (沒推 ≠ 故障).
    """
    runs = monitor_state.get("cron_runs") or []
    hist = monitor_state.get("push_history") or []
    if not isinstance(runs, list):
        runs = []
    if not isinstance(hist, list):
        hist = []
    last_cron_ts = None
    last_push_ts = None
    last_ping_ts = None

    # 心跳 (cron 跑過) — 優先
    for r in runs:
        ts = _parse_iso(r.get("ts"))
        if ts is not None and (last_cron_ts is None or ts > last_cron_ts):
            last_cron_ts = ts

    # push_history 作 fallback (舊版相容) + 找 ping
    for h in hist:
        ts = _parse_iso(h.get("ts"))
        if ts is None:
            continue
        t = h.get("type", "")
        if t == "DASHBOARD_PING":
            if last_ping_ts is None or ts > last_ping_ts:
                last_ping_ts = ts
        else:
            if last_push_ts is None or ts > last_push_ts:
                last_push_ts = ts
    # 若沒 cron_runs 資料, fallback 用 push_history
    if last_cron_ts is None:
        last_cron_ts = last_push_ts

    if last_cron_ts is None:
        return {
            "status": "🟡 尚無資料",
            "label": "cron_runs / push_history 都沒紀錄 — 等下次 cron 跑或 dashboard 開啟",
            "last_cron_ago": "—",
            "last_ping_ago": _ago(last_ping_ts),
            "lag_sec": None,
            # Bug fix (2026-09): 這條 return 用 is_within_window, 正常那條用 in_session,
            # 而 app.py:3894 讀的是 is_within_window → 該提示永遠不顯示。兩個都給, 值一致。
            "is_within_window": False,
            "in_session": False,
            "is_weekend": False,
        }

    now = _now_utc()
    cron_lag_sec = (now - last_cron_ts).total_seconds()

    # 判斷 (考慮週末/盤外時段)
    weekday = now.weekday()
    is_weekend = weekday >= 5
    cur_hour = now.hour + now.minute / 60.0
    in_session = (1.0 <= cur_hour < 5.5) or (13.0 <= cur_hour < 21.5)
    # 寬鬆時段 (盤外 / 週末): cron 本來就少跑, 標準放寬
    if is_weekend or not in_session:
        warn_threshold = 12 * 3600   # 放寬: 6→12 hr
        fail_threshold = 48 * 3600   # 放寬: 24→48 hr
    else:
        warn_threshold = 2 * 3600    # 放寬: 30min→2hr (monitor 每 4hr 跑)
        fail_threshold = 8 * 3600    # 放寬: 2hr→8hr

    if cron_lag_sec < warn_threshold:
        status = "🟢 Cron 健康"
        label = f"最近 cron 跑過 {_ago(last_cron_ts)} (在預期範圍內)"
    elif cron_lag_sec < fail_threshold:
        status = "🟡 Cron 延遲"
        label = f"最近 cron 跑過 {_ago(last_cron_ts)} (>{warn_threshold//3600}hr, 可能延遲)"
    else:
        status = "🔴 Cron 故障"
        label = f"最近 cron 跑過 {_ago(last_cron_ts)} (>{fail_threshold//3600}hr, 立即檢查 GH Actions!)"

    return {
        "status": status,
        "label": label,
        "last_cron_ago": _ago(last_cron_ts),
        "last_ping_ago": _ago(last_ping_ts) if last_ping_ts else "—",
        "lag_sec": int(cron_lag_sec),
        "in_session": in_session,
        "is_within_window": in_session,   # 同義別名 — app.py 讀的是這個
        "is_weekend": is_weekend,
    }


def _summarize_push_history(monitor_state: Dict, hours: int = 24) -> Dict:
    """過去 N 小時推播統計 (不含 DASHBOARD_PING)."""
    hist = monitor_state.get("push_history") or []
    if not isinstance(hist, list):
        return {"total": 0, "ok": 0, "fail": 0, "by_type": {}, "recent": []}
    cutoff = _now_utc() - dt.timedelta(hours=hours)
    recent = []
    for h in hist:
        ts = _parse_iso(h.get("ts"))
        if ts and ts >= cutoff and h.get("type") != "DASHBOARD_PING":
            recent.append(h)
    by_type = {}
    ok_n, fail_n = 0, 0
    for r in recent:
        t = r.get("type", "?")
        by_type.setdefault(t, {"ok": 0, "fail": 0})
        if r.get("ok"):
            by_type[t]["ok"] += 1
            ok_n += 1
        else:
            by_type[t]["fail"] += 1
            fail_n += 1
    return {
        "total": len(recent),
        "ok": ok_n,
        "fail": fail_n,
        "by_type": by_type,
        "recent": recent[-15:],
    }


def collect_health() -> Dict:
    """整合所有健康指標."""
    try:
        state = watchlist_store.load_monitor_state() or {}
    except Exception as e:
        state = {}
        print(f"[system_health] load_monitor_state failed: {e}", flush=True)

    module_status = _extract_module_status(state)
    return {
        "ts": _now_utc().isoformat(),
        "cron_health": diagnose_cron_health(state),
        "gh_actions": _guess_gh_actions_health(module_status),
        "modules": module_status,
        "finmind": _check_finmind_quota(),
        "gemini": _check_gemini(),
        "telegram": _check_telegram(),
        "push_24h": _summarize_push_history(state, hours=24),
        "push_7d": _summarize_push_history(state, hours=24 * 7),
    }
