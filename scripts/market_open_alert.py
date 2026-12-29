"""
scripts/market_open_alert.py
Standalone script — 由 GitHub Actions cron 在台股 / 美股開盤後 30 分鐘呼叫。

用法:
    python scripts/market_open_alert.py tw   # 台股
    python scripts/market_open_alert.py us   # 美股
"""

from __future__ import annotations

import logging
import os
import sys
import types
from pathlib import Path

# 抑制 streamlit cache 在非 runtime 環境下的警告
logging.getLogger("streamlit").setLevel(logging.ERROR)
logging.getLogger("streamlit.runtime").setLevel(logging.ERROR)
logging.getLogger("streamlit.runtime.caching").setLevel(logging.ERROR)

# 加入上層目錄到 path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 本次執行的狀態旗標 (用 dict 讓嵌套函式不必宣告 global)。
# main_push_failed: 某個 handler 已經明確知道「這個 slot 的主推播沒有送出去」。
#   push_dedup 的 slot claim 會據此拒絕登記, 讓備援 cron 還有第二次機會 —— 原本只看
#   notifier.SEND_OK_COUNT 有沒有增加, 但「推播失敗通知」本身也是一封成功的推播,
#   於是主推失敗時反而把 slot claim 掉, 備援 cron 整天不補推而 Actions 還是綠燈。
_RUN_FLAGS = {"main_push_failed": False, "claimed": False}


def _filter_by_dir(alerts, alert_type, dir_of):
    """alert_priority 跨類去重, 但方向依每一筆決定 (原本固定 "up"/"down")。

    Bug fix: 籌碼異常的「法人連賣」(direction=sell) 與盤中「反彈」(type=rebound) 都被用錯方向
    去重 / 標記 → 賣訊被「早上推過的看多」擋掉, 或反彈被「剛推過的回檔」擋掉, 且標記成錯的方向
    又反過來擋掉之後真正同方向的推播。
    """
    from radar.core import alert_priority as _apd
    out = []
    for d in ("up", "down"):
        group = [a for a in alerts if dir_of(a) == d]
        if group:
            out += _apd.filter_dedup_picks(group, alert_type, d)
    keep = {id(a) for a in out}
    return [a for a in alerts if id(a) in keep]


def _mark_by_dir(alerts, alert_type, dir_of):
    from radar.core import alert_priority as _apd
    for d in ("up", "down"):
        group = [a for a in alerts if dir_of(a) == d]
        if group:
            _apd.mark_picks_pushed(group, alert_type, d)


def _reversal_dir(a):
    return "up" if a.get("type") == "rebound" else "down"


def _chip_dir(a):
    return "down" if str(a.get("direction", "")).lower() in ("sell", "down") else "up"


def _claim_main_now(market: str) -> None:
    """主推播「確定送達」的當下就登記 slot claim。

    Bug fix: 原本只在 atexit 登記; 主推送完後若後面的慢工 (chip_div 掃 80 檔等) 把 run 拖過
    timeout-minutes: 20 被砍, atexit 不會執行 → 沒有 claim → 備援 cron 再推一次整封 (重複)。
    """
    try:
        from radar.core import push_dedup as _pdc
        if _pdc.should_guard(market) and not _RUN_FLAGS.get("claimed"):
            _pdc.claim_day(market)
            _RUN_FLAGS["claimed"] = True
            print(f"[push_dedup] '{market}' 主推播已送達 → 立即登記 claim", flush=True)
    except Exception as _e:
        print(f"[push_dedup] 立即 claim 失敗 (non-fatal, atexit 會再試): {_e}", flush=True)


def _run_watchlist_triggers(tag: str) -> None:
    """自選股條件觸發: 找到就「直接推播」, 送達才算用掉 (one-shot)。

    Bug fix (2026-11): 原本只把觸發結果排進 watchlist_triggers_today, 等 15:00 盤後總結才顯示,
    並且「排進去就 mark fired (解除警戒)」。但台股 KD/MACD/均線交叉要收盤後 (UTC 06:00 後) 才判斷,
    亞股 monitor 最後一班是 05:08 UTC → 第一次能判斷交叉的是晚上的美股 monitor, 那時 15:00 總結
    早就送出, 隔天又被「只留今天」濾掉 → 使用者設的觸發被用掉卻從來沒收到。
    改成: 觸發 → 先 claim (避免併發重複) → 直接送 → 送失敗回滾重新上膛。15:00 總結仍會列出今日已觸發的。
    """
    try:
        from radar.alerts import watchlist_triggers as _wt
        fired = _wt.check_triggers() or []
        if not fired:
            return
        print(f"[watchlist_triggers:{tag}] {len(fired)} fired → 直接推播", flush=True)
        prev = _wt.mark_triggers_fired(fired)  # claim; 回傳舊狀態供回滾
        try:
            msg = _wt.fmt_trigger_alerts(fired)
            ok, info = notifier.send_message(msg, disable_preview=True) if msg else (False, "empty")
        except Exception as _se:
            ok, info = False, str(_se)
        print(f"[watchlist_triggers:{tag}] sent ok={ok} {info}", flush=True)
        if not ok:
            _wt.unmark_triggers_fired(fired, prev)
            return
        # 記進今日清單 (給 15:00 盤後總結顯示「今日已觸發」; 只是紀錄, 失敗不影響)
        try:
            from radar.core import watchlist_store
            import datetime as _dt
            state = watchlist_store.load_monitor_state()
            today_str = (_dt.datetime.utcnow() + _dt.timedelta(hours=8)).date().strftime("%Y-%m-%d")
            wt_today = [t for t in (state.get("watchlist_triggers_today") or []) if t.get("date") == today_str]
            for f in fired:
                if not any(t.get("stock_id") == f.get("stock_id") and t.get("trigger_type") == f.get("type")
                           for t in wt_today):
                    wt_today.append({"date": today_str, "stock_id": f.get("stock_id"),
                                     "trigger_type": f.get("type"), "type_label": f.get("type_label"),
                                     "current": f.get("current"), "value": f.get("value")})
            state["watchlist_triggers_today"] = wt_today
            watchlist_store.save_monitor_state(state)
        except Exception as _qe:
            print(f"[watchlist_triggers:{tag}] 今日清單紀錄失敗 (non-fatal, 已送出): {_qe}", flush=True)
    except Exception as _wte:
        print(f"[watchlist_triggers:{tag}] check failed (non-fatal): {_wte}", flush=True)


# 盤中合併推播 (系統性大跌 / 反轉 / 開盤即弱即強) 各 check_* 寫入的 top-level state key
_INTRADAY_CLAIM_KEYS = ("systemic_crash_alerts", "intraday_reversal", "weak_open")


def _push_stop_loss_breaches(tag: str) -> None:
    """檢查所有持倉的停損, 跌破 / 接近就推一封 (每檔每天 1 次, 去重在 holdings_tracker)。"""
    try:
        from radar.alerts import holdings_tracker
        from radar.notify import notifier
        breaches = holdings_tracker.check_stop_loss_breaches()
        if not breaches:
            return
        msg = notifier.fmt_stop_loss_alerts(breaches)
        if not msg:
            return
        print(f"[stop_loss] {tag}: {len(breaches)} 檔跌破 / 接近停損", flush=True)
        # check 在回傳前就蓋了 fired 章 → 送失敗要回滾, 否則當天不會再推
        ok, info = notifier.send_message(msg)
        print(f"[stop_loss] send ok={ok} info={info}", flush=True)
        if not ok:
            holdings_tracker.unmark_stop_loss_fired(breaches)
            print("[stop_loss] 送出失敗 → 已回滾 fired 章, 下個 tick 可重試", flush=True)
    except Exception as e:
        print(f"[stop_loss] {tag} 檢查失敗 (non-fatal): {e}", flush=True)


def _remember_holiday_news(data: dict) -> None:
    """記下假日 / 週末推播印過的新聞與 Trump 言論, 下一封不再重複。"""
    push_seen.mark("holiday_news", [push_seen.text_key(n.get("title")) for n in (data.get("news") or [])[:8]])
    push_seen.mark("trump", [push_seen.text_key(t.get("text")) for t in (data.get("trump") or [])[:2]])


def _snapshot_state_keys(keys) -> dict:
    """送出前先記下這幾個 key 的原值 (不存在記為 None), 送失敗時用來回滾。"""
    import copy as _copy
    try:
        from radar.core import watchlist_store as _wss
        st_ = _wss.load_monitor_state()
        return {k: _copy.deepcopy(st_.get(k)) for k in keys}
    except Exception as _e:
        print(f"[rollback] snapshot failed (non-fatal): {_e}", flush=True)
        return {}


def _restore_state_keys(snapshot: dict, tag: str) -> None:
    if not snapshot:
        return
    try:
        from radar.core import watchlist_store as _wss
        st_ = _wss.load_monitor_state()
        for k, v in snapshot.items():
            # 原本不存在 → 設成 {} 而不是 pop: save 只寫「改過的 key」, 刪除無法表達 (merge 會留住舊值);
            # 這三個模組都用 setdefault 讀, {} 與「不存在」等價。
            st_[k] = {} if v is None else v
        _wss.save_monitor_state(st_)
        print(f"[{tag}] 送出失敗 → 已回滾 {', '.join(snapshot)} (下個 tick 會重新判斷)", flush=True)
    except Exception as _e:
        print(f"[{tag}] rollback failed: {_e}", flush=True)


def _main_push_failed(market: str, why: str) -> None:
    """標記「主推播沒送出去」→ 不 claim slot, 讓備援 / 晚到的 cron 還能補推。"""
    _RUN_FLAGS["main_push_failed"] = True
    print(f"::warning::[{market}] 主推播未送出: {why}", flush=True)


# ---------------------------------------------------------------------------
# 1) 在 import 任何模組前，先確認 streamlit 可用 (script 環境也會裝)
# ---------------------------------------------------------------------------
try:
    import streamlit as st
    # streamlit 在非 streamlit runtime 下，cache_data 仍會 work，只是不會持久 cache
    # secrets 在非 runtime 下會 throw，所以 _secret 會 fall back 到 os.environ
except ImportError:
    # 萬一沒裝，給個 stub 避免 crash
    st_stub = types.ModuleType("streamlit")
    def _passthrough_decorator(*a, **kw):
        if len(a) == 1 and callable(a[0]):
            return a[0]
        def deco(f):
            return f
        return deco
    st_stub.cache_data = _passthrough_decorator       # type: ignore
    st_stub.cache_resource = _passthrough_decorator   # type: ignore
    st_stub.secrets = {}                              # type: ignore
    st_stub.warning = lambda *a, **k: None            # type: ignore
    st_stub.info = lambda *a, **k: None               # type: ignore
    st_stub.error = lambda *a, **k: None              # type: ignore
    sys.modules["streamlit"] = st_stub


# ===== 自我診斷：依序 import 所有需要的模組 =====
print("=== Module Imports ===")
_required_modules = [
    "radar.data.data_sources", "radar.screeners.tw_screener", "radar.analysis.sector_pulse",
    "radar.screeners.us_screener", "radar.notify.notifier", "radar.analysis.ai_analyzer",
    "radar.analysis.market_predictor", "radar.analysis.stock_catalyst",
    "radar.data.news_sources", "radar.data.earnings_calendar",
    "radar.screeners.market_open_picks",
]
_missing = []
import importlib as _importlib
for _mod in _required_modules:
    try:
        _importlib.import_module(_mod)
        print(f"  [OK]   {_mod}")
    except Exception as _e:
        print(f"  [FAIL] {_mod}: {_e}")
        _missing.append(_mod)
if _missing:
    print(f"❌ 失敗的 modules: {_missing}")
    print("→ 請確認以下檔案都有上傳到 GitHub (含 radar/ 資料夾與各層 __init__.py):")
    for _m in _missing:
        print(f"   - {_m.replace('.', '/')}.py")
    sys.exit(3)
print("==================\n")

from radar.analysis import ai_analyzer
from radar.screeners import market_open_picks
from radar.notify import notifier
from radar.core import push_seen


# === Monitor check timeout helper — 防單一 check 卡死 ===
def _run_with_timeout(fn, name: str, timeout_sec: int = 30, default=None):
    """跑一個函式, 給 timeout. 若超時或拋異常, log + return default.

    用 ThreadPoolExecutor 不用 signal (signal 在 thread / Windows 不能用).

    Bug fix (2026-08): 原本把 executor 包在 `with` 裡 —— ThreadPoolExecutor.__exit__ 會
    呼叫 shutdown(wait=True), 而執行中的 future 無法 cancel, 所以 `return default` 之後
    函式仍會阻塞到 fn() 自然跑完。timeout 從來沒有生效過, 只有那行 log 會準時印出來
    (實測: timeout=2s、工作 8s → log 在 2.0s 印出, 函式 8.0s 才 return)。
    後果: monitor 裡任一個 check 被 yfinance 限流卡住, 排在後面的持倉停損警報 (Tier 0)
    等等就會因為 workflow 的 timeout-minutes 到期而整批沒跑, 而 log 顯示「已 timeout 跳過」。
    改成手動建立 executor + shutdown(wait=False), 讓逾時的工作留在背景, 主流程立刻往下走。
    (daemon thread 會隨 process 結束被回收, 不會拖住 job 或 atexit。)
    """
    # 2026-12-15 修: ThreadPoolExecutor 的 worker 在 Python 3.9+ 不是 daemon —— 直譯器結束時
    # 會先 join 它們, 之後才跑 atexit。卡住的 check 因此把 atexit 裡的 close_batched_state
    # (monitor 整批 claim / 每日上限只在這時寫入) 和 _claim_if_actually_pushed 一起拖住,
    # 被 20 分鐘上限砍掉時整批都沒存 → 下一輪全部重推。改用真正的 daemon thread。
    import threading as _th
    box: dict = {}
    done = _th.Event()

    def _runner():
        try:
            box["value"] = fn()
        except Exception as e:  # 交給主執行緒印
            box["error"] = e
        finally:
            done.set()
    try:
        _th.Thread(target=_runner, name=f"check-{name}", daemon=True).start()
    except Exception as e:
        print(f"[monitor wrapper fail] {name}: {e}", flush=True)
        return default
    if not done.wait(timeout_sec):
        print(f"[monitor timeout] {name} > {timeout_sec}s, skip (背景執行緒放生, 主流程繼續)",
              flush=True)
        return default
    if "error" in box:
        e = box["error"]
        print(f"[monitor error] {name}: {type(e).__name__}: {str(e)[:100]}", flush=True)
        return default
    return box.get("value", default)


