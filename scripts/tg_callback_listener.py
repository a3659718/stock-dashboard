"""Telegram 機器人常駐程式: 處理指令 (/q 2330 …) 與推播訊息上的按鈕。

在 GitHub Actions 由 .github/workflows/tg_bot.yml 常駐 (~5h45m 一輪, 開跑時先排好下一輪接力)。
指令內容在 radar/notify/tg_bot.py。

  python scripts/tg_callback_listener.py --run-minutes 345   # 常駐 (workflow 用)
  python scripts/tg_callback_listener.py                     # 本機常駐, Ctrl-C 結束
  python scripts/tg_callback_listener.py --once              # 處理目前累積的訊息就結束
  python scripts/tg_callback_listener.py --selftest          # 離線自測

安全: 只回應 TELEGRAM_CHAT_ID (以及 TG_ALLOWED_CHAT_IDS 逗號清單) 的聊天室, 其他人傳訊一律忽略。
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import html as _html
import json
import os
import sys
import time
import traceback

import requests

# 專案根目錄加進 path (讓 scripts/ 底下能 import 上層模組)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from radar.data import data_sources as ds  # noqa: E402
from radar.notify import tg_bot  # noqa: E402

API_BASE = "https://api.telegram.org/bot{token}/{method}"
STOP_PCT = 0.08  # 預設停損 = 現價 -8% (個股常用風控)
SELF_WORKFLOW = "tg_bot.yml"
STALE_MSG_SEC = 2 * 3600  # 機器人停機期間累積、超過 2 小時的舊訊息不回 (避免一次湧出一堆過期報價)

_OFFSET = 0  # getUpdates offset; Telegram 端會記住已確認的 update, 不需要另外存


# ---------------------------------------------------------------------------
# Bot API 薄封裝
# ---------------------------------------------------------------------------
def _token() -> str:
    return (ds._secret("TELEGRAM_BOT_TOKEN") or "").strip()


def _api(method: str, payload: dict, timeout: int = 35) -> dict:
    """呼叫 Bot API, 回傳 parsed json (失敗回 {})."""
    token = _token()
    if not token:
        return {}
    try:
        r = requests.post(API_BASE.format(token=token, method=method), data=payload, timeout=timeout)
        return r.json()
    except Exception as e:
        print(f"[tg_listener] _api {method} fail: {type(e).__name__}", flush=True)
        return {}


def _allowed_chats() -> set:
    ids = {str(ds._secret("TELEGRAM_CHAT_ID") or "").strip()}
    ids |= {x.strip() for x in str(ds._secret("TG_ALLOWED_CHAT_IDS") or "").split(",")}
    return {i for i in ids if i}


def _is_allowed(chat_id) -> bool:
    return str(chat_id) in _allowed_chats()


def _answer(callback_id: str, text: str = "", alert: bool = False) -> None:
    """回 answerCallbackQuery — 一定要呼叫, 否則用戶端轉圈直到逾時."""
    if not callback_id:
        return
    _api("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:200],
                                 "show_alert": bool(alert)}, timeout=15)


def _tidy(text: str) -> str:
    # 手機排版 (2026-12-12): 機器人回覆也走跟推播一樣的整理 (長行斷行、AI 的 Markdown 轉粗體 / 項目符號、& 跳脫)
    from radar.notify import mobile_layout
    return mobile_layout.tidy(text)


def _payload(chat_id, text: str, markup=None, tidy: bool = True) -> dict:
    # 不在這裡截斷: 截在 HTML 標籤中間會整封 400。各訊息的內容長度由 tg_bot 的格式化函式控制。
    if tidy:
        text = _tidy(text)
    p = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
         "disable_web_page_preview": True, "disable_notification": True}
    if markup:
        p["reply_markup"] = json.dumps(markup)
    return p


def _plain(text: str) -> str:
    """HTML 被 Telegram 拒收時的純文字版: 先整理 (Markdown 轉換、斷行) 再去標籤、還原 &amp;。
    結果不能再進 tidy —— 那會把 & 又跳脫成 &amp;, 在沒有 parse_mode 的訊息裡直接顯示出來。"""
    import re
    return _html.unescape(re.sub(r"</?[a-zA-Z][^>]*>", "", _tidy(text)))


def send(chat_id, text: str, markup=None):
    """送出訊息, 回 message_id (失敗回 None)。HTML 解析失敗時退回純文字。"""
    r = _api("sendMessage", _payload(chat_id, text, markup), timeout=20)
    if not r.get("ok") and "parse" in str(r.get("description", "")).lower():
        p = _payload(chat_id, _plain(text)[:4096], markup, tidy=False)
        p.pop("parse_mode")
        r = _api("sendMessage", p, timeout=20)
    if not r.get("ok"):
        print(f"[tg_listener] sendMessage fail: {str(r.get('description'))[:160]}", flush=True)
        return None
    return (r.get("result") or {}).get("message_id")


def edit(chat_id, message_id, text: str, markup=None) -> bool:
    p = _payload(chat_id, text, markup)
    p.pop("disable_notification")
    p["message_id"] = message_id
    r = _api("editMessageText", p, timeout=20)
    if r.get("ok") or "not modified" in str(r.get("description", "")):
        return True
    if "parse" in str(r.get("description", "")).lower():
        p["text"] = _plain(text)[:4096]
        p.pop("parse_mode")
        if _api("editMessageText", p, timeout=20).get("ok"):
            return True
    print(f"[tg_listener] editMessageText fail: {str(r.get('description'))[:160]}", flush=True)
    return False


def typing(chat_id) -> None:
    _api("sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=10)


def _reply(chat_id, text: str, markup=None) -> None:
    send(chat_id, text, markup)


def set_commands() -> None:
    """讓 Telegram 輸入框打 "/" 時跳出指令選單。"""
    cmds = [{"command": c, "description": d} for c, d in tg_bot.BOT_COMMANDS]
    r = _api("setMyCommands", {"commands": json.dumps(cmds, ensure_ascii=False)}, timeout=15)
    print(f"[tg_listener] setMyCommands ok={r.get('ok')}", flush=True)


# ---------------------------------------------------------------------------
# callback_data 解析
# ---------------------------------------------------------------------------
ACTIONS = ("wl", "ai", "sl", "qt", "ch", "nw", "dp")


def parse_callback(data: str):
    """'wl:TW:2330' -> ('wl','TW','2330'); 'wl:2330' -> ('wl','TW'/'US' 推斷,'2330').

    回 (action, market, sid) 或 None (格式不符).
    """
    if not data or ":" not in data:
        return None
    parts = data.split(":")
    action = parts[0].strip().lower()
    if action not in ACTIONS:
        return None
    if len(parts) >= 3:
        market = parts[1].strip().upper() or "TW"
        sid = parts[2].strip()
    else:
        sid = parts[1].strip()
        # 向後相容: 台股代號是純數字 (含 0050 這種), 否則當美股
        from radar.core import market_code as _mcode  # 6 碼 / 帶字母的台股 ETF 也要認成 TW
        market = _mcode.detect_market(sid)
    if not sid:
        return None
    if market not in ("TW", "US"):
        market = "TW"
    return action, market, sid


def _handle_wl(market: str, sid: str):
    try:
        from radar.core import watchlist_store
        name = tg_bot.tw_name(sid) if market == "TW" else ""
        ok = watchlist_store.add_to_watchlist(sid, name=name, market=market)
        if ok:
            return f"✅ {sid} 已加入自選", None
        return f"⚠️ {sid} 加入失敗 (自選已滿 15 檔, 或 Google Sheets 暫時連不上)", None
    except Exception as e:
        print(f"[tg_listener] wl {sid} err: {e}", flush=True)
        return "⚠️ 加自選失敗", None


def _latest_price(market: str, sid: str):
    """回最新收盤價 (float) 或 None — 失敗不 raise."""
    try:
        if market == "US":
            q = ds.fetch_yf_quote(sid) or {}
            return q.get("last")
        df = ds.fetch_tw_stock_daily_one(sid, days=10)
        if df is None or getattr(df, "empty", True):
            return None
        for col in ("close", "Close", "收盤價", "收盤"):
            if col in df.columns:
                return float(df[col].iloc[-1])
        return None
    except Exception as e:
        print(f"[tg_listener] price {sid} err: {e}", flush=True)
        return None


def _handle_sl(market: str, sid: str):
    price = _latest_price(market, sid)
    if not price:
        return "⚠️ 抓不到現價, 無法設停損", None
    stop = round(price * (1 - STOP_PCT), 2)
    # 寫進 holdings_tracker.check_stop_loss_breaches() 讀得到的位置 (monitor_state["holdings_tracker"]["stop_loss"])
    try:
        from radar.core import watchlist_store
        from radar.core import clock as _clock
        st = watchlist_store.load_monitor_state() or {}
        tracker = st.setdefault("holdings_tracker", {})
        sl_map = tracker.setdefault("stop_loss", {})
        _key = str(sid).upper()
        _prev = sl_map.get(_key) or {}
        sl_map[_key] = {
            # holdings_tracker 讀的欄位
            "stop_loss": stop,
            "name": _prev.get("name", ""),
            "set_date": _clock.tpe_today_str(),
            # 新停損一定低於現價, 不會馬上重推; 清掉去重章, 這樣同一天再跌破「新的」停損才會提醒
            "fired_date": "", "near_stop_fired_date": "",
            # 診斷欄位
            "market": market, "ref_price": price, "stop": stop, "pct": STOP_PCT,
            "ts": _clock.utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": "tg_button",
        }
        tracker["stop_loss"] = sl_map
        st["holdings_tracker"] = tracker
        watchlist_store.save_monitor_state(st, immediate=True)
    except Exception as e:
        print(f"[tg_listener] sl save {sid} err: {e}", flush=True)
        return "⚠️ 停損儲存失敗", None
    cur = ("$%.2f" % price) if market == "US" else ("%.2f 元" % price)
    stp = ("$%.2f" % stop) if market == "US" else ("%.2f 元" % stop)
    follow = (f"🛡️ <b>{sid}</b> 已設停損\n"
              f"參考現價 {cur} → 建議停損 <b>{stp}</b> (-{int(STOP_PCT*100)}%)\n"
              f"<i>※ 機械式 -{int(STOP_PCT*100)}% 風控建議, 實際請依個股波動與部位調整。</i>")
    return f"🛡️ {sid} 停損設於 {stp}", follow


# ---------------------------------------------------------------------------
# 指令與按鈕
# ---------------------------------------------------------------------------
def _name(market: str, sid: str) -> str:
    return tg_bot.display_name(market, sid)


def do_quote(chat_id, market: str, sid: str, name: str = "", message_id=None, force: bool = False) -> None:
    """查詢卡片: 先送「查詢中…」再原地更新成結果 (message_id 有給 = 直接更新那則)。"""
    head = tg_bot.title_line(market, sid, name)
    if message_id:
        edit(chat_id, message_id, f"{head}\n⏳ 重新整理中…")
    else:
        message_id = send(chat_id, f"{head}\n⏳ 查詢中… (約 5~10 秒)")
    typing(chat_id)
    d = tg_bot.get_data(market, sid, force=force)
    text = tg_bot.fmt_quote(market, sid, d)
    kb = tg_bot.quote_keyboard(market, sid) if (d.get("snap") or {}).get("current") is not None else None
    if not (message_id and edit(chat_id, message_id, text, kb)):
        message_id = send(chat_id, text, kb)
    if kb and message_id and not d.get("peers_done"):
        # 用獨立執行緒等, 不佔用處理訊息的 worker
        import threading
        threading.Thread(target=_safe, args=(_refresh_when_peers_done, (chat_id, message_id, market, sid)),
                         daemon=True).start()


PEERS_FOLLOWUP_SEC = 180


def _refresh_when_peers_done(args) -> None:
    """族群比較在背景算完後, 把同一張卡片原地更新 (評分會把族群算進去)。"""
    chat_id, message_id, market, sid = args
    deadline = time.time() + PEERS_FOLLOWUP_SEC
    while time.time() < deadline:
        d = tg_bot._CACHE.get((market, sid)) or {}
        if d.get("peers_done"):
            edit(chat_id, message_id, tg_bot.fmt_quote(market, sid, d), tg_bot.quote_keyboard(market, sid))
            return
        time.sleep(2)


def _slow(chat_id, market: str, sid: str, label: str, fn) -> None:
    """跑比較久的查詢: 先送「處理中」, 完成後原地換成結果。"""
    mid = send(chat_id, f"{tg_bot.title_line(market, sid, _name(market, sid))}\n⏳ {label}中…")
    typing(chat_id)
    try:
        text = fn()
    except Exception as e:
        print(f"[tg_listener] {label} {sid} crash: {e}\n{traceback.format_exc()}", flush=True)
        text = f"⚠️ {sid} {label}失敗, 請稍後再試"
    if not (mid and edit(chat_id, mid, text)):
        send(chat_id, text)


def run_action(chat_id, action: str, market: str, sid: str) -> None:
    name = _name(market, sid)
    if action == "ch":
        _slow(chat_id, market, sid, "籌碼查詢", lambda: tg_bot.fmt_chips(sid, name))
    elif action == "nw":
        _slow(chat_id, market, sid, "新聞查詢", lambda: tg_bot.fmt_news(market, sid, name))
    elif action == "dp":
        _slow(chat_id, market, sid, "深度分析", lambda: tg_bot.fmt_deep(market, sid, name))
    elif action == "ai":
        _slow(chat_id, market, sid, "AI 分析", lambda: tg_bot.fmt_ai(market, sid))


def _handle_closed(arg: str) -> str:
    """/closed — 颱風假等臨時停市 (行事曆不會有) 由用戶手動標記, holiday_check 會當休市。"""
    from radar.core import clock as _clock
    from radar.core import holiday_check as _hc
    day, closed = tg_bot.parse_closed_arg(arg, _clock.tpe_today())
    if not day:
        return "看不懂日期。用法: /closed (今天)、/closed 明天、/closed 2027-08-01、/closed 取消"
    if day < _clock.tpe_today_str():
        return "⚠️ 不能標記過去的日期"
    try:
        days = _hc.set_manual_closed("TW", day, closed)
    except Exception as e:
        print(f"[tg_listener] closed save err: {e}", flush=True)
        return "⚠️ 儲存失敗, 請稍後再試"
    lst = "、".join(days) if days else "無"
    if closed:
        return f"🌀 已標記 {day} 台股停市, 當天台股推播會跳過。\n目前標記: {lst}"
    if day == "all":
        return "✅ 已取消所有台股停市標記。"
    return f"✅ 已取消 {day} 的停市標記。\n目前標記: {lst}"


def handle_message(msg: dict) -> None:
    chat_id = ((msg.get("chat") or {}).get("id"))
    text = (msg.get("text") or "").strip()
    if not chat_id or not text:
        return
    if not _is_allowed(chat_id):
        print(f"[tg_listener] 忽略未授權聊天室的訊息 (chat {chat_id})", flush=True)
        return
    if time.time() - int(msg.get("date") or 0) > STALE_MSG_SEC:
        print("[tg_listener] 略過停機期間的舊訊息", flush=True)
        return
    parsed = tg_bot.parse_command(text)
    if not parsed:
        send(chat_id, "輸入股票代號或名稱就能查詢, 例如 <code>2330</code>、<code>NVDA</code>、"
                      "<code>台積電</code>。完整說明: /help")
        return
    cmd, arg = parsed
    if cmd == "help":
        send(chat_id, tg_bot.HELP_TEXT)
        return
    if cmd == "unknown":
        send(chat_id, f"沒有 /{tg_bot.esc(arg)} 這個指令。可用指令: /help")
        return
    if cmd == "wl":
        text, kb = tg_bot.fmt_watchlist()
        send(chat_id, text, kb)
        return
    if cmd == "closed":
        send(chat_id, _handle_closed(arg))
        return
    r = tg_bot.resolve(arg)
    if r.get("error"):
        send(chat_id, "⚠️ " + r["error"])
        return
    if r.get("candidates"):
        send(chat_id, f"「{tg_bot.esc(arg)}」對到好幾檔, 選一個:", tg_bot.candidates_keyboard(r["candidates"]))
        return
    market, sid, name = r["market"], r["sid"], r.get("name") or ""
    if cmd == "q":
        do_quote(chat_id, market, sid, name)
    elif cmd == "add":
        toast, _ = _handle_wl(market, sid)
        send(chat_id, toast)
    elif cmd == "del":
        from radar.core import watchlist_store
        ok = watchlist_store.remove_from_watchlist(sid)
        send(chat_id, f"🗑️ {sid} 已移出自選" if ok else f"⚠️ {sid} 移除失敗 (Google Sheets 暫時連不上), 請稍後再試")
    else:
        run_action(chat_id, {"chip": "ch", "news": "nw", "deep": "dp", "ai": "ai"}[cmd], market, sid)


def handle_callback(cq: dict) -> None:
    """處理單個 callback_query dict (來自 getUpdates)."""
    cid = cq.get("id")
    data = cq.get("data") or ""
    message = cq.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    if not _is_allowed(chat_id):
        _answer(cid, "⚠️ 沒有使用權限")
        return
    parsed = parse_callback(data)
    if not parsed:
        _answer(cid, "⚠️ 無法辨識的動作")
        return
    action, market, sid = parsed
    try:
        if action in ("wl", "sl"):
            toast, follow = (_handle_wl if action == "wl" else _handle_sl)(market, sid)
            _answer(cid, toast)
            if follow:
                send(chat_id, follow)
        elif action == "qt":
            _answer(cid, f"🔄 {sid} 更新中…")
            # 從報價卡按「更新」→ 原地更新; 從其他訊息 (自選清單 / 候選名單) 按 → 送新卡片
            rows = (message.get("reply_markup") or {}).get("inline_keyboard") or []
            from_card = any(str(b.get("callback_data", "")).startswith("dp:") for row in rows for b in row)
            do_quote(chat_id, market, sid, _name(market, sid),
                     message_id=message.get("message_id") if from_card else None, force=from_card)
        else:
            _answer(cid, "⏳ 處理中…")
            run_action(chat_id, action, market, sid)
    except Exception as e:
        print(f"[tg_listener] handler {action} {sid} crash: {e}\n{traceback.format_exc()}", flush=True)
        _answer(cid, "⚠️ 處理失敗")


# ---------------------------------------------------------------------------
# 主迴圈
# ---------------------------------------------------------------------------
_POOL = cf.ThreadPoolExecutor(max_workers=3)  # 慢的查詢 (族群 / AI) 不擋住其他訊息


def _safe(fn, arg) -> None:
    try:
        fn(arg)
    except Exception as e:
        print(f"[tg_listener] {fn.__name__} crash: {e}\n{traceback.format_exc()}", flush=True)


def drain_once(timeout: int = 0, pool: cf.Executor = None) -> int:
    """抓一批 updates 交給 pool 處理, 回傳數量。pool=None 時同步處理 (測試 / --once)。"""
    global _OFFSET
    resp = _api("getUpdates", {"offset": _OFFSET, "timeout": timeout,
                               "allowed_updates": '["message","callback_query"]'}, timeout=timeout + 20)
    if not resp or not resp.get("ok"):
        if resp.get("error_code") == 409:
            print("[tg_listener] 另一個程式正在讀取這個 bot (409 Conflict), 稍後重試", flush=True)
            time.sleep(10)
        return 0
    n = 0
    for up in resp.get("result") or []:
        _OFFSET = max(_OFFSET, int(up.get("update_id", 0)) + 1)
        for key, fn in (("message", handle_message), ("callback_query", handle_callback)):
            if up.get(key):
                n += 1
                if pool is None:
                    _safe(fn, up[key])
                else:
                    pool.submit(_safe, fn, up[key])
    return n


def _confirm_offset() -> None:
    """結束前確認已處理的 update, 下一輪不會重複處理。"""
    if _OFFSET:
        _api("getUpdates", {"offset": _OFFSET, "timeout": 0, "limit": 1}, timeout=20)


def _chain_next(run_minutes: int) -> None:
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not (repo and token):
        return
    from punctual_scheduler import dispatch
    ok, info = dispatch(repo, token, SELF_WORKFLOW, os.environ.get("GITHUB_REF_NAME") or "main",
                        {"reason": "chain"})
    print(f"[tg_listener] 排下一輪接力: ok={ok} {info}", flush=True)


def main_loop(run_minutes: int = 0, chain: bool = False) -> None:
    if not _token():
        print("[tg_listener] 缺 TELEGRAM_BOT_TOKEN, 結束。", flush=True)
        return
    if not _allowed_chats():
        print("[tg_listener] 缺 TELEGRAM_CHAT_ID (只回應這個聊天室), 結束。", flush=True)
        return
    if chain:
        _chain_next(run_minutes)
    set_commands()
    tg_bot.prewarm()
    deadline = time.time() + run_minutes * 60 if run_minutes else None
    print(f"[tg_listener] 啟動 long-poll" + (f", 本輪 {run_minutes} 分鐘" if run_minutes else " (Ctrl-C 結束)"),
          flush=True)
    backoff = 1
    try:
        while deadline is None or time.time() < deadline:
            try:
                left = (deadline - time.time()) if deadline else 30
                got = drain_once(timeout=int(max(1, min(30, left))), pool=_POOL)
                if got:
                    print(f"[tg_listener] 收到 {got} 個訊息 / 按鈕", flush=True)
                backoff = 1
            except Exception as e:
                print(f"[tg_listener] loop err: {e}; {backoff}s 後重試", flush=True)
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)
    except KeyboardInterrupt:
        print("\n[tg_listener] 收到中斷", flush=True)
    _confirm_offset()
    _POOL.shutdown(wait=True)
    print("[tg_listener] 本輪結束", flush=True)


# ---------------------------------------------------------------------------
# 乾跑自測 (不碰網路) — 驗證 parse + dispatch 結構
# ---------------------------------------------------------------------------
def _selftest() -> int:
    cases = {
        "wl:TW:2330": ("wl", "TW", "2330"),
        "ai:US:AAPL": ("ai", "US", "AAPL"),
        "sl:TW:0050": ("sl", "TW", "0050"),
        "qt:US:NVDA": ("qt", "US", "NVDA"),
        "wl:2330":    ("wl", "TW", "2330"),   # 舊格式, 純數字 → TW
        "ai:AAPL":    ("ai", "US", "AAPL"),   # 舊格式, 非數字 → US
        "tv:2330":    None,                    # url action 不該被當 callback
        "garbage":    None,
        "":           None,
    }
    fails = 0
    for data, expect in cases.items():
        got = parse_callback(data)
        ok = got == expect
        print(f"  {'OK ' if ok else 'FAIL'} parse_callback({data!r}) = {got} (expect {expect})")
        if not ok:
            fails += 1
    print(f"[selftest] {'PASS' if fails == 0 else f'{fails} FAIL'}")
    return fails


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--run-minutes", type=int, default=0, help="跑多久就結束 (0 = 一直跑)")
    ap.add_argument("--chain", action="store_true", help="開跑時先觸發下一輪 (GitHub Actions 接力)")
    args = ap.parse_args()
    if args.selftest:
        sys.exit(1 if _selftest() else 0)
    elif args.once:
        print(f"[tg_listener] 處理 {drain_once(timeout=0)} 個訊息", flush=True)
        _confirm_offset()
    else:
        main_loop(args.run_minutes, chain=args.chain)