def _summarize_tw_for_ai(data: dict) -> str:
    if data.get("error"):
        return ""
    lines = []
    # 美股隔夜行情 (重要 macro context)
    us_ov = data.get("us_overnight") or {}
    if us_ov:
        us_lines = []
        for sym in ["SPY", "QQQ", "DIA"]:
            if sym in us_ov and us_ov[sym].get("pct") is not None:
                us_lines.append(f"{sym} {us_ov[sym]['pct']:+.2f}%")
        if us_lines:
            lines.append("美股隔夜: " + " / ".join(us_lines))
        sec_df = us_ov.get("sectors")
        if sec_df is not None and not sec_df.empty:
            top_sec = ", ".join(f"{r['symbol']} ({r['1d_%']:+.2f}%)" for _, r in sec_df.head(3).iterrows())
            lines.append(f"美股強勢板塊: {top_sec}")
        fg_d = us_ov.get("fg") or {}
        if fg_d.get("score") is not None:
            lines.append(f"CNN F&amp;G: {fg_d['score']:.0f} ({fg_d.get('rating')})")
        lines.append("")

    # 日韓 leading indicator (比台股早 1 小時開盤)
    asia = data.get("asia") or {}
    asia_snapshot = asia.get("snapshot") or []
    asia_events = asia.get("events") or []
    if asia_snapshot or asia_events:
        lines.append("日韓盤中行情 (比台股早 1 小時開盤，可作 leading indicator):")
        for s in asia_snapshot:
            name = s.get("market", "")
            dp = s.get("daily_pct", 0)
            five = s.get("5d_pct", 0)
            lines.append(f"  {name}: 今日 {dp:+.2f}% / 5d {five:+.2f}%")
        if asia_events:
            lines.append("  異常事件:")
            for ev in asia_events[:5]:
                name = ev.get("market", "")
                event = ev.get("event", "")
                msg = ev.get("msg", "")
                lines.append(f"    - {name} [{event}] {msg}")
        lines.append("")

    themes_df = data.get("themes")
    if themes_df is not None and not themes_df.empty:
        lines.append("熱門題材排行:")
        for _, r in themes_df.iterrows():
            lines.append(f"  {r.get('題材')}: 平均 {r.get('平均%')}% 上漲 {int(r.get('上漲家數',0))}/{int(r.get('樣本數',0))}")
    for p in data.get("picks", []):
        theme = p.get("theme")
        stocks = p.get("stocks")
        if stocks is None or stocks.empty:
            continue
        names = ", ".join(f"{r.get('stock_id')} {r.get('stock_name','')} ({r.get('今日%')}%)"
                            for _, r in stocks.iterrows())
        lines.append(f"  [{theme}] 候選: {names}")
    return "\n".join(lines)


def _summarize_us_for_ai(data: dict) -> str:
    if data.get("error"):
        return ""
    lines = []
    sectors = data.get("sectors")
    if sectors is not None and not sectors.empty:
        lines.append("板塊輪動 (1d):")
        for _, r in sectors.iterrows():
            lines.append(f"  {r.get('symbol')} {r.get('sector','')}: {r.get('1d_%'):.2f}%")
    for sp in data.get("sector_picks", []):
        sec = sp.get("sector")
        stocks = sp.get("stocks")
        if stocks is None or stocks.empty:
            continue
        names = ", ".join(f"{r.get('symbol')} ({r.get('今日%')}%)" for _, r in stocks.iterrows())
        lines.append(f"  [{sec}] 候選: {names}")
    growth = data.get("growth")
    if growth is not None and not growth.empty:
        names = ", ".join(f"{r.get('symbol')}" for _, r in growth.head(5).iterrows())
        lines.append(f"  成長動能 IPO 池: {names}")
    return "\n".join(lines)


def _run_us_open_main(market: str) -> bool:
    """美股開盤/中盤「主分析」(開盤後半小時) — 抽成獨立函式, 讓它在 handler 最前面優先送出。
    原本它排在 analyst/insider、利率週期、突破掃描等次要 alert 之後, 那些慢工 (各自抓網路)
    會把「開盤後半小時」主推延遲一小時級; 且配上 20 分 job timeout, 慢工吃光額度時主推會被
    整個砍掉、一則都收不到。改成「先送主推, 再跑次要 alert」→ 主推準時、且一定送得出去。
    回傳是否有送出。"""
    label = "開盤後 30 分鐘 (10:00 EDT)" if market == "us_open" else "開盤後 2 小時 (11:30 EDT)"
    print(f"Running US {label} (主分析優先送出)...", flush=True)
    try:
        data = market_open_picks.get_us_open_picks()
    except Exception as e:
        print(f"get_us_open_picks fatal failure: {e}", flush=True)
        _RUN_FLAGS["main_push_failed"] = True
        try:
            notifier.send_message(
                f"<b>美股 {label} 推播失敗</b>\n\n原因: <code>{type(e).__name__}: {str(e)[:200]}</code>",
                count_as_push=False,   # 失敗通知不算「有成功推播」, 否則會 claim 掉 slot
            )
        except Exception:
            pass
        return False
    if data.get("error"):
        print(f"data error: {data['error']}", flush=True)
    ai_text = ""
    # 美股中盤 (開盤後 1.5 小時) 盤勢沒什麼變化時, 不再重跑一次 AI 觀點 (2026-12-12 省 Gemini):
    # 跟台股中盤同一條規則 —— S&P 500 相對昨收 |漲跌| < 0.5% 就沿用開盤時的 AI 觀點。
    _skip_us_mid_ai = False
    if market == "us_mid":
        try:
            from radar.data import data_sources as _ds_spx
            _spx = _ds_spx.fetch_yf_history("^GSPC", period="5d", interval="1d")
            _c = _spx["Close"].astype(float)
            _spx_pct = (float(_c.iloc[-1]) / float(_c.iloc[-2]) - 1) * 100
            _skip_us_mid_ai = abs(_spx_pct) < 0.5
            print(f"[us_mid] S&P 500 vs 昨收 {_spx_pct:+.2f}% → "
                  f"{'盤勢平穩, 不重跑 AI 觀點' if _skip_us_mid_ai else '變化夠大, 重跑 AI 觀點'}", flush=True)
        except Exception as _se:
            print(f"[us_mid] S&P 變化判斷失敗, 照常跑 AI: {_se}", flush=True)
    if ai_analyzer.gemini_available() and not _skip_us_mid_ai:
        try:
            ok, ai_text = ai_analyzer.analyze_open_picks("US", _summarize_us_for_ai(data))
            if not ok:
                ai_text = ""
        except Exception as e:
            print(f"Gemini exception: {e}", flush=True)
            ai_text = ""
    try:
  
        try:
            from radar.data import news_sources as _ns
            data["external_signals"] = _ns.fetch_external_signals_bounded(timeout_sec=5.0)
        except Exception as _ext_e:
            print(f"[{market}] external_signals 預抓失敗 (non-fatal, 主推照常送出): {_ext_e}", flush=True)
        data = push_seen.trim_session(data, market)
        msg = notifier.fmt_us_open_picks(data, ai_text=ai_text)
        if market == "us_mid":
            msg = msg.replace("美股開盤 · 資金流向", "美股中盤更新 · 資金流向")
            if _skip_us_mid_ai and msg:
                msg = msg.rstrip() + "\n\n<i>盤勢平穩 (S&amp;P 500 與昨收差距 ±0.5% 內), AI 觀點請看開盤推播</i>"
    except Exception as _fe:
        print(f"[{market}] fmt_us_open_picks 失敗 (non-fatal): {_fe}", flush=True)
        msg = ""
    if msg:
        ok_uo, info_uo = notifier.send_message(msg, disable_preview=True)
        print(f"[us_{('mid' if market == 'us_mid' else 'open')}] 主分析 TG send: ok={ok_uo}, info={info_uo}", flush=True)
        # Bug fix: 原本不管送出成功與否都 return True (docstring 寫的是「回傳是否有送出」),
        # 送失敗時上層會以為主推已出去。
        if not ok_uo:
            _RUN_FLAGS["main_push_failed"] = True
        else:
            push_seen.remember_session(data, market, msg)
            _claim_main_now(market)  # 主推送達即登記 (後面的次要掃描可能拖到 timeout, atexit 不會跑)
        return bool(ok_uo)
    # fmt 失敗 / 空訊息 → 主推沒送出去, 不可以讓次要 alert 的成功把 slot claim 掉
    _RUN_FLAGS["main_push_failed"] = True
    return False


def main() -> int:
    market = (sys.argv[1] if len(sys.argv) > 1 else "tw_open").lower()
    # 舊參數相容
    if market == "tw":
        market = "tw_open"
    if market == "us":
        market = "us_open"

    # 心跳: cron 每次啟動都記 (給 system_health 判定 cron 是否健康)
    try:
        from radar.core import system_health as _sh_hb
        _sh_hb.record_cron_run(market)
    except Exception as _hbe:
        print(f"[heartbeat] record_cron_run fail (non-fatal): {_hbe}", flush=True)

    # === 遲到守衛: GitHub cron 延遲數小時時, 不推「已過時」的盤前 / 開盤 / 盤中內容 ===
    from radar.core import schedule_guard as _sg
    _stale = _sg.check_stale(market)
    if _stale:
        print(f"::warning::[schedule_guard] {_stale}", flush=True)
        _sg.notify_stale_skip(market, _stale)
        return 0
    if market != "monitor":
        _sg.record_punctual_run(market)  # 準時 run 有跑到 (不論有沒有推), 給延遲提醒判斷用

    # === 排程去重守衛 (cron drift 防重複) ===
    # 一天只該推一次的 slot (tw_open / us_close / morning_recap …) 若因 cron drift
    # 被誤路由 / 兩個相鄰 cron 落進同一 slot → 同一則內容一天推兩次。這裡在送出前
    # claim 一次, window 內已送過就跳過。monitor 等「本來就多跑」的不套; 手動觸發
    try:
        import os as _os
        # 準時觸發 (cron-job.org / 工作排程器, source=punctual) 跟 cron 一樣要先查「是否已推過」;
        # 只有真正的手動補推 (source=manual) 才不被去重擋。
        # (2026-11 修: 原本所有 workflow_dispatch 都略過去重 → GitHub 準時那天, cron 先推完後
        #  準時觸發又推一次)
        _is_manual = (_os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
                      and (_os.environ.get("DISPATCH_SOURCE") or "manual") != "punctual")
        from radar.core import push_dedup as _pd
        # window 從 50 分拉到 5 小時: 原本 50 分只擋得住 cron drift 幾十分鐘的重複,
        # 但 GitHub Actions 排程佇列延遲常達 1~2 小時 —— 本機準時 dispatch 推完後,
        # 遲到的 cron run 會在 1~2 小時後把同一則再推一次 (50 分 window 擋不住)。
        # 2026-11: 再拉到 16 小時。實測 GitHub cron 延遲已到 4~6.5 小時 (且逐月變長),
        # 300 分窗擋不住「外部準時觸發推完 → 6 小時後遲到的 cron 又推一次」。
        # 受守衛的 slot 每天最多一次, 隔天同 slot 在 24 小時後, 16 小時窗不會誤擋。
        _DEDUP_WINDOW_MIN = 960
        if _pd.should_guard(market):

            # Bug fix: 手動 / 外部準時觸發 (cron-job.org 的 workflow_dispatch) 原本「送出前」就
            # force_claim → 這次若 FinMind 掛掉、主推沒送出, claim 已寫入, 晚到的 cron 備援會
            # 被擋 →  當天這則永久遺失, Actions 還是綠燈。現在手動觸發只「不被擋」,
            # claim 一樣等主推真的送達才登記 (下面的 _claim_main_now / atexit)。
            if _is_manual:
                print(f"[push_dedup] 手動 / 準時觸發 '{market}' — 不被去重擋; 送達後才登記 claim",
                      flush=True)
            # 2026-11-27: 改成「同一個交易日」才算重複 (見 push_dedup.claimed_for_day);
            # 原本 16 小時窗會讓昨天晚到的 cron 擋掉今天的準時推播。
            if (not _is_manual) and _pd.claimed_for_day(market):
                # 唯讀檢查 — 前面已經有一次「成功推出去」的 run, 這次是重複觸發
                print(f"[push_dedup] '{_pd.day_key(market)}' 已成功推播過, 本次跳過。", flush=True)
                return 0
            if True:
                # 還沒人推過 (或手動觸發) → 這次去跑。等真的送出成功了才登記 claim,
                # 中途失敗就不登記, 讓備援 cron 還有第二次機會。
                import atexit as _atexit
                _send_before = getattr(notifier, "SEND_OK_COUNT", 0)

                def _claim_if_actually_pushed(_m=market, _b=_send_before):
                    try:
                        # Bug fix: 原本只看 SEND_OK_COUNT 有沒有增加, 但「推播失敗通知」
                        # 本身也是一封推播 (us_open / tw_open 的 except 路徑 100% 會送),
                        # 於是主推失敗時反而 claim 掉 slot → 備援 cron 整天不補推, 而
                        # Actions 顯示綠燈。現在失敗通知改用 count_as_push=False 不計數,
                        # 並且只要有 handler 明確標記「主推沒送出去」就不 claim。
                        if _RUN_FLAGS.get("claimed"):
                            return  # 主推送達當下已登記
                        if _RUN_FLAGS.get("main_push_failed"):
                            print(f"[push_dedup] '{_m}' 主推播未送出 → 不登記, "
                                  f"備援 cron 仍可補推", flush=True)
                            return
                        if getattr(notifier, "SEND_OK_COUNT", 0) > _b:
                            _pd.claim_day(_m)
                            print(f"[push_dedup] '{_m}' 本次有成功推播 → 登記 claim", flush=True)
                        else:
                            print(f"[push_dedup] '{_m}' 本次一封都沒推出去 → 不登記, "
                                  f"備援 cron 仍可補推", flush=True)
                    except Exception as _ce:
                        print(f"[push_dedup] claim on exit 失敗 (non-fatal): {_ce}", flush=True)

                _atexit.register(_claim_if_actually_pushed)
    except Exception as _de:
        print(f"[push_dedup] 守衛例外, fail-open 照跑: {_de}", flush=True)

    # === 假日檢查 ===
    try:
        from radar.core import holiday_check

        if market == "monitor":
            # monitor 不檢查假日 (24x7 都跑, 自然會無新警報)
            print(f"=== Holiday Check ===")
            print(f"monitor mode: 24x7 執行，不檢查假日")
            print(f"=====================\n")
        elif market in ("heartbeat", "crypto_picks", "policy_watch"):
            # policy_watch (週報) 週一 09:47 TPE = 美東週日晚上, 若走下面的 US 檢查會被當成
            # 「週日休市」而永遠在準時那一次被跳過 → 不檢查股市假日。
            # heartbeat 每天跑; crypto 24/7 無休市 — 都不檢查股市假日。
            # (Bug fix 2026-08: crypto_picks 原本落到下面的 else, 被當成美股 →
            #  美股休市日 crypto 推播整天不送, 但幣圈根本沒休市。)
            print(f"=== Holiday Check ===")
            print(f"{market}: 不受股市假日影響, 照常執行")
            print(f"=====================\n")
        elif market == "weekend_recap":
            # 只在 Sat / Sun fire
            from radar.core import clock as _clock
            _tpe_d = _clock.tpe_today()  # 週末判斷以台北日期 (#16); 14:02 UTC 觸發時與 UTC 同日
            if _tpe_d.weekday() < 5:
                print(f"=== Weekend Recap Check ===")
                print(f"今日 weekday ({_tpe_d.strftime('%A')}), weekend_recap mode 跳過此次推播.")
                return 0
            print(f"=== Weekend Recap Check ===")
            print(f"今日 weekend ({_tpe_d.strftime('%A')}), 執行週末摘要推播")
            print(f"=====================\n")
        elif market == "holiday_news":
            # 反向邏輯: TW 開盤日才跳過 (其他正常推播會處理), 休市日才跑
            from radar.core import schedule_guard as _sgh
            if not holiday_check.is_market_closed_today("TW", today=_sgh.intended_market_date("TW")):
                print(f"=== Holiday Check ===")
                print(f"今日 TW 開盤交易日，holiday_news 跳過此次推播。")
                print(f"市場狀態: {holiday_check.market_status_summary()}")
                return 0
            print(f"=== Holiday Check ===")
            print(f"今日 TW 休市，執行假日重大消息推播")
            print(f"市場狀態: {holiday_check.market_status_summary()}")
            print(f"=====================\n")
        else:
            # Bug fix: pre_market_* / morning_action_tw 等都是台股, 不是 US
            # Bug fix (2026-08): 原本用 startswith 猜, 猜不到的一律當美股 →
            #   limit_up_precursor (台股篩選器) / ipo_weekly (台股新股) 被拿美股行事曆判假日:
            #   台股休市那天照跑 (資料是錯的), 美股休市那天反而整個跳過。
            #   改成「明列台股 slot」的白名單, 只有真的看美股的才走 US。
            _TW_SLOTS = {
                "tw_post_market", "morning_action_tw",
                "limit_up_precursor",  # 台股題材股篩選
                "ipo_weekly",          # 台股新股上市
            }
            if (market.startswith("tw") or market.startswith("pre_market")
                    or market in _TW_SLOTS):
                market_for_holiday = "TW"
            else:
                market_for_holiday = "US"
            # 用「排定時間」的當地日期: cron 延遲數小時會跨過當地午夜 (例 週五 us_close 晚 6 小時
            # 就被當成週六休市而整個跳過); 手動 / 準時觸發回 None → 照舊用現在時間。
            from radar.core import schedule_guard as _sgh
            _hol_day = _sgh.intended_market_date(market_for_holiday)
            if holiday_check.is_market_closed_today(market_for_holiday, today=_hol_day):
                print(f"=== Holiday Check ===")
                print(f"今日 {market_for_holiday} 休市，跳過此次推播。")
                print(f"市場狀態: {holiday_check.market_status_summary()}")
                return 0
            print(f"=== Holiday Check ===")
            print(f"{market_for_holiday} 開盤中，繼續執行")
            print(f"=====================\n")
    except Exception as e:
        print(f"⚠️ Holiday check failed: {e} - 忽略假日檢查繼續執行")

    # 診斷 log
    print(f"=== Secrets Check ===")
    finmind_ok = bool(os.environ.get('FINMIND_TOKEN'))
    tg_bot_ok = bool(os.environ.get('TELEGRAM_BOT_TOKEN'))
    tg_chat_ok = bool(os.environ.get('TELEGRAM_CHAT_ID'))
    gemini_ok = bool(os.environ.get('GEMINI_API_KEY'))
    print(f"FINMIND_TOKEN:      {'✓ set' if finmind_ok else '✗ MISSING'}")
    print(f"TELEGRAM_BOT_TOKEN: {'✓ set' if tg_bot_ok else '✗ MISSING'}")
    print(f"TELEGRAM_CHAT_ID:   {'✓ set' if tg_chat_ok else '✗ MISSING'}")
    print(f"GEMINI_API_KEY:     {'✓ set' if gemini_ok else '✗ not set (optional)'}")
    if not (finmind_ok and tg_bot_ok and tg_chat_ok):
        print("❌ 必要 secrets 缺失，無法繼續。請到 GitHub → Settings → Secrets → Actions 補上。")
        return 4
    print(f"")

    # Gemini: 只檢查設定, 不再每次實打一次 API (2026-12-12)
    # 原本每個 run 都先問 Gemini「2+3 等於多少」測 key —— 盤中監控一天跑 ~42 次, 等於每天
    # 白白用掉 ~42 次額度 (約佔全部 AI 呼叫的 4 成)。key 有沒有效改由每日 heartbeat 檢查一次,
    # 實際呼叫失敗也會在本次執行結束時的「[gemini] 本次執行呼叫 N 次 (失敗 M)」看到。
    print(f"=== Gemini ===")
    if gemini_ok:
        from radar.analysis import gemini_client as _gc
        print(f"✓ GEMINI_API_KEY set · 模型 {_gc.model_name()} (額度用完 / 型號不存在時自動改用 {_gc.FALLBACK_MODEL})")
    else:
        print("⊘ 沒有 GEMINI_API_KEY, AI 段落改用規則式內容")
    print(f"ai_analyzer.gemini_available(): {ai_analyzer.gemini_available()}")
    print(f"=======================\n")

    # 實測 FinMind Token 有效性 (避免後續 deep error)
    print(f"=== FinMind API Test ===")
    try:
        import requests as _req
        token = os.environ.get("FINMIND_TOKEN", "").strip()
        # 檢查 token 是否有 leading/trailing whitespace
        raw_token = os.environ.get("FINMIND_TOKEN", "")
        if raw_token != token:
            print(f"⚠️  Token 有前後空白 (raw len={len(raw_token)}, stripped len={len(token)}) — 已自動去除")
        if not token:
            print(f"✗ FINMIND_TOKEN 是空字串")
        else:
            r = _req.get(
                "https://api.finmindtrade.com/api/v4/data",
                params={"dataset": "TaiwanStockInfo", "token": token},
                timeout=10,
            )
            if r.status_code == 200:
                print(f"✓ FinMind token OK")
            elif r.status_code == 400 and "illegal" in r.text.lower():
                print(f"✗ FinMind token 被拒 (illegal): {r.text[:120]}")
                print(f"  → 請到 https://finmindtrade.com/ 重新生成, 並更新 GitHub secret")
            else:
                print(f"⚠️ FinMind HTTP {r.status_code}: {r.text[:120]}")
    except Exception as e:
        print(f"✗ FinMind test failed: {type(e).__name__}: {e}")
    print(f"========================\n")


    # === 🇺🇸 川普政策推播 (monitor 跑時, 60min cooldown) ===
    if market == "monitor":
        try:
            from radar.alerts import trump_policy_alert as _tp
            tp_alerts = _tp.check_trump_policy_news() or []
            try:
                from radar.core import push_cap as _pc_tp
                if tp_alerts and not _pc_tp.would_allow("trump_policy"):
                    print("[trump_policy] 今日推播上限已滿 → 不跑 Gemini、不 claim", flush=True)
                    tp_alerts = []
            except Exception as _pce:
                print(f"[trump_policy] push_cap 預檢失敗 (照常): {_pce}", flush=True)
            if tp_alerts:
                print(f"[trump_policy] triggered {len(tp_alerts)}", flush=True)
                _tp.mark_alerts_sent(tp_alerts)  # claim 在送出前 → 併發兩 tick 不會各送一次
                gem = _tp.analyze_with_gemini(tp_alerts)
                tp_msg = notifier.fmt_trump_policy_alerts(tp_alerts, gem)
                if tp_msg:
                    # Bug fix: 之前沒傳 category → 繞過 push_cap 每日 6 封次要 alert 共用上限,
                    # 只靠自己的 360min 冷卻 + 每日上限 3 把關, 標準不一致. 補上 category。
                    ok_tp, info_tp = notifier.send_message(
                        tp_msg, disable_preview=False, disable_notification=False,
                        category="trump_policy",
                    )
                    print(f"[trump_policy] sent ok={ok_tp}", flush=True)
                    if not ok_tp:
                        _tp.unmark_alerts_sent(tp_alerts)  # 送失敗 / cap 擋 → 回滾, 下個 tick 重試
                else:
                    _tp.unmark_alerts_sent(tp_alerts)
        except Exception as _e:
            import traceback
            print(f"[trump_policy] failed: {_e}", flush=True)
            traceback.print_exc()
            try:
                if tp_alerts:
                    _tp.unmark_alerts_sent(tp_alerts)
            except Exception as _ue:
                print(f"[trump_policy] unmark after failure also failed: {_ue}", flush=True)

    # === 🌏 日韓 leading alert (monitor 跑時, 台股盤中) ===
    if market == "monitor":
        try:
            from radar.alerts import asia_leading_alert as _al
            al_alerts = _al.check_asia_leading() or []
            if al_alerts:
                print(f"[asia_leading] triggered {len(al_alerts)}", flush=True)
                _al.mark_alerts_sent(al_alerts)  # claim 在送出前 → 防併發重複
                al_msg = notifier.fmt_asia_leading_alerts(al_alerts)
                if al_msg:
                    # Bug fix: 之前沒傳 category → 繞過 push_cap 每日共用上限, 補上。
                    ok_al, info_al = notifier.send_message(
                        al_msg, disable_preview=True, disable_notification=False,
                        category="asia_leading",
                    )
                    print(f"[asia_leading] sent ok={ok_al}", flush=True)
                    if not ok_al:
                        # 送失敗 → 回滾 claim, 讓下個 tick 重試 (否則整天漏掉這個日韓 leading)
                        try:
                            _al.unmark_alerts_sent(al_alerts)
                        except Exception:
                            pass
                else:
                    try:
                        _al.unmark_alerts_sent(al_alerts)
                    except Exception:
                        pass
        except Exception as _e:
            import traceback
            print(f"[asia_leading] failed: {_e}", flush=True)
            traceback.print_exc()

    # === 🏛 美股機構/內部人動向 (us_open 跑一次/天) ===
    # === 美股開盤/中盤『主分析』優先送出 (開盤後半小時) ===
    # 先送主推, 再跑下面的 analyst/insider、利率週期、突破掃描等次要 alert →
    # 「開盤後半小時」不再被那些慢工拖到一小時後, 也確保 timeout 內主推一定先出去。
    if market in ("us_open", "us_mid"):
        _run_us_open_main(market)

    if market == "us_open":
        try:
            from radar.alerts import analyst_insider_alert as _ai
            ai_alerts = _ai.check_analyst_insider() or []
            try:
                from radar.core import push_cap as _pc_ai
                if ai_alerts and not _pc_ai.would_allow("analyst_insider"):
                    print("[analyst_insider] 今日推播上限已滿 → 不跑 Gemini、不 claim", flush=True)
                    ai_alerts = []
            except Exception as _pce:
                print(f"[analyst_insider] push_cap 預檢失敗 (照常): {_pce}", flush=True)
            # Bug fix: 推播每類只顯示前 5 筆, 但原本把「全部」都 claim (保留 45 天) → 第 6 筆以後
            # 被標成已送卻從來沒出現在訊息裡。只 claim / 送出會顯示的那幾筆, 其餘下次再推。
            if ai_alerts:
                _ups = [a for a in ai_alerts if a.get("type") == "analyst_upgrade"][:5]
                _ins = [a for a in ai_alerts if a.get("type") == "insider_buy"]
                _ceo = [a for a in _ins if a.get("is_ceo_cfo")][:5]
                _oth = [a for a in _ins if not a.get("is_ceo_cfo")][:5]
                _rest = [a for a in ai_alerts if a.get("type") not in ("analyst_upgrade", "insider_buy")]
                ai_alerts = _ceo + _oth + _ups + _rest
            if ai_alerts:
                print(f"[analyst_insider] triggered {len(ai_alerts)}", flush=True)
                _ai.mark_alerts_sent(ai_alerts)  # claim 在送出前 → 防併發重複
                gem = _ai.analyze_with_gemini(ai_alerts)
                ai_msg = notifier.fmt_analyst_insider_alerts(ai_alerts, gem)
                if ai_msg:
                    ok_a, info_a = notifier.send_message(
                        ai_msg, disable_preview=True, disable_notification=False,
                        category="analyst_insider",
                    )
                    print(f"[analyst_insider] sent ok={ok_a}", flush=True)
                    if not ok_a:
                        # 送失敗 / 被 daily cap 擋 → 回滾 claim, 讓下次能重試 (否則整天收不到)
                        try:
                            _ai.unmark_alerts_sent(ai_alerts)
                        except Exception:
                            pass
                else:
                    # fmt 回空 → 回滾 claim, 避免靜默吞掉
                    try:
                        _ai.unmark_alerts_sent(ai_alerts)
                    except Exception:
                        pass
        except Exception as _e:
            import traceback
            print(f"[analyst_insider] failed: {_e}", flush=True)
            traceback.print_exc()


    # === 💰 利率週期建議 (週一 us_open 推一次/週) ===
    if market == "us_open":
        try:
            from radar.core import clock as _clock
            if _clock.et_today().weekday() == 0:  # Monday only (美股 session 以美東日期判斷, #16)
                from radar.analysis import rate_cycle_advisor as _rc
                cyc = _rc.detect_cycle()
                if cyc.get("cycle") != "unknown":
                    advice = _rc.get_sector_advice(cyc["cycle"])
                    # 加 Gemini 解讀看好族群
                    try:
                        gem = _rc.analyze_outperform_with_gemini(cyc["cycle"], advice)
                        if gem: advice["gemini_analysis"] = gem
                    except Exception:
                        pass
                    rc_msg = notifier.fmt_rate_cycle_advice(cyc, advice)
                    if rc_msg:
                        ok_rc, info_rc = notifier.send_message(
                            rc_msg, disable_preview=True, disable_notification=False
                        )
                        print(f"[rate_cycle] sent ok={ok_rc}", flush=True)
        except Exception as _e:
            import traceback
            print(f"[rate_cycle] failed: {_e}", flush=True)
            traceback.print_exc()


    # === 🎯 美股走勢預測 (真正盤前: 跟 us_buy_picks 同時, 開盤前 ~1hr) ===
    # 原本掛在 us_open (開盤+30min) → 預測卻在開盤後才推, 名實不符。改掛 us_buy_picks,
    # 該 slot 已改為跟美股夏冬令連動、固定落在開盤前約 1 小時, 名副其實的盤前預測。
    if market == "us_buy_picks":
        try:
            from radar.analysis import daily_outlook_advisor as _doa_us
            us_outlook = _doa_us.predict_us_outlook()
            us_ot_msg = _doa_us.format_outlook_for_tg(us_outlook)
            if us_ot_msg:
                ok_uo, _ = notifier.send_message(us_ot_msg, disable_preview=True)
                print(f"[us outlook] sent ok={ok_uo}", flush=True)
        except Exception as _ue:
            print(f"[us outlook] fail: {_ue}", flush=True)

    # === 🎲 投機股精選 (週三 us_open 推 1 次/週, 避免 cluttering) ===
    if market == "us_open":
        try:
            from radar.core import clock as _clock
            if _clock.et_today().weekday() == 2:  # Wednesday only (美東日期, #16)
                from radar.screeners import speculation_screener as _ss
                spec_picks = _ss.compute_speculation_picks(top_n=10, min_score=60) or []
                if spec_picks:
                    spec_msg = notifier.fmt_speculation_picks(spec_picks)
                    if spec_msg:
                        ok_sp, info_sp = notifier.send_message(
                            spec_msg, disable_preview=True, disable_notification=False
                        )
                        print(f"[speculation] sent ok={ok_sp}", flush=True)
        except Exception as _e:
            import traceback
            print(f"[speculation] failed: {_e}", flush=True)
            traceback.print_exc()

    # === 🌅 morning_action 整合 ===
    # 砍掉獨立推播 — 內容已被 tw_open / us_open 主訊息涵蓋:
    #   - 大盤開盤實況 → tw_open / us_open 都已包含
    #   - 強勢族群 → strong_sector_alert 已推
    #   - BUY picks → actionable_picks / us_actionable 已推
    # morning_action_alert 模組保留供 dashboard 內顯示用

    # === 🚀 美股盤整突破 (US session 內每次 monitor 都掃) ===
    if market in ("us_open", "us_mid", "monitor"):
        try:
            from radar.alerts import breakout_consolidation_alert as _bc
            bc_alerts = _bc.check_breakout_consolidation(top_n=5) or []
            # Bug fix: breakout_consolidation 之前是唯一沒接進 "intraday_strong_stock"
            # 跨模組去重命名空間的多方訊號模組 — 同一檔美股若同時滿足「20日盤整突破」
            # 和「大漲爆量」, 會被這裡跟 strong_stock/volume_breakout/chip_anomaly
            # 各自獨立推播一次, 講的其實是同一件事. 補上跟其他三個模組一致的去重。
            if bc_alerts:
                try:
                    from radar.core import alert_priority as _apbc
                    bc_alerts = _apbc.filter_dedup_picks(bc_alerts, "intraday_strong_stock", "up")
                except Exception:
                    pass
            if bc_alerts:
                print(f"[breakout] triggered {len(bc_alerts)}: "
                      + ", ".join(a.get("symbol", "") for a in bc_alerts),
                      flush=True)
                _bc.mark_alerts_sent(bc_alerts)  # claim 在送出前 → 防併發重複
                bc_msg = notifier.fmt_breakout_consolidation_alerts(bc_alerts)
                if bc_msg:
                    # Bug fix: 之前沒傳 category → 繞過 push_cap 每日共用上限, 補上。
                    ok_bc, info_bc = notifier.send_message(
                        bc_msg, disable_preview=True, disable_notification=False,
                        category="breakout_consolidation",
                    )
                    if ok_bc:
                        try:
                            _apbc.mark_picks_pushed(bc_alerts, "intraday_strong_stock", "up")
                        except Exception:
                            pass
                    if not ok_bc:
                        # 送失敗 / 被 daily cap 擋 → 回滾 claim, 讓下個 tick 重試
                        try:
                            _bc.unmark_alerts_sent(bc_alerts)
                        except Exception:
                            pass
                else:
                    try:
                        _bc.unmark_alerts_sent(bc_alerts)
                    except Exception:
                        pass
        except Exception as _e:
            import traceback
            print(f"[breakout] failed (non-fatal): {_e}", flush=True)



    # === 📊 台股盤後總結 (TPE 16:00) ===
    if market == "tw_post_market":
        try:
            from radar.alerts import tw_post_market_summary as _pms
            pms_msg = _pms.build_post_market_msg()
            if pms_msg:
                # 內容豐富 → 超過 TG 4096 就拆多封送 (以前直接截斷, Gemini 隔日策略整段被砍)
                _pms_parts = notifier._split_tg_msg(pms_msg)
                for _i, _pp in enumerate(_pms_parts, 1):
                    ok_pms, info_pms = notifier.send_message(
                        _pp, disable_preview=True,
                        disable_notification=(_i > 1),  # 只有第一封響鈴, 後續靜音
                    )
                    print(f"[tw_post_market] part {_i}/{len(_pms_parts)} sent ok={ok_pms} "
                          f"info={info_pms}", flush=True)
            else:
                print("[tw_post_market] 訊息為空 → 不送 (台股休市? 或資料全空)", flush=True)
        except Exception as _e:
            import traceback
            print(f"[tw_post_market] failed: {_e}", flush=True)
            traceback.print_exc()
        print("=== Post-market done ===")
        return 0

    # === 🏦 台股外資出貨嫌疑 (TPE 16:32, 等三大法人買賣超出齊才推) ===
    # 從 tw_close(15:03) 移出: 15:03 時今日三大法人還沒釋出, 只能拿到昨日的 5 日累計;
    # 16:32 三大法人已出齊 → 含今日外資動向, 名副其實。
    if market == "tw_foreign_chips":
        try:
            from radar.core import holiday_check as _hc
            if _hc.is_market_closed_today("TW"):
                print("[tw_foreign_chips] TW 今日休市, skip", flush=True)
                return 0
        except Exception as _hce:
            print(f"[tw_foreign_chips] holiday check fail (continue anyway): {_hce}", flush=True)
        try:
            from radar.analysis import closing_analyzer as _ca
            dumping = _ca.analyze_foreign_dumping(top_n=5, max_scan=80) or []
            fc_msg = notifier.fmt_foreign_dumping_alert(dumping)
            if fc_msg:
                ok_fc, info_fc = notifier.send_message(fc_msg, disable_preview=True)
                print(f"[tw_foreign_chips] sent {len(dumping)} 檔 ok={ok_fc} info={info_fc}", flush=True)
            else:
                print("[tw_foreign_chips] 今日無外資出貨嫌疑 → 不送", flush=True)
        except Exception as _e:
            import traceback
            print(f"[tw_foreign_chips] failed (non-fatal): {_e}", flush=True)
            traceback.print_exc()
        return 0

    # === 🎯 漲停前兆單獨觸發 (手動測試用; 正常走 tw_close 盤後那一段) ===
    if market == "limit_up_precursor":
        try:
            from radar.screeners import limit_up_precursor as _lup
            picks = _lup.scan_limit_up_precursor(top_n=8)
            print(f"[limit_up_precursor] 掃到 {len(picks)} 檔", flush=True)
            if not picks:
                print("[limit_up_precursor] 今日無符合標的 → 不送", flush=True)
                return 0
            msg = _lup.fmt_limit_up_precursor_msg(picks)
            if not msg:
                print("[limit_up_precursor] fmt 回傳空字串 → 不送", flush=True)
                return 0
            ok, info = notifier.send_message(msg, disable_preview=True)
            print(f"[limit_up_precursor] sent ok={ok} info={info}", flush=True)
            return 0 if ok else 2
        except Exception as _e:
            import traceback
            print(f"[limit_up_precursor] failed: {_e}", flush=True)
            traceback.print_exc()
            return 1

    # === 🌅 pre_market_morning 推播 (TPE 08:15 / 08:30) ===
    if market in ("pre_market_815", "pre_market_830"):
        try:
            from radar.alerts import pre_market_alert as _pm
            slot = "08:15" if market == "pre_market_815" else "08:30"
            pm_msg = _pm.build_pre_market_msg(slot)
            if pm_msg:
                ok_pm, info_pm = notifier.send_message(
                    pm_msg, disable_preview=True, disable_notification=False
                )
                print(f"[pre_market] {slot} sent ok={ok_pm} info={info_pm}", flush=True)
                # Bug fix: 原本送失敗不標記 → 後面 IPO 推播成功就讓 atexit claim 掉 slot,
                # 08:41 備援 cron 被擋, 盤前整天沒送到。
                if ok_pm:
                    _claim_main_now(market)
                else:
                    _main_push_failed(market, info_pm)
            else:
                # 之前這裡靜默不送、連原因都不印 → 「完全沒收到」卻查不到為什麼。
                print(f"[pre_market] {slot} 訊息為空 → 不送。可能原因: 台股休市判定 / "
                      f"美股+日韓資料全抓不到", flush=True)
                _main_push_failed(market, "訊息為空")
        except Exception as _e:
            import traceback
            print(f"[pre_market] failed: {_e}", flush=True)
            traceback.print_exc()
            _main_push_failed(market, str(_e))  # 否則後面 IPO 推播成功會讓 slot 被 claim, 備援被擋

        # === IPO 今日上市推播 (原本寫在 ~1000 行, 是死碼) ===
        # Bug fix: 原本這段放在下面 `if market == "pre_market_830":`, 但本區塊
        # 結尾的 `return 0` 是無條件的 → 那個 if 永遠到不了, 台股「今日有新股上市」
        # 的提醒從來沒推播過。搬到 return 之前。
        # (對照組: 週五 us_open 的「下週 IPO 預告」是可達的, 所以只有「今日上市」壞掉。)
        if market == "pre_market_830":
            try:
                from radar.alerts import ipo_calendar_alert as _ipo
                ipo_result = _ipo.check_and_push(mode="today")
                print(f"[ipo_today] check: {ipo_result}", flush=True)
            except Exception as _ipoe:
                print(f"[ipo_today] check failed (non-fatal): {_ipoe}", flush=True)

        print("=== Pre-market done ===")
        return 0

    # 台股主推是否已「優先送出」(tw_close 會在下面合併後立刻送, 不等 chip_div/holdings 慢工)
    _tw_main_sent = False

    if market in ("tw_open", "tw_mid"):
        label = "開盤後 30 分鐘 (09:30)" if market == "tw_open" else "中盤更新 (11:00)"
        print(f"Running TW {label}...")

        # ===== 主動式 ETF 持股變動 (只在 tw_open 跑, 09:30 時 MoneyDJ 應已更新昨日資料) =====
        if market == "tw_open":
            try:
                from radar.alerts import active_etf_monitor
                etf_changes = active_etf_monitor.check_all_active_etfs()
                if etf_changes:
                    for diff in etf_changes:
                        etf_code = diff.get("etf_code", "?")
                        is_baseline = diff.get("is_baseline", False)
                        msg_etf = notifier.fmt_active_etf_change(diff)
                        if not msg_etf:
                            continue
                        if is_baseline:
                            print(f"[active_etf] sending baseline-init notification for {etf_code}", flush=True)
                        else:
                            print(
                                f"[active_etf] sending change alert for {etf_code}: "
                                f"+{len(diff.get('added', []))} -{len(diff.get('removed', []))} "
                                f"~{len(diff.get('changed', []))}",
                                flush=True,
                            )
                        # Hidden Bug #6 fix: 接 send_message 的 return tuple 並 log
                        ok_etf, info_etf = notifier.send_message(msg_etf)
                        print(f"[active_etf] TG result for {etf_code}: ok={ok_etf} info={info_etf}", flush=True)
                        # 推成功才把 last_data_date 推進去; 失敗就留著, 下一輪會重試。
                        if ok_etf:
                            if active_etf_monitor.commit_pending(diff):
                                print(f"[active_etf] {etf_code} state committed", flush=True)
                        else:
                            print(f"[active_etf] {etf_code} 推播失敗 → 不更新 state, "
                                  f"下次執行會重試這次的換股", flush=True)
                else:
                    print("[active_etf] no changes detected (data_date unchanged)", flush=True)
            except Exception as _e:
                import traceback
                print(f"[active_etf] check failed (non-fatal): {_e}", flush=True)
                traceback.print_exc()

        # 持倉停損預警 — 在主分析前先檢查, 跌破立刻另外推一封
        _push_stop_loss_breaches(market)

        # 3 條件性: TW mid (11:00) 只在「相對昨收有明顯變化」才推, 避免每天固定發 1 封
        # MED-B2 fix: 改用「今日 vs 昨收 |pct| ≥ 0.5%」(門檻較寬), 比較直觀
        # HIGH-B1 fix: 任何錯誤 → silent skip 不推, 避免推「沒變化通知」誤導
        if market == "tw_mid":
            should_skip_tw_mid = False
            try:
                from radar.data import data_sources as _ds
                # 抓今日 + 昨日 5m, 用收盤算 vs 昨收
                twii = _ds.fetch_yf_history("^TWII", period="2d", interval="5m")
                if twii is None or twii.empty:
                    print("[tw_mid] 無 TWII 數據, skip 不推", flush=True)
                    return 0
                # Bug fix: 原本是 `import pandas as _pd`, 但 main() 上面已經有
                # `import push_dedup as _pd` (:274), 兩者是同一個 local 名字 →
                # 這行會把它重新綁定成 pandas。atexit 的 _claim_if_actually_pushed()
                # 閉包讀的是同一個 cell, 在 process 結束時呼叫 _pd.force_claim() 會丟
                # AttributeError 被自己的 except 吞掉 → tw_mid 的 slot claim 從來沒寫進
                # slot_dedup → 300 分鐘去重窗對 tw_mid 完全失效, 備援 cron 會把「中盤更新」
                # 原封不動再推一次。改用不衝突的別名。
                import pandas as _pdlib
                date_col = "Datetime" if "Datetime" in twii.columns else twii.columns[0]
                twii = twii.copy()
                twii["_dt"] = _pdlib.to_datetime(twii[date_col], utc=True)
                twii["_d"] = twii["_dt"].dt.date
                today = twii["_d"].max()
                today_bars = twii[twii["_d"] == today].sort_values("_dt")
                prev_bars = twii[twii["_d"] < today].sort_values("_dt")
                if len(today_bars) < 3 or prev_bars.empty:
                    print("[tw_mid] today bars < 3 或無昨日 — skip 不推", flush=True)
                    return 0
                cur_p = float(today_bars["Close"].iloc[-1])
                prev_close = float(prev_bars["Close"].iloc[-1])
                if prev_close <= 0:
                    print("[tw_mid] prev_close 無效, skip", flush=True)
                    return 0
                pct_vs_prev = (cur_p / prev_close - 1) * 100
                if abs(pct_vs_prev) < 0.5:
                    print(
                        f"[tw_mid] TWII vs 昨收 {pct_vs_prev:+.2f}% (< ±0.5%), "
                        f"無明顯變化, 跳過推播",
                        flush=True,
                    )
                    return 0
                print(f"[tw_mid] TWII vs 昨收 {pct_vs_prev:+.2f}% (≥ ±0.5%), 推播", flush=True)
            except Exception as _e:
                # HIGH-B1 fix: 失敗時保守 skip, 不再 fallback 推
                print(f"[tw_mid] 變化檢測 raise {_e} — 保守 skip 不推", flush=True)
                return 0

        try:
            data = market_open_picks.get_tw_open_picks()
        except Exception as e:
            print(f"get_tw_open_picks fatal failure: {e}", flush=True)
            err_msg = (
                f"<b>台股 {label} 推播失敗</b>\n\n"
                f"原因: <code>{type(e).__name__}: {str(e)[:200]}</code>\n\n"
                f"建議檢查:\n"
                f"  • FinMind Token 是否有效 (常見: 過期/重新生成)\n"
                f"  • GitHub Actions log 看詳細 stack trace"
            )
            _RUN_FLAGS["main_push_failed"] = True
            try:
                notifier.send_message(err_msg, count_as_push=False)
            except Exception:
                pass
            return 1
        if data.get("error"):
            print(f"data error: {data['error']}")
        else:
            print(f"Got {len(data.get('picks', []))} themes with picks")
            print(f"Prediction: {data.get('prediction', {}).get('pattern', 'N/A')}")
        ai_text = ""
        if ai_analyzer.gemini_available():
            print("Calling Gemini...")
            try:
                ok, ai_text = ai_analyzer.analyze_open_picks("TW", _summarize_tw_for_ai(data))
                if not ok:
                    print(f"AI failed: {ai_text}")
                    ai_text = ""
                else:
                    print(f"Gemini returned {len(ai_text)} chars")
            except Exception as e:
                print(f"Gemini exception: {e}")
                ai_text = ""
        else:
            print("Gemini not available - skipping AI section")
        # 包 try: formatter 若在 FinMind 降級資料上炸, 不該讓整個 run exit 1 (下方 807 送出區已能處理空 msg)
        try:
            # BUG FIX (稽核發現): 同 us_open — fmt_tw_open_picks 的國際訊號區塊原本會
            # 在格式化當下自己序列現抓 7 次外部連線, 這裡改成有界時間 (5 秒) 平行預抓,
            # 抓不完就跳過, 避免拖累「開盤 30 分」主推的準時送出。
            try:
                from radar.data import news_sources as _ns
                data["external_signals"] = _ns.fetch_external_signals_bounded(timeout_sec=5.0)
            except Exception as _ext_e:
                print(f"[{market}] external_signals 預抓失敗 (non-fatal, 主推照常送出): {_ext_e}", flush=True)
            data = push_seen.trim_session(data, market)
            msg = notifier.fmt_tw_open_picks(data, ai_text=ai_text)
            # 中盤版本標題改一下 (時間戳由 fmt 動態帶入, 這裡只換描述詞)
            if market == "tw_mid":
                msg = msg.replace("台股開盤 · 資金流向", "台股中盤更新 · 資金流向")
        except Exception as _fe:
            print(f"[{market}] fmt_tw_open_picks 失敗 (non-fatal), 不送主分析: {_fe}", flush=True)
            msg = ""
    elif market == "tw_close":
        print("Running TW market close analysis (15:00)...")
        # 收盤後第一個能判斷台股 KD/MACD/均線交叉的時點 (monitor 最後一班 13:08 TPE 還在盤中)
        _run_watchlist_triggers("tw_close")
        _push_stop_loss_breaches("tw_close")  # 13:05 之後才跌破的
        try:
            data = market_open_picks.get_tw_close_analysis()
        except Exception as e:
            print(f"get_tw_close_analysis fatal failure: {e}", flush=True)
            err_msg = (
                f"<b>台股盤後分析推播失敗</b>\n\n"
                f"原因: <code>{type(e).__name__}: {str(e)[:200]}</code>"
            )
            _RUN_FLAGS["main_push_failed"] = True
            try:
                notifier.send_message(err_msg, count_as_push=False)
            except Exception:
                pass
            return 1
        if data.get("ai_text"):
            print(f"Gemini reasoning: {len(data['ai_text'])} chars")
        try:
            msg = notifier.fmt_tw_close_analysis(data)
        except Exception as _fe:
            print(f"[tw_close] fmt_tw_close_analysis 失敗 (non-fatal), 不送主分析: {_fe}", flush=True)
            msg = ""

        # === 合併 16:00「今日總結 + 隔日策略」進這封 15:00 盤後 (用戶要求 15:00+16:00 整合成一個) ===
        # 兩者資料 15:00 都已就緒 (加權/日韓已收盤); 過長會由 send_message 自動分段, 不截斷。
        try:
            from radar.alerts import tw_post_market_summary as _pms
            _pm_msg = _pms.build_post_market_msg(main=data if msg else None)
            if _pm_msg:
                msg = (msg + "\n\n━━━━━━━━━━━━━━━━━\n\n" + _pm_msg) if msg else _pm_msg
        except Exception as _pme:
            print(f"[tw_close] 併入今日總結 (non-fatal) 失敗: {_pme}", flush=True)

        # 主推優先送出 — 不等下面 chip_div (掃 80 檔) / holdings 慢工, 也確保 timeout 內先送出。
        if msg:
            ok_c, info_c = notifier.send_message(msg, disable_preview=True)
            print(f"[tw_close] 盤後總結(合併)優先送出: ok={ok_c} {info_c}", flush=True)
            # Bug fix: 原本不管成敗都設 True → 送失敗時下面不會重試, 也不會標記失敗,
            # 後續其他推播成功就讓 slot 被 claim, 15:19 備援被擋。失敗時留給下面再送一次。
            _tw_main_sent = bool(ok_c)
            if ok_c:
                _claim_main_now(market)
                from radar.alerts import tw_post_market_summary as _pms_sent
                push_seen.mark("risk_warn", [push_seen.warn_key(w) for w in _pms_sent.LAST_RISK_WARNINGS],
                               replace=True)

        # === 🎯 漲停前兆 / 潛伏吸籌 — 盤後推一封 (2026-08 新增: 原本只在 dashboard) ===
        # 為什麼放 15:00 盤後: 這個篩選器吃「今天完整的日線 + 籌碼」, 盤中資料還沒收完,
        # 掃出來的收斂/量價背離判斷會失真。盤後掃 → 隔天開盤才布局, 時間也對得上。
        # 為什麼不套 push_cap 的 category: 這是使用者指名要的主推, 不該跟次要 alert
        # 搶那 6 封的每日額度而被默默擋掉 (擋掉時只有 log, 你在 TG 端完全看不出來)。
        try:
            from radar.screeners import limit_up_precursor as _lup
            _lup_picks = _lup.scan_limit_up_precursor(top_n=8)
            if _lup_picks:
                _lup_msg = _lup.fmt_limit_up_precursor_msg(_lup_picks)
                if _lup_msg:
                    ok_lup, info_lup = notifier.send_message(_lup_msg, disable_preview=True)
                    print(f"[limit_up_precursor] {len(_lup_picks)} 檔 sent ok={ok_lup} {info_lup}",
                          flush=True)
                else:
                    print("[limit_up_precursor] fmt 回傳空字串 → 不送", flush=True)
            else:
                # 一定要印原因 — 「今天沒訊號」跟「掃描壞掉」在 TG 端看起來一模一樣 (都是沒收到)。
                print("[limit_up_precursor] 今日無符合標的 (收斂+量價背離+未大漲) → 不送", flush=True)
        except Exception as _lupe:
            import traceback
            print(f"[limit_up_precursor] failed (non-fatal): {_lupe}", flush=True)
            traceback.print_exc()

        # 盤後籌碼-價量 12 模式分析 — 額外推一封 (極強看好/警示/看壞 標的)
        try:
            from radar.analysis import chip_price_divergence as _cpd
            # 從 upside_screener top picks + 用戶 watchlist 一起分析
            cpd_stocks = []
            try:
                from radar.screeners import upside_screener as _us
                up_result = _us.run_upside_screen(market="all", max_stocks=80, use_cache=True)
                cpd_stocks = [p.get("stock_id") for p in (up_result.get("all") or [])[:20]
                              if p.get("stock_id")]
            except Exception as _e:
                print(f"  cpd: upside_screener fetch failed: {_e}", flush=True)
            try:
                from radar.core import watchlist_store as _ws
                # Bug fix (2026-09-07): load_watchlist() 回 dict 陣列, 這裡 list(dict.fromkeys(
                # list_of_str + list_of_dict)) 會 TypeError: unhashable type: 'dict',
                # 被下面沒有 log 的 except 吞掉 -> 自選股從來沒進過盤後籌碼-價量分析。
                # 8/29 那輪改了 8 個呼叫點, 漏了這一個。
                wl = _ws.load_watchlist_ids("TW")
                cpd_stocks = list(dict.fromkeys(cpd_stocks + wl))
            except Exception as _wle:
                print(f"  cpd: watchlist merge failed: {_wle}", flush=True)
            if cpd_stocks:
                print(f"  Running chip-price divergence on {len(cpd_stocks)} stocks", flush=True)
                cpd_results = _cpd.analyze_batch(cpd_stocks)
                cpd_msg = _cpd.fmt_summary_tg(cpd_results, only_strong=True)
                if cpd_msg and len(cpd_msg) > 80:  # 有實質內容才推
                    print(f"  Sending chip-price divergence ({len(cpd_msg)} chars)", flush=True)
                    ok_cpd, _ = notifier.send_message(cpd_msg)
                    if ok_cpd:  # 隔天晨報不再列同一檔同一個模式
                        push_seen.mark("chip_pattern", _cpd.summary_keys(cpd_results), replace=True)
        except Exception as _e:
            print(f"  chip_price_divergence section failed: {_e}", flush=True)

        # 持倉日報 — 額外推一封
        try:
            from radar.analysis import holdings_analyzer
            from radar.alerts import holdings_tracker

            # 先驗證舊預測 (隔日已收盤 → 對昨天的預測算對錯)
            try:
                n_validated = holdings_tracker.evaluate_pending_predictions()
                if n_validated:
                    print(f"驗證 {n_validated} 筆舊預測", flush=True)
            except Exception as _e:
                print(f"  evaluate_pending_predictions failed: {_e}", flush=True)

            # 跑今日分析
            holdings_results = holdings_analyzer.analyze_all_holdings()
            if holdings_results:
                # 紀錄預測 + 同步停損
                try:
                    holdings_tracker.save_predictions(holdings_results)
                    holdings_tracker.update_stop_loss_state(holdings_results)
                except Exception as _e:
                    print(f"  save_predictions/update_stop_loss failed: {_e}", flush=True)

                holdings_msg = notifier.fmt_holdings_daily(holdings_results)
                # 附準確率 (有歷史資料才顯示)
                try:
                    acc = holdings_tracker.accuracy_summary(lookback_days=30)
                    acc_msg = notifier.fmt_holdings_accuracy(acc)
                    if acc_msg:
                        holdings_msg = holdings_msg.rstrip() + "\n\n" + acc_msg
                except Exception as _e:
                    print(f"  accuracy_summary failed: {_e}", flush=True)

                if holdings_msg:
                    print(f"Sending holdings daily report: {len(holdings_results)} stocks")
                    notifier.send_message(holdings_msg)
                else:
                    print("Holdings analysis empty, skip daily report")
            else:
                print("No holdings configured, skip daily report")
        except Exception as e:
            print(f"Holdings daily report failed (non-fatal): {e}", flush=True)

    # Bug fix (重大): tw_open/tw_mid/tw_close 組好主分析訊息 msg 卻「從未送出」, 而且這三個
    #   market 跑完都沒有 return → 一路 fall through 到結尾的 "Unknown market" → exit 2。
    #   結果台股開盤後30分 / 中盤更新 / 盤後分析三封主推播長期都沒送出還報錯。補上送出 + return。
    if market in ("tw_open", "tw_mid", "tw_close"):
        if _tw_main_sent:
            # tw_close 已在上面優先送出 (先送主推再跑 chip_div/holdings), 這裡不重送。
            print(f"[{market}] 主分析已優先送出, 略過重送", flush=True)
        elif msg:
            ok_tw, info_tw = notifier.send_message(msg, disable_preview=True)
            print(f"[{market}] 主分析 TG send: ok={ok_tw} {info_tw}", flush=True)
            if ok_tw:
                if market != "tw_close":
                    push_seen.remember_session(data, market, msg)
                _claim_main_now(market)
            else:
                _main_push_failed(market, info_tw)
                return 2
        else:
            print(f"[{market}] 主分析訊息為空, 不送 (可能 FinMind 失效/無資料)", flush=True)
            _main_push_failed(market, "主分析訊息為空")
            return 2
        return 0

    # (「IPO 今日上市推播」已搬到上面 pre_market 區塊的 return 之前 — 放在這裡是死碼)

    # === IPO 下週預告 (週五 us_open 跑, 14:00 UTC = 22:00 TPE) ===
    # 用戶要的「週五晚 22:00 推下週上市」— 不加新 cron, 用 us_open + Friday 判斷
    if market == "us_open":
        try:
            import datetime as _dt
            if _dt.datetime.utcnow().weekday() == 4:  # 週五
                from radar.alerts import ipo_calendar_alert as _ipo
                # 週五推台股下週 IPO
                ipo_result = _ipo.check_and_push(mode="next_week", market="TW")
                print(f"[ipo_tw_next_week] friday preview: {ipo_result}", flush=True)
        except Exception as _ipoe:
            print(f"[ipo_next_week] check failed (non-fatal): {_ipoe}", flush=True)

    # 手動觸發 ipo_weekly (workflow_dispatch) — 推台股下週預告 (跟週五自動一致)
    if market == "ipo_weekly":
        try:
            from radar.alerts import ipo_calendar_alert as _ipo
            ipo_result = _ipo.check_and_push(mode="next_week", market="TW")
            print(f"[ipo_tw_next_week] manual push: {ipo_result}", flush=True)
        except Exception as _ipoe:
            print(f"[ipo_tw_next_week] manual failed: {_ipoe}", flush=True)
        return 0

    # 早安推播 (UTC 23:30 = TPE 07:30 隔日) — 摘要昨夜美股 + 昨夜推播
    if market == "morning_recap":
        try:
            from radar.alerts import morning_recap_alert as _mr
            r = _mr.check_and_push()
            print(f"[morning_recap] result: {r}", flush=True)
        except Exception as _mre:
            print(f"[morning_recap] failed: {_mre}", flush=True)
        return 0

    # 美股新興突破掃描 (平日 19:00 TPE = 11:00 UTC) — 池外廣掃, 獨立於核心 Top10
    if market == "us_emerging":
        print("Running US emerging breakout scan (19:00 TPE)...")
        try:
            from radar.screeners import us_screener as _uss
            data = _uss.run_emerging_breakout(top_n=10)
            print(f"[us_emerging] scanned {data.get('scanned', 0)} / "
                  f"universe {data.get('universe_size', 0)}", flush=True)
            msg = notifier.fmt_emerging_breakout(data)
            if msg:
                ok_eb, info_eb = notifier.send_message(msg, disable_preview=True)
                print(f"[us_emerging] TG send: ok={ok_eb} {info_eb}", flush=True)
            else:
                print("[us_emerging] empty msg, skip send", flush=True)
        except Exception as e:
            import traceback
            print(f"[us_emerging] failed: {e}", flush=True)
            traceback.print_exc()
            return 1
        return 0

    # 美股盤前 BUY Top 5 (跟美股夏冬令連動, NYSE 開盤前 ~1hr; EDT 20:32 / EST 21:32 台北)
    # 只推 entry_label=BUY + score≥70 的; 沒符合就明確說「無高品質 BUY」
    if market == "us_buy_picks":
        # BUG #2 fix: 美股假日 (7/4, Thanksgiving, Christmas) 跳過, 避免推過時資料
        try:
            from radar.core import holiday_check as _hc
            if _hc.is_market_closed_today("US"):
                print("[us_buy_picks] US market closed today, skip", flush=True)
                return 0
        except Exception as _hce:
            print(f"[us_buy_picks] holiday check fail (continue anyway): {_hce}", flush=True)
        try:
            from radar.screeners import us_actionable as _ua
            import html as _html
            picks = _ua.compute_us_actionable_picks(top_n=10) or []
            # Bug fix: 原本 `entry_score is None or ... >= 70` 讓「沒有分數」的股票
            # 直接視為通過 ≥70 高品質門檻 (而非被排除), 可能把系統根本評不出分數的
            # 股票當「高品質 BUY」推播出去。改成沒有分數就排除, 只有真的評出
            # ≥70 分才算高品質。
            buy_picks = [
                p for p in picks
                if p.get("symbol")
                and p.get("entry_label") == "BUY"
                and p.get("entry_score") is not None
                and float(p.get("entry_score")) >= 70
            ][:5]

            def _esc(s):
                return _html.escape(str(s) if s is not None else "", quote=False)

            lines = ["🇺🇸 <b>美股盤前 BUY Top 5</b> (NYSE 開盤前 ~1hr)"]
            lines.append("━━━━━━━━━━━━━━━━━")
            if not buy_picks:
                lines.append("🎯 <i>今日無高品質 BUY (entry_label=BUY + 分數 ≥70), 觀望為主</i>")
            else:
                for i, p in enumerate(buy_picks, 1):
                    sym = _esc(p.get("symbol", ""))
                    name = _esc(p.get("name", "") or p.get("company", ""))
                    sector = _esc(p.get("sector", "—"))
                    cur = p.get("current") or p.get("price")
                    el = p.get("entry_low")
                    eh = p.get("entry_high")
                    tgt = p.get("target") or p.get("target_mid")
                    stop = p.get("stop")
                    score = p.get("entry_score")
                    head = f"<b>{i}. {sym} {name}</b> [{sector}]"
                    if score is not None:
                        head += f" · 入場分 {float(score):.0f}"
                    lines.append(head)
                    # Bug fix (2026-08): entry_low/entry_high 跟 TW 版 actionable_picks.py
                    # 同一個問題 — 都是 atr_based_levels() 算的「現價 ± 0.3 ATR」, 永遠貼著
                    # 現價, 隱含「現在就可以買」。entry_timing 是另一套獨立邏輯 (5MA/前高/
                    # Fib), 常判斷「等回測/等突破」。這裡原本只顯示 entry_low~entry_high、
                    # 完全沒用到已經算好的 entry_timing_label, 等於白算 + 有跟 TW 版一樣的
                    # 潛在矛盾風險。只有 buy_now (或沒有 entry_timing 資料) 時才顯示貼著
                    # 現價的進場區間, 其餘模式改顯示 entry_timing_label。
                    timing_mode = (p.get("entry_timing") or {}).get("mode")
                    if timing_mode and timing_mode != "buy_now":
                        if cur is not None:
                            lines.append(f"   現價 ${cur} (進場時機見下)")
                    elif cur is not None and el and eh:
                        lines.append(f"   現價 ${cur} · 進場 ${el}~${eh}")
                    if tgt:
                        lines.append(f"   目標 ${tgt} · 停損 ${_esc(stop or '—')}")
                    if p.get("win_prob"):
                        lines.append(f"   勝率 {_esc(p['win_prob'])} · 持有 {_esc(p.get('hold_period','—'))}")
                    if p.get("entry_timing_label"):
                        lines.append(f"   {p['entry_timing_label']}")
            msg = "\n".join(lines)
            ok_ub, info_ub = notifier.send_message(msg)
            print(f"[us_buy_picks] sent {len(buy_picks)} BUY picks ok={ok_ub} {info_ub}", flush=True)
            # Bug fix: 原本忽略送出結果, 送失敗仍記帳 (晨報去驗收使用者根本沒收到的推薦) 且回 0。
            if not ok_ub:
                _main_push_failed(market, info_ub)
                return 2
            _claim_main_now(market)

            # === 帳本: 記下今晚推的美股 BUY, 明早晨報驗收「隔一個交易日有沒有漲」 ===
            # 這是 NYSE 開盤前 ~1hr 推的, current 是【前一個美股交易日】的收盤 →
            # price_is_last_close=True, 這樣「往後一個交易日」正好是今晚這一盤,
            # 明天早上 08:00 晨報就拿得到結果。
            if buy_picks:
                try:
                    from radar.core import pick_review as _pr
                    _n = _pr.record_picks(
                        "us_buy_picks", buy_picks, market="US",
                        source="美股盤前 BUY Top 5", price_is_last_close=True,
                        evaluate_after_days=1,
                    )
                    print(f"[us_buy_picks] 已記錄 {_n} 檔美股推薦待驗收", flush=True)
                except Exception as _re:
                    print(f"[us_buy_picks] record picks failed (non-fatal): {_re}", flush=True)
        except Exception as _ube:
            print(f"[us_buy_picks] failed (non-fatal): {_ube}", flush=True)
        return 0

    if market in ("us_open", "us_mid"):
        # 主分析已在 handler 最前面 _run_us_open_main() 優先送出; 這裡的次要 alert 跑完就結束。
        return 0

    elif market == "us_close":
        print("Running US market close analysis (+2h, 18:00 EDT)...")
        # 美股收盤後判斷交叉 (EST 季 monitor 最後一班 20:15 UTC 還沒收盤, 交叉原本只在週末才被檢查)
        _run_watchlist_triggers("us_close")
        _push_stop_loss_breaches("us_close")
        try:
            data = market_open_picks.get_us_close_analysis()
            if data.get("ai_text"):
                print(f"Gemini reasoning: {len(data['ai_text'])} chars")
            data = push_seen.trim_session(data, "us_close")
            msg = notifier.fmt_us_close_analysis(data)
            # BUG FIX (CRITICAL): 之前缺 send_message → us_close 不推
            if msg:
                ok_uc, info_uc = notifier.send_message(msg, disable_preview=True)
                print(f"[us_close] TG send: ok={ok_uc}, info={info_uc}")
                # Bug fix: 前面的自選股觸發推播成功會讓 SEND_OK_COUNT 增加 → 主推失敗時 atexit 仍會
                # claim us_close, 晚到的 cron 備援被擋。主推結果要明確標記。
                if ok_uc:
                    _claim_main_now(market)
                    return 0
                _main_push_failed(market, info_uc)
                return 2
            else:
                print("[us_close] empty msg, skip send")
                _main_push_failed(market, "主分析訊息為空")
                return 2
        except Exception as e:
            import traceback
            print(f"us_close fatal: {e}", flush=True)
            traceback.print_exc()
            _main_push_failed(market, str(e))
            return 1

    elif market == "weekend_recap":
        # 週末重點摘要 (Sat/Sun 22:00 TPE) — 比 holiday_news 早 30 min
        # 觸發後設 state flag, holiday_news 30 min 後若 flag 是今天就 skip (dedup)
        print("Running weekend recap (Sat/Sun 22:00 TPE)...")
        from radar.core import clock as _clock
        # #16: 台北日期。weekend_recap (14:02 UTC) 寫、holiday_news (14:32 UTC) 讀, 兩者同一基準
        today_str = _clock.tpe_today_str()
        try:
            from radar.core import watchlist_store as _ws_wk
            import datetime as _dt_wk
            _yday = (_clock.tpe_today() - _dt_wk.timedelta(days=1)).isoformat()
            _repeat = (_ws_wk.load_monitor_state() or {}).get("weekend_recap_last_fired") == _yday
            if _repeat:
                # 週六已推完整版, 週末沒有交易 → 週日只推新消息
                data = market_open_picks.get_holiday_news_summary(updates_only=True)
                msg = notifier.fmt_weekend_update(data)
            else:
                data = market_open_picks.get_weekend_recap_summary()
                msg = notifier.fmt_weekend_recap(data)
            print(f"[weekend_recap] {'週日更新版' if _repeat else '完整版'}: {len(data.get('news') or [])} 則新聞", flush=True)
            # BUG FIX (CRITICAL): 之前只 build 沒 send → 用戶完全收不到週末推播
            if msg:
                ok, info = notifier.send_message(msg)
                print(f"[weekend_recap] TG send: ok={ok}, info={info}")
                if not ok:
                    return 2
                _remember_holiday_news(data)
            else:
                print("[weekend_recap] 沒有新消息 → 不送")
            # 設 dedup flag — 讓 30 min 後的 holiday_news cron 知道週末摘要已推, 不要重複
            try:
                from radar.core import watchlist_store
                state = watchlist_store.load_monitor_state()
                state["weekend_recap_last_fired"] = today_str
                watchlist_store.save_monitor_state(state)
                print(f"[weekend_recap] dedup flag set: weekend_recap_last_fired={today_str}")
            except Exception as _e:
                print(f"[weekend_recap] flag set failed (non-fatal): {_e}")
            return 0
        except Exception as e:
            import traceback
            print(f"weekend_recap fatal: {e}", flush=True)
            traceback.print_exc()
            return 1

    elif market == "holiday_news":
        print("Running TW holiday news summary (22:30 台北)...")
        # I2-like dedup: 若今天 weekend_recap 已推, 跳過 holiday_news 避免雙推
        try:
            from radar.core import watchlist_store
            from radar.core import clock as _clock
            today_str = _clock.tpe_today_str()  # 與 weekend_recap 寫入端同基準 (#16)
            state = watchlist_store.load_monitor_state()
            last_recap = state.get("weekend_recap_last_fired")
            if last_recap == today_str:
                print(
                    f"[holiday_news] weekend_recap already fired today ({last_recap}), "
                    f"skip holiday_news 避免雙推"
                )
                return 0
        except Exception as _e:
            print(f"[holiday_news] dedup check failed (non-fatal, 繼續執行): {_e}")
        try:
            data = market_open_picks.get_holiday_news_summary()
            if data.get("ai_text"):
                print(f"Gemini reasoning: {len(data['ai_text'])} chars")
            print(f"Got {len(data.get('news', []))} news items")
            msg = notifier.fmt_holiday_news(data)
            # BUG FIX (CRITICAL): 之前 build 完沒 send → 假日新聞沒推
            if msg:
                ok, info = notifier.send_message(msg)
                print(f"[holiday_news] TG send: ok={ok}, info={info}")
                if ok:
                    _remember_holiday_news(data)
                return 0 if ok else 2
            else:
                print("[holiday_news] empty msg, skip send")
                return 0
        except Exception as e:
            import traceback
            print(f"holiday_news fatal: {e}", flush=True)
            traceback.print_exc()
            return 1

    elif market == "crypto_picks":
        print("[crypto_picks] 已停用 (用戶要求取消加密貨幣)")
        return 0

    elif market == "policy_watch":
        # 政策情境族群週報 (2027 民主黨國會 / 分裂政府): 族群籃子 20 日相對大盤強弱
        try:
            from radar.analysis import policy_regime as _prg
            rows = _prg.scan_policy_themes()
            if not any(r.get("us") or r.get("tw") for r in rows):
                print("[policy_watch] 抓不到任何族群報酬, 不推", flush=True)
                _RUN_FLAGS["main_push_failed"] = True
                return 0
            ok, info = notifier.send_message(_prg.fmt_policy_regime_tg(rows),
                                             disable_notification=True)
            print(f"[policy_watch] sent ok={ok} info={info}", flush=True)
            if not ok:
                _RUN_FLAGS["main_push_failed"] = True
            return 0 if ok else 2
        except Exception as _pe:
            print(f"[policy_watch] failed: {_pe}", flush=True)
            _RUN_FLAGS["main_push_failed"] = True
            return 2

    elif market == "heartbeat":
        # 系統健康日報: 探外部 API + 印 ETF 資料新鮮度
        # Bug fix #3: 順便跑 signal_tracker.evaluate_pending() — 累積真實勝率
        print("Running heartbeat health check...")
        try:
            from radar.core import signal_tracker as _st_eval
            n_validated = _st_eval.evaluate_pending()
            print(f"[signal_tracker] auto-evaluate validated {n_validated} signals", flush=True)
        except Exception as _se:
            print(f"[signal_tracker] auto-evaluate failed (non-fatal): {_se}", flush=True)
        try:
            from radar.core import heartbeat
            msg, all_healthy = heartbeat.build_heartbeat_message()
            print(f"Heartbeat message length: {len(msg)} chars / {len(msg.encode('utf-8'))} bytes")
            # BUG FIX (使用者要求精簡推播): 原本每天固定推送, 不管健不健康都送一封
            # 「系統健康日報」, 等於每天一封沒資訊價值的背景推播。改成跟 daily_selfcheck.py
            # 一樣: 全部健康只印 log 不推播, 有異常 (🟡/🔴) 才真的推播提醒。
            if all_healthy:
                print("[heartbeat] 全部健康, 只留 console log, 不推播", flush=True)
                # 健康也登記今日已跑 → 準時排程 + cron 備援不會各探一次 (各燒一次 Gemini)
                try:
                    from radar.core import push_dedup as _pd_hb
                    _pd_hb.claim_day("heartbeat")
                except Exception as _hbe2:
                    print(f"[heartbeat] claim_day fail (non-fatal): {_hbe2}", flush=True)
                return 0
            ok, info = notifier.send_message(msg)
            print(f"Heartbeat TG: ok={ok}, info={info}")
            return 0 if ok else 2
        except Exception as e:
            import traceback
            print(f"Heartbeat check failed: {e}", flush=True)
            traceback.print_exc()
            return 1

    elif market == "monitor":
        # 盤中監控: 自選股 / 大盤點數 / 加密貨幣
        print("Running monitor mode (intraday alerts)...")


        try:
            from radar.alerts import index_alerts as _ia_pre
            import datetime as _dt
            now_utc = _dt.datetime.now(_dt.timezone.utc)
            cur_hour = now_utc.hour
            in_any_session = any(
                _ia_pre._is_market_in_session(c) for c in ["TW", "JP", "KR", "US"]
            )
            _is_weekend = now_utc.weekday() >= 5
            if not in_any_session and not _is_weekend:
                print(
                    f"Monitor mode: 無 market session "
                    f"(UTC hour={cur_hour}). Early-exit 省 ~30s API. "
                    f"in_session: TW={_ia_pre._is_market_in_session('TW')}, "
                    f"JP={_ia_pre._is_market_in_session('JP')}, "
                    f"KR={_ia_pre._is_market_in_session('KR')}, "
                    f"US={_ia_pre._is_market_in_session('US')}"
                )
                return 0
        except Exception as _e:
            print(f"Session pre-check failed (non-fatal, 繼續執行): {_e}", flush=True)

        # I1 fix: 開啟 batched state I/O — monitor mode 內所有 check 共用 cache,
        # context 結束時一次 flush 到 GSheet. 從每 tick ~12 個 GSheet API call
        # 降到 2 個 (1 read + 1 write). atexit 註冊保險, 確保即使中途 return/exception
        # 也會 close + flush.
        from radar.core import watchlist_store as _ws_batch
        import atexit as _atexit
        _ws_batch.open_batched_state()
        _atexit.register(_ws_batch.close_batched_state)

        # ===== Phase 1: 三個 index-class 警報合併成一封 TG =====
        # 為什麼: 之前 crash / reversal / bucket-alert 各自 send TG, 美股開盤 1 hr 內
        #         同 symbol 可能觸發 3-5 封. 合併後同 symbol 在「一封」訊息裡顯示所有觸發類型,
        #         大幅減少 TG noise.
        # 順序: crash 先 (state 更新給 reversal dedup 用), 再 reversal, 再 bucket
        crash_data = None
        crash_ai_text = ""
        reversal_alerts = []
        bucket_alerts = []
        # Bug fix: 三個 check_* 在「回傳前」就把 last_alert_at / alerts_today / weak_alerted 等存檔,
        # 送出結果原本只印出來 → TG 失敗時: 系統性大跌 60 分不再推且吃掉每日 5 次額度、反轉要再多
        # 0.5pp 才會再觸發、開盤即弱整天不再推。先記原值, 送失敗就回滾。
        _intraday_snap = _snapshot_state_keys(_INTRADAY_CLAIM_KEYS)

        try:
            from radar.alerts import index_alerts as _ia
            crash_data = _ia.check_systemic_crash()
            if crash_data:
                print(
                    f"[systemic crash] triggered: {len(crash_data['triggers'])} 檔, "
                    f"今日第 {crash_data.get('alert_index', '?')}/{crash_data.get('max_per_day', '?')} 次",
                    flush=True,
                )
                # Gemini 動作建議 (只在 crash 觸發時跑)
                if ai_analyzer.gemini_available():
                    try:
                        ok, crash_ai_text = ai_analyzer.analyze_systemic_crash(crash_data)
                        if not ok:
                            print(f"[systemic crash] Gemini failed: {crash_ai_text}", flush=True)
                            crash_ai_text = ""
                    except Exception as _e:
                        print(f"[systemic crash] Gemini exception: {_e}", flush=True)
                        crash_ai_text = ""
        except Exception as _e:
            print(f"[systemic crash] check failed (non-fatal): {_e}", flush=True)

        try:
            from radar.alerts import index_alerts as _ia_rev
            reversal_alerts = _ia_rev.check_intraday_reversal() or []
            # B: 跨類去重 — 同 symbol 30min 內已推過 → skip
            try:
                from radar.core import alert_priority as _ap
                original_n = len(reversal_alerts)
                reversal_alerts = _filter_by_dir(reversal_alerts, "intraday_reversal", _reversal_dir)
                if original_n > len(reversal_alerts):
                    print(f"[intraday reversal] dedup 過濾 {original_n - len(reversal_alerts)}", flush=True)
            except Exception:
                pass
            if reversal_alerts:
                print(
                    f"[intraday reversal] triggered {len(reversal_alerts)}: "
                    + ", ".join(
                        f"{a.get('symbol')}({a.get('type')})" for a in reversal_alerts
                    ),
                    flush=True,
                )
                # 跨類去重的「已推」標記改到合併訊息送達後才寫 (見下方 combined intraday)
        except Exception as _e:
            import traceback
            print(f"[intraday reversal] check failed (non-fatal): {_e}", flush=True)
            traceback.print_exc()

        # M3: 開盤即弱/即強警報 (跟 reversal 互補, 抓開盤後沒給機會的場景)
        weak_open_alerts = []
        try:
            from radar.alerts import index_alerts as _ia_wo
            weak_open_alerts = _ia_wo.check_weak_open_alerts() or []
            #         (reversal 訊息語境更完整, 含 severity/速度/同向股)
            if weak_open_alerts and reversal_alerts:
                rev_syms = {a.get("symbol") for a in reversal_alerts}
                before = len(weak_open_alerts)
                weak_open_alerts = [
                    a for a in weak_open_alerts if a.get("symbol") not in rev_syms
                ]
                if before != len(weak_open_alerts):
                    print(
                        f"[weak/strong open] suppressed {before - len(weak_open_alerts)} "
                        f"(同 sym reversal 已推)",
                        flush=True,
                    )
            # B: 跨類去重 — 同 symbol+方向 30min 內已推
            if weak_open_alerts:
                try:
                    from radar.core import alert_priority as _ap_wo
                    # weak_open 含 type=weak/strong, direction 對應 down/up
                    # Bug fix (2026-09-18): 產生端 (index_alerts.py:1231/1254) 寫的是
                    # "weak_open"/"strong_open", 這裡原本只比對 "weak"/"strong" →
                    # 兩個 subset 恆為空, 開盤即弱/即強一則都送不出去, 而且 index_alerts
                    # 已經把 weak_alerted 存檔, 當天額度直接燒掉。兩種名稱都接受。
                    weak_subset = [a for a in weak_open_alerts
                                   if a.get("type") in ("weak", "weak_open")]
                    strong_subset = [a for a in weak_open_alerts
                                     if a.get("type") in ("strong", "strong_open")]
                    weak_subset = _ap_wo.filter_dedup_picks(weak_subset, "weak_open", "down")
                    strong_subset = _ap_wo.filter_dedup_picks(strong_subset, "strong_open", "up")
                    weak_open_alerts = weak_subset + strong_subset
                except Exception:
                    pass
            if weak_open_alerts:
                print(
                    f"[weak/strong open] triggered {len(weak_open_alerts)}: "
                    + ", ".join(
                        f"{a.get('symbol')}({a.get('type')})" for a in weak_open_alerts
                    ),
                    flush=True,
                )
                # 「已推」標記改到合併訊息送達後才寫 (見下方 combined intraday)
        except Exception as _e:
            import traceback
            print(f"[weak/strong open] check failed (non-fatal): {_e}", flush=True)
            traceback.print_exc()

        # E: 砍 bucket index alerts — 用戶選關 (反轉+系統性+開盤即弱已 cover)
        # 不再呼叫 check_index_alerts(), 省每次 monitor tick 5 個指數的 yfinance fetch
        bucket_alerts = []

        if not crash_ai_text and (reversal_alerts or weak_open_alerts) and ai_analyzer.gemini_available():
            try:
                _okr, _rev_ai = ai_analyzer.analyze_reversal_alerts(reversal_alerts, weak_open_alerts)
                if _okr and _rev_ai:
                    crash_ai_text = _rev_ai  # 共用同一個 AI 欄位傳給合併格式化
                    print("[reversal] Gemini 快評已生成", flush=True)
                else:
                    print(f"[reversal] Gemini 無回應/失敗: {_rev_ai}", flush=True)
            except Exception as _re:
                print(f"[reversal] Gemini exception: {_re}", flush=True)

        try:
            if crash_data or reversal_alerts or weak_open_alerts:
                _combined_parts = notifier.fmt_combined_intraday_super(
                    crash_data=crash_data,
                    reversal_alerts=reversal_alerts,
                    bucket_alerts=bucket_alerts,
                    weak_open_alerts=weak_open_alerts,
                    crash_ai_text=crash_ai_text,
                )
                _any_ok = False
                for _cp in (_combined_parts or []):
                    if _cp:
                        _okc, _infoc = notifier.send_message(_cp, disable_preview=True)
                        print(f"[combined intraday] sent ok={_okc}: {_infoc}", flush=True)
                        _any_ok = _any_ok or bool(_okc)
                if _any_ok:
                    try:
                        if reversal_alerts:
                            _mark_by_dir(reversal_alerts, "intraday_reversal", _reversal_dir)
                        from radar.core import alert_priority as _ap_wo2
                        for a in weak_open_alerts:
                            d = "down" if a.get("type") in ("weak", "weak_open") else "up"
                            _ap_wo2.mark_picks_pushed([a], "weak_open" if d == "down" else "strong_open", d)
                    except Exception as _me:
                        print(f"[combined intraday] 跨類去重標記失敗 (non-fatal): {_me}", flush=True)
                else:
                    _restore_state_keys(_intraday_snap, "combined intraday")
        except Exception as _ce:
            import traceback
            print(f"[combined intraday] send failed (non-fatal): {_ce}", flush=True)
            traceback.print_exc()
            if crash_data or reversal_alerts or weak_open_alerts:
                _restore_state_keys(_intraday_snap, "combined intraday")


        ssa_result = None
        try:
            from radar.alerts import strong_stock_alert as _ssa
            ssa_result = _ssa.check_and_push_if_surge()
            if ssa_result:
                print(f"[strong stock alert] {ssa_result}", flush=True)
        except Exception as _e:
            print(f"[strong stock alert] check failed (non-fatal): {_e}", flush=True)


        # Bug fix: check_and_push_if_surge() 在「觸發但沒送出」時回的是 truthy dict
        # ({"sent": False, "reason": "dup"} / 送失敗 / 被 push_cap 擋), 不是 None。
        # 大盤大漲那天 09:30 推成功後, 當天每個 monitor tick 只要指數還在門檻上都會拿到
        # reason="dup" 的 truthy 值 → 這裡誤判成「本 tick 已推」→ 常態盤中強勢股整天不執行,
        # 偏偏那是最該推的強勢日, 而 log 看起來一切正常。改成只有真的送出才跳過。
        if ssa_result and ssa_result.get("sent"):
            print("[intraday strong] 本 tick 已推大盤大漲(含當下強勢股) → 跳過常態強勢股避免重複",
                  flush=True)
        else:
            def _strong_check():
                from radar.alerts import strong_stock_alert as _ssa2
                return _ssa2.check_and_push_intraday_strong()
            ssa2_result = _run_with_timeout(_strong_check, "intraday_strong", timeout_sec=60)
            if ssa2_result:
                print(f"[intraday strong] {ssa2_result}", flush=True)

        # === 新增: 常態 intraday 弱勢個股推播 (短空候選, 多空雙向; 帶 timeout) ===
        def _weak_check():
            from radar.screeners import short_candidates as _sc
            return _sc.check_and_push_intraday_weak()
        sc_result = _run_with_timeout(_weak_check, "intraday_weak", timeout_sec=60)
        if sc_result:
            print(f"[intraday weak] {sc_result}", flush=True)

        # === A: 台指期 / 微台專屬 alert (升貼水 + 法人 + 散戶反指標) ===
        def _tx_check():
            from radar.alerts import tx_futures_alert as _tx
            return _tx.check_and_push()
        tx_result = _run_with_timeout(_tx_check, "tx_futures", timeout_sec=60)
        if tx_result:
            print(f"[tx_futures] {tx_result}", flush=True)


        _run_watchlist_triggers("monitor")
        _push_stop_loss_breaches("monitor")

    
        holdings_intraday_alerts = []
        try:
            from radar.alerts import holdings_intraday_alert as _hi
            holdings_intraday_alerts = _hi.check_holdings_intraday_risk() or []
            if holdings_intraday_alerts:
                print(
                    f"[holdings intraday] triggered {len(holdings_intraday_alerts)}: "
                    + ", ".join(a.get("stock_id", "") for a in holdings_intraday_alerts),
                    flush=True,
                )
                _hi_msg = notifier.fmt_holdings_intraday_alerts(holdings_intraday_alerts)
                if _hi_msg:
                    _ok_hi, _info_hi = notifier.send_message(_hi_msg, disable_preview=True)
                    print(f"[holdings intraday] sent ok={_ok_hi}: {_info_hi}", flush=True)
                    if _ok_hi:
                        _hi.mark_alerts_sent(holdings_intraday_alerts)
                    else:
                        print("[holdings intraday] send 失敗 → 不標記已推, 下個 tick 會重試",
                              flush=True)
                else:
                    print("[holdings intraday] 格式化後訊息為空, 不送", flush=True)
        except Exception as _e:
            import traceback
            print(f"[holdings intraday] check failed (non-fatal): {_e}", flush=True)
            traceback.print_exc()

        news_event_alerts = []
        try:
            from radar.alerts import news_event_alert as _ne
            news_event_alerts = _ne.check_news_events() or []
            # Bug fix (2026-12-21): 原本先跑 Gemini 影響分析才在 send_message 被 push_cap 擋,
            # 擋下後 unmark 又清掉 last_batch_at → 每日上限滿了之後每 tick 都白燒一次 Gemini。
            # 同 trump_policy / analyst_insider: 上限已滿就不 claim、不跑 Gemini。
            try:
                from radar.core import push_cap as _pc_ne
                if news_event_alerts and not _pc_ne.would_allow("news_event"):
                    print("[news event] 今日推播上限已滿 → 不跑 Gemini、不 claim", flush=True)
                    news_event_alerts = []
            except Exception as _pce:
                print(f"[news event] push_cap 預檢失敗 (照常): {_pce}", flush=True)
            if news_event_alerts:
                print(
                    f"[news event] triggered {len(news_event_alerts)} 則: "
                    + ", ".join(a.get("symbol", "") for a in news_event_alerts),
                    flush=True,
                )
                # 防重複: 送出「之前」就先 claim (標記已推), 把併發/連跑兩 run 的競爭視窗從
                #         「Gemini+送出數秒」縮到毫秒; 送失敗再 unmark 回滾, 不會漏推。
                _ne_claimed = False
                try:
                    _ne.mark_alerts_sent(news_event_alerts)
                    _ne_claimed = True
                except Exception as _me:
                    print(f"[news event] pre-claim failed (continue): {_me}", flush=True)

                # C: 對 HIGH urgency 跑 Gemini 影響分析 (加進 message)
                try:
                    from radar.analysis import news_impact_analyzer as _nia
                    impact_block = _nia.analyze_news_impact(news_event_alerts)
                except Exception as _ie:
                    print(f"[news event] impact analyzer failed (skip): {_ie}", flush=True)
                    impact_block = ""


                _need_ai = any(a.get("urgency") in ("HIGH", "MED") for a in news_event_alerts)
                ne_msg = notifier.fmt_news_event_alerts(news_event_alerts,
                                                          impact_analysis=impact_block)
                # 缺 AI 分析時最多等 NEWS_AI_WAIT_MAX_MIN 分; Gemini 根本沒設定就不等。
                _ai_gave_up = False
                if _need_ai and not impact_block:
                    _waited = (float(_ne.NEWS_AI_WAIT_MAX_MIN) if not ai_analyzer.gemini_available()
                               else _ne.note_ai_wait(news_event_alerts))
                    if _waited >= _ne.NEWS_AI_WAIT_MAX_MIN:
                        _ai_gave_up = True
                        print(f"[news event] AI 分析已等 {_waited:.0f} 分仍失敗 → 不帶 AI 直接送", flush=True)
                        if ne_msg:
                            ne_msg += "\n\n<i>⚠️ AI 影響分析暫時無法取得 (Gemini 額度 / 服務異常), 先送原始新聞</i>"
                if _need_ai and not impact_block and not _ai_gave_up:
                    print("[news event] 急報/注意 缺 AI 分析 → 跳過送出 + 回滾 claim, 等下個 tick 補 AI 版",
                          flush=True)
                    if _ne_claimed:
                        try:
                            _ne.unmark_alerts_sent(news_event_alerts)
                        except Exception as _me:
                            print(f"[news event] unmark after skip failed: {_me}", flush=True)
                elif ne_msg:
                    # B: 響鈴控制
                    #  - 有 HIGH/MED urgency 響鈴
                    #  - 純 LOW 新聞 → 靜音
                    #  - 但持倉股 (tag=hold) 即使 LOW 也響鈴 (用戶在意)
                    has_urgent = any(
                        a.get("urgency") in ("HIGH", "MED") or a.get("tag") == "hold"
                        for a in news_event_alerts
                    )
                    ok_n, info_n = notifier.send_message(
                        ne_msg,
                        disable_preview=False,
                        disable_notification=(not has_urgent),
                        category="news_event",
                    )
                    print(f"[news event] TG result: ok={ok_n} info={info_n} urgent={has_urgent}",
                          flush=True)
                    if ok_n:
                        _ne.clear_ai_wait(news_event_alerts)
                        push_seen.mark("news_event", [push_seen.text_key(t) for t in
                                                      notifier.shown_news_titles(news_event_alerts)])
                    # 已在送出前 claim; 送失敗才回滾 (讓下次能重試), 成功則維持已標記.
                    if not ok_n and _ne_claimed:
                        try:
                            _ne.unmark_alerts_sent(news_event_alerts)
                            print(f"[news event] send failed → 回滾 claim", flush=True)
                        except Exception as _me:
                            print(f"[news event] unmark failed: {_me}", flush=True)
                elif _ne_claimed:
                    # fmt 回空 (無可顯示內容) 但已 claim → 回滾, 避免靜默吞掉這批事件.
                    try:
                        _ne.unmark_alerts_sent(news_event_alerts)
                    except Exception:
                        pass
        except Exception as _e:
            import traceback
            print(f"[news event] check/send failed (non-fatal): {_e}", flush=True)
            traceback.print_exc()

        # === P2-A: 量爆突破 (Tier 1 — 立即響鈴) ===
        try:
            from radar.alerts import volume_breakout_alert as _vb
            vb_alerts = _vb.check_volume_breakout() or []
            # 跨類去重: 濾掉本 tick 已被強勢股/大盤大漲等看多推播推過的同一檔 (共用去重命名空間)
            if vb_alerts:
                try:
                    from radar.core import alert_priority as _apx
                    _n0 = len(vb_alerts)
                    vb_alerts = _apx.filter_dedup_picks(vb_alerts, "intraday_strong_stock", "up")
                    if _n0 != len(vb_alerts):
                        print(f"[vol_breakout] 跨類去重濾掉 {_n0 - len(vb_alerts)} 檔 (已被看多推播推過)",
                              flush=True)
                except Exception:
                    pass
            if vb_alerts:
                print(f"[vol_breakout] triggered {len(vb_alerts)}: "
                      + ", ".join(a.get("symbol", "") for a in vb_alerts),
                      flush=True)
                _vb.mark_alerts_sent(vb_alerts)  # claim 在送出前 → 防併發重複
                vb_msg = notifier.fmt_volume_breakout_alerts(vb_alerts)
                if vb_msg:
                    ok_vb, info_vb = notifier.send_message(
                        vb_msg, disable_preview=False,
                        disable_notification=False,  # Tier 1 響鈴
                        category="volume_breakout",
                    )
                    if ok_vb:
                        print(f"[vol_breakout] sent ok", flush=True)
                        try:
                            from radar.core import alert_priority as _apx2
                            _apx2.mark_picks_pushed(vb_alerts, "intraday_strong_stock", "up")
                        except Exception:
                            pass
                    else:
                        # 送失敗 / 被 daily cap 擋 → 回滾 claim, 讓下個 tick 重試 (否則永不送出)
                        print(f"[vol_breakout] send fail: {info_vb} → 回滾 claim", flush=True)
                        try:
                            _vb.unmark_alerts_sent(vb_alerts)
                        except Exception as _ue:
                            print(f"[vol_breakout] unmark failed: {_ue}", flush=True)
                else:
                    # fmt 回空 → 回滾 claim, 避免靜默吞掉這批 alert
                    try:
                        _vb.unmark_alerts_sent(vb_alerts)
                    except Exception:
                        pass
        except Exception as _e:
            import traceback
            print(f"[vol_breakout] failed (non-fatal): {_e}", flush=True)
            traceback.print_exc()


        # === P2-B: chip anomaly (Tier 2) ===
        try:
            from radar.alerts import chip_anomaly_alert as _ca
            ca_alerts = _ca.check_chip_anomaly() or []
            # 跨類去重: 濾掉本 tick 已被強勢股/量爆突破等看多推播推過的同一檔
            if ca_alerts:
                try:
                    from radar.core import alert_priority as _apc
                    _nc0 = len(ca_alerts)
                    ca_alerts = _filter_by_dir(ca_alerts, "intraday_strong_stock", _chip_dir)
                    if _nc0 != len(ca_alerts):
                        print(f"[chip_anomaly] 跨類去重濾掉 {_nc0 - len(ca_alerts)} 檔 (已被看多推播推過)",
                              flush=True)
                except Exception:
                    pass
            if ca_alerts:
                print(f"[chip_anomaly] triggered {len(ca_alerts)}", flush=True)
                _ca.mark_alerts_sent(ca_alerts)  # claim 在送出前 → 防併發重複
                ca_msg = notifier.fmt_chip_anomaly_alerts(ca_alerts)
                if ca_msg:
                    ok_ca, info_ca = notifier.send_message(
                        ca_msg, disable_preview=False,
                        disable_notification=False,
                        category="chip_anomaly",
                    )
                    if ok_ca:
                        print("[chip_anomaly] sent ok", flush=True)
                        try:
                            from radar.core import alert_priority as _apc2
                            _mark_by_dir(ca_alerts, "intraday_strong_stock", _chip_dir)
                        except Exception:
                            pass
                    else:
                        # 送失敗 / 被 daily cap 擋 → 回滾 claim, 讓下個 tick 重試 (否則永不送出)
                        print(f"[chip_anomaly] send fail: {info_ca} → 回滾 claim", flush=True)
                        try:
                            _ca.unmark_alerts_sent(ca_alerts)
                        except Exception as _ue:
                            print(f"[chip_anomaly] unmark failed: {_ue}", flush=True)
                else:
                    # fmt 回空 → 回滾 claim, 避免靜默吞掉這批 alert
                    try:
                        _ca.unmark_alerts_sent(ca_alerts)
                    except Exception:
                        pass
        except Exception as _e:
            import traceback
            print(f"[chip_anomaly] failed (non-fatal): {_e}", flush=True)
            traceback.print_exc()

        return 0

    print(f"Unknown market: {market}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
