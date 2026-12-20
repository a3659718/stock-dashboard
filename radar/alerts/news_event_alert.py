"""
news_event_alert.py
事件型新聞推播 — 抓 Yahoo News + Finnhub general news, 對 watchlist + holdings
+ 主流個股 universe, 用關鍵字過濾 (Trump/FDA/buyback/併購/upgrade 等), 命中就推 TG.

跟既有 morning_brief 的差別:
  - morning_brief: 每日 08:00 定時, AI 摘要新聞
  - 本模組: 每次 monitor cron tick (~15 min) 都掃, 事件命中立刻推 (1-15 min 延遲)

Throttle:
  - per-(stock_id, headline_hash) per-day: 同新聞只推一次
  - 全域 cooldown 30 min between batches

State: monitor_state["news_event_alert"] = {
   "date": "YYYY-MM-DD",
   "alerted": [{sid, h_hash}, ...],
   "last_batch_at": iso,
}

API:
  - check_news_events() -> List[Dict]
  - mark_alerts_sent(alerts) -> None
"""
from __future__ import annotations

import datetime as dt
import hashlib
from typing import Dict, List, Optional, Set

from radar.data import data_sources as ds
from radar.core import watchlist_store


# === 中英關鍵字 — 命中即視為重大事件 ===
KEYWORDS_EN = [
    # 政治/名人
    "trump", "biden", "musk", "tweets",
    # FDA / Biotech
    "fda", "approval", "phase 3", "clinical", "pdufa",
    # 公司財務行為
    "buyback", "share repurchase", "acquisition", "merger",
    "spin-off", "spinoff", "ipo", "secondary offering",
    # Earnings
    "earnings beat", "beats estimates", "misses estimates",
    "guidance raised", "guidance lowered", "guidance cut",
    # 分析師
    "upgrade", "downgrade", "price target raised",
    "initiated coverage",
    # 重大事件
    "lawsuit", "scandal", "settled", "settlement",
    "ceo fired", "ceo resigns", "ceo steps down",
    "partnership", "deal", "contract awarded",
    "investigation", "probe",
]

KEYWORDS_ZH = [
    "川普", "馬斯克",
    "FDA", "核准",
    "買回", "庫藏股", "併購", "收購", "合併",
    "增資", "減資", "配息", "配股",
    "利多", "利空", "暴漲", "暴跌",
    "法說", "財報優於", "不如預期",
    "上調", "下調", "調升", "調降",
    "違規", "罰款", "提告", "辭職", "解任",
    "策略合作", "簽約",
]

# 全域 throttle
NEWS_DEDUP_KEEP_DAYS = 3  # 去重 hash 保留天數 (> 資料源回看的 2 天)
NEWS_AI_WAIT_MAX_MIN = 45  # 急報等 AI 分析最多等這麼久, 之後不帶 AI 直接送
NEWS_COOLDOWN_MIN = 25  # 2026-12-21: 原 30 = monitor 間隔, 下一輪常差幾秒被擋 → 延後一小時
NEWS_MAX_PER_BATCH = 3  # 一次推播最多 N 則新聞 (減量: 聚焦最重大幾則, 文字才放得完整不截斷)


# === Urgency 分級 (HIGH=急報響鈴 / MED=注意響鈴 / LOW=靜音批次) ===
URGENCY_HIGH_KEYWORDS = {
    "fda", "approval", "buyback", "share repurchase", "acquisition", "merger",
    "spin-off", "spinoff", "ceo fired", "ceo resigns", "ceo steps down",
    "lawsuit", "scandal", "settled",
    "併購", "收購", "合併", "庫藏股", "FDA", "核准",
    "辭職", "解任", "違規", "罰款", "暴漲", "暴跌",
}
URGENCY_MED_KEYWORDS = {
    "upgrade", "downgrade", "price target", "earnings beat", "beats estimates",
    "misses estimates", "guidance raised", "guidance lowered", "guidance cut",
    "trump", "musk", "biden",
    "上調", "下調", "調升", "調降", "財報優於", "不如預期", "利多", "利空",
    "川普", "馬斯克",
}


def classify_urgency(alert: Dict) -> str:
    """根據 source_type + keywords 算 urgency level: HIGH / MED / LOW."""
    src = (alert.get("source_type") or "").upper()
    # SEC 8-K / 重大訊息 = 最高權威, 直接 HIGH
    if src in {"8-K", "8-K/A", "TW_NEWS"}:
        return "HIGH"
    if src == "S-1":
        return "MED"  # IPO 注意但非急報
    # 用關鍵字判斷
    title_lower = (alert.get("title") or "").lower()
    hits_lower = [str(k).lower() for k in (alert.get("keywords_hit") or [])]
    all_text = title_lower + " " + " ".join(hits_lower)
    from radar.core.text_match import kw_hit
    for kw in URGENCY_HIGH_KEYWORDS:
        if kw_hit(kw, all_text):  # 詞界比對: "settled" 不再命中 "unsettled"
            return "HIGH"
    for kw in URGENCY_MED_KEYWORDS:
        if kw_hit(kw, all_text):
            return "MED"
    return "LOW"

# 主流 universe (給沒設 watchlist/holdings 的用戶當預設掃描範圍)
DEFAULT_US_UNIVERSE_NEWS = [
    "NVDA", "AAPL", "MSFT", "GOOGL", "AMZN", "META", "TSLA",
    "AVGO", "AMD", "PLTR", "DELL", "ORCL", "CRM", "LLY", "REGN",
    "RKLB", "ASTS", "BABA", "TSM",
]
DEFAULT_TW_UNIVERSE_NEWS = [
    "2330", "2317", "2454", "2382", "2308",
    "3231", "6669", "1519", "1513",
]


def _is_tw_or_us_session() -> bool:
    """是否該掃新聞.
    平日: 台股或美股 session 內才掃 (省 API call).
    週末: 全天放行 (新聞/8-K filings 24x7 都會發, 持倉用戶想立即知道).
    """
    # Py 3.12+: utcnow() deprecated, 用 datetime.now(timezone.utc)
    now_utc = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    # 週末: 全天掃 (重大新聞/併購公告/CEO 變動常週末發)
    if now_utc.weekday() >= 5:
        return True
    cur = now_utc.hour + now_utc.minute / 60.0
    # 平日 TW: 01:00-05:30 UTC, US: 13:30-21:00 UTC (含 DST 邊界)
    return (1.0 <= cur < 5.5) or (13.0 <= cur < 21.5)


def _headline_hash(headline: str) -> str:
    """新聞標題 normalize 後再 hash, 給去重用。
    大小寫 / 前後空白 / 內部多空白 / 標點符號差異一律視為『同一則新聞』,
    避免同一則新聞因不同來源用字略異而 hash 不同 → 重複推播。"""
    if not headline:
        return ""
    import re as _re
    norm = _re.sub(r"\s+", " ", str(headline).lower().strip())
    norm = _re.sub(r"[^\w一-鿿]+", "", norm)  # 去標點/符號, 保留中英數
    if not norm:
        norm = str(headline).strip().lower()
    return hashlib.md5(norm.encode("utf-8")).hexdigest()[:12]


def _link_hash(link: str) -> str:
    """URL 去重 hash: 同一篇文章(同 URL)= 同一張連結預覽小圖, 即使標題略有不同也視為重複。
    正規化: 去 #fragment、去尾斜線、小寫、去常見追蹤參數。前綴 'L' 避免與標題 hash 相撞。"""
    if not link:
        return ""
    import re as _re
    u = str(link).split("#")[0].strip().rstrip("/").lower()
    u = _re.sub(r"[?&](utm_[^=]+|fbclid|gclid)=[^&]*", "", u)  # 去 utm_/fbclid/gclid 追蹤參數
    if not u:
        return ""
    # 防呆: 只有帶「文章路徑」的 URL 才拿來去重; 純網域/首頁 (無路徑或路徑太短) 不去重,
    #       避免某來源都給首頁連結時把不同文章誤判成同一篇而過度去重。
    _m = _re.match(r"https?://[^/]+(/.*)?$", u)
    _path = _m.group(1) if _m else None
    if not _path or len(_path) < 4:
        return ""
    return "L" + hashlib.md5(u.encode("utf-8")).hexdigest()[:11]


def _match_keywords(text: str) -> List[str]:
    """回傳命中的關鍵字 list. 不分大小寫."""
    if not text:
        return []
    from radar.core.text_match import hits as _hits
    # 詞界比對 (原本子字串: "deal" ⊂ ideal、"ipo" ⊂ shipowner、"approval" ⊂ disapproval)
    return _hits(KEYWORDS_EN, text) + _hits(KEYWORDS_ZH, text)


def _gather_universe() -> List[Dict]:
    """整合 watchlist + holdings + actionable picks + 預設主流 universe.
    回 [{"symbol": str, "name": str, "market": "TW"/"US", "tag": "watch/hold/pick"}].
    """
    universe = {}  # {symbol: {market, tag}}, dedup

    # Watchlist (用戶觀察名單) — 通常含台股
    try:
        # load_watchlist() 回 dict 陣列 → 一律走 load_watchlist_ids()
        for sid in watchlist_store.load_watchlist_ids():
            if sid.isdigit():
                universe[sid] = {"market": "TW", "tag": "watch"}
            else:
                universe[sid] = {"market": "US", "tag": "watch"}
    except Exception:
        pass

    # Holdings
    try:
        from radar.core import holdings_store
        for h in holdings_store.load_holdings() or []:
            sid = str(h.get("stock_id", "")).strip().upper()
            if not sid:
                continue
            mk = h.get("market", "TW")
            universe[sid] = {"market": mk, "tag": "hold"}
    except Exception:
        pass

    # 預設主流 universe
    for sid in DEFAULT_US_UNIVERSE_NEWS:
        if sid not in universe:
            universe[sid] = {"market": "US", "tag": "main"}
    for sid in DEFAULT_TW_UNIVERSE_NEWS:
        if sid not in universe:
            universe[sid] = {"market": "TW", "tag": "main"}

    return [{"symbol": s, **v} for s, v in universe.items()]


def _scan_news_for_symbol(item: Dict, alerted_hashes: Set[str]) -> List[Dict]:
    """單檔抓多來源新聞 (Yahoo + Finnhub 8-K/PR + TW 重大訊息), 過濾關鍵字, 回觸發 alert list.
    跳過已 alerted_hashes 內的 (避免反覆推同新聞).

    來源優先順序:
      1. Finnhub 8-K (美股, SEC 直發, 最早) — 命中自動加 [8K] tag
      2. Finnhub PR (美股, 公司主動發布)
      3. FinMind 台股重大訊息 (台股)
      4. Yahoo News (.TW / .TWO fallback) — 最慢但覆蓋率高
    """
    sym = item["symbol"]
    market = item["market"]
    tag = item["tag"]
    out = []
    local_seen: Set[str] = set()
    try:
        # === 1. 多來源彙整 ===
        news = []
        try:
            from radar.data import event_sources as es
            if market == "US":
                # 8-K 命中 = 即推 (不管關鍵字; 8-K 本身就是重大事件)
                eight_k = es.fetch_finnhub_8k(sym, days_back=2) or []
                for k in eight_k:
                    # Bug fix (2026-09-07): fetch_finnhub_8k 實際放行 8-K / 8-K/A / 10-Q /
                    # 10-K / S-1 五種 form, 但這裡整批設 _force_alert -> 每季的 10-Q、
                    # 每年的 10-K 都會變成一則沒有內容的「重大消息」推播 (title 只有
                    # "[10-Q] 2026-08-27 - NVDA"), 還會吃掉 news_event 的每日額度。
                    # 只有真正的 8-K 本身就是重大事件, 其餘照關鍵字過濾走。
                    if (k.get("type") or "").upper() in {"8-K", "8-K/A"}:
                        k["_force_alert"] = True
                    news.append(k)
                # Press releases
                pr = es.fetch_us_press_releases(sym, days_back=2) or []
                news.extend(pr)
            elif market == "TW":
                tw_major = es.fetch_tw_major_announcements(stock_id=sym, days_back=2) or []
                news.extend(tw_major)
        except Exception as _e:
            print(f"[news_event] {sym} 抓 8K/PR/TW 重大訊息失敗 (fallback Yahoo): {_e}", flush=True)

        # === 2. Yahoo News fallback (覆蓋率高) ===
        if market == "TW":
            yh = ds.fetch_yahoo_news(f"{sym}.TW", max_n=6) or []
            if not yh:
                yh = ds.fetch_yahoo_news(f"{sym}.TWO", max_n=6) or []
        else:
            yh = ds.fetch_yahoo_news(sym, max_n=6) or []
        # 標記 Yahoo source
        for y in yh:
            if isinstance(y, dict):
                y.setdefault("type", "YAHOO")
        news.extend(yh)
        for n in news:
            if not isinstance(n, dict):
                continue
            title = n.get("title", "") or ""
            link = n.get("link", "") or ""
            if not title:
                continue
            # 8-K 強制觸發, 不需關鍵字命中 (本身已是重大事件)
            force = bool(n.get("_force_alert"))
            hits = _match_keywords(title) if not force else ["8K-AUTO"]
            if not hits:
                continue
            # 去重 (跨 symbol): 正規化「標題 hash」或「URL hash」任一命中 → 跳過。
            #   標題 hash 擋「同新聞多來源用字略異」; URL hash 擋「同一篇文章(同小圖)不同標題」。
            h_hash = _headline_hash(title)
            link_hash = _link_hash(link)
            # Bug fix (#18): alerted_hashes 是多執行緒共用的, 原本這裡直接 add →「先掃到的執行緒贏」,
            # 持倉 (hold, 會響鈴) 的同一則新聞常被主清單 (main) 版本搶走。現在對共用集合只讀,
            # 同檔內用 local set 去重; 跨檔重複交給 check_news_events 排序後 (hold 優先) 的批次去重。
            if (h_hash and h_hash in alerted_hashes) or (link_hash and link_hash in alerted_hashes):
                continue
            if (h_hash and h_hash in local_seen) or (link_hash and link_hash in local_seen):
                continue
            if h_hash:
                local_seen.add(h_hash)
            if link_hash:
                local_seen.add(link_hash)
            alert_d = {
                "symbol": sym,
                "market": market,
                "tag": tag,         # watch / hold / main
                "title": title,
                "link": link,
                "publisher": n.get("publisher", ""),
                "source_type": n.get("type", "YAHOO"),  # 8-K / PR / TW_NEWS / YAHOO
                "keywords_hit": hits[:5],
                "h_hash": h_hash,
                "link_hash": link_hash,
            }
            alert_d["urgency"] = classify_urgency(alert_d)
            out.append(alert_d)
    except Exception as e:
        print(f"[news_event] {sym} 掃新聞失敗: {e}", flush=True)
    return out


def check_news_events() -> List[Dict]:
    """整合掃 watchlist + holdings + 主流個股 universe 的事件型新聞.

    HIGH pattern: 不在這裡 save state. caller 用 mark_alerts_sent 在 send 成功後寫.
    """
    if not _is_tw_or_us_session():
        return []

    state = watchlist_store.load_monitor_state()
    ne_state = state.setdefault("news_event_alert", {})
    today_str = (dt.datetime.utcnow() + dt.timedelta(hours=8)).strftime("%Y-%m-%d")  # 台北日期 (#16)
    now_utc = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)

    # 跨日: 保留近 3 天已推過的 hash (見 _roll_day)
    _roll_day(ne_state, today_str)

    # 全域 cooldown
    last_batch = ne_state.get("last_batch_at")
    if last_batch:
        try:
            ts = dt.datetime.fromisoformat(last_batch)
            if (now_utc - ts).total_seconds() < NEWS_COOLDOWN_MIN * 60:
                return []
        except Exception:
            pass

    # 已 alerted 的去重 keys (今天)
    alerted_hashes = set(ne_state.get("alerted") or [])

    universe = _gather_universe()
    print(f"[news_event] 掃 {len(universe)} 檔 universe", flush=True)

    # Bug fix: all_alerts 原本從未初始化 → 進到下方 .extend / if not all_alerts 必 NameError,
    #          導致新聞事件警報每次呼叫都炸、等於完全沒在推。
    all_alerts: list = []

    # 並行掃 (Yahoo News 每檔 ~1-2s, 30 檔 ~5s with 8 workers)
    from concurrent.futures import ThreadPoolExecutor, as_completed
    with ThreadPoolExecutor(max_workers=2) as ex:  # 每檔掃 4 來源, workers=2 避免 Yahoo 429
        futs = {ex.submit(_scan_news_for_symbol, it, frozenset(alerted_hashes)): it
                for it in universe}
        for fut in as_completed(futs):
            try:
                hits = fut.result()
                if hits:
                    all_alerts.extend(hits)
            except Exception:
                continue

    if not all_alerts:
        return []

    # 排序: HIGH > MED > LOW; 同 urgency 內 hold > watch > main
    urgency_order = {"HIGH": 0, "MED": 1, "LOW": 2}
    tag_priority = {"hold": 0, "watch": 1, "main": 2}
    all_alerts.sort(key=lambda x: (
        urgency_order.get(x.get("urgency", "LOW"), 9),
        tag_priority.get(x.get("tag", "main"), 9),
    ))

    # 同批內再去重: 同一則新聞 (normalize 後 h_hash 相同) 只留最高優先那筆,
    # 避免同新聞命中多檔 → 同一封推播裡出現多次。
    _seen: Set[str] = set()
    deduped: List[Dict] = []
    for a in all_alerts:
        h = a.get("h_hash", "")
        lh = a.get("link_hash", "")
        if (h and h in _seen) or (lh and lh in _seen):
            continue
        if h:
            _seen.add(h)
        if lh:
            _seen.add(lh)
        deduped.append(a)

    return deduped[:NEWS_MAX_PER_BATCH]


def _roll_day(ne_state: Dict, today_str: str) -> None:
    """跨日: 不再整個清空去重表, 只丟掉 3 天前的 hash。

    Bug fix: 原本每天 clear() 去重表, 但資料源回看 2 天 (8-K / 重大訊息 days_back=2, Yahoo
    回最新 6 則不論日期) → 週一推過的 8-K (強制 HIGH 響鈴) 週二又推一次; 冷門股同一則
    Yahoo 標題只要還在前 6 則就天天重推。
    """
    if ne_state.get("date") == today_str:
        ne_state.setdefault("alerted", [])
        ne_state.setdefault("alerted_at", {})
        return
    prev_date = ne_state.get("date") or today_str
    seen = dict(ne_state.get("alerted_at") or {})
    for h in ne_state.get("alerted") or []:
        seen.setdefault(h, prev_date)  # 舊格式 (沒有日期) 視為上次那天推的
    cutoff = (dt.date.fromisoformat(today_str) - dt.timedelta(days=NEWS_DEDUP_KEEP_DAYS)).isoformat()
    seen = {h: d for h, d in seen.items() if str(d) >= cutoff}
    ai_wait = ne_state.get("ai_wait") or {}  # 跨日保留「等 AI 分析」的起算時間
    ne_state.clear()
    ne_state.update({"date": today_str, "alerted": sorted(seen), "alerted_at": seen,
                     "last_batch_at": None, "ai_wait": ai_wait})


def _alert_key(a: Dict) -> str:
    return a.get("h_hash") or a.get("link_hash") or str(a.get("title", ""))[:80]


def note_ai_wait(alerts: List[Dict]) -> float:
    """記下這批「因為缺 AI 分析而延後」的新聞第一次被延後的時間, 回傳其中等最久的分鐘數。

    Bug fix: 原本只要 HIGH / MED 新聞缺 AI 分析就整批跳過「等下個 tick」, 沒有上限 →
    Gemini 當天額度用完時, 8-K / 重大訊息每個 tick 都重掃一次又跳過, 永遠送不出去。
    """
    try:
        state = watchlist_store.load_monitor_state()
        ne_state = state.setdefault("news_event_alert", {})
        waits = ne_state.setdefault("ai_wait", {})
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        oldest = 0.0
        for a in alerts:
            k = _alert_key(a)
            first = waits.setdefault(k, now.isoformat())
            try:
                oldest = max(oldest, (now - dt.datetime.fromisoformat(first)).total_seconds() / 60)
            except Exception:
                pass
        # 只留 1 天內的紀錄
        cutoff = now - dt.timedelta(days=1)
        ne_state["ai_wait"] = {k: v for k, v in waits.items()
                               if str(v) >= cutoff.isoformat()}
        watchlist_store.save_monitor_state(state)
        return oldest
    except Exception as e:
        print(f"[news_event] note_ai_wait failed (non-fatal): {e}", flush=True)
        return float(NEWS_AI_WAIT_MAX_MIN)  # 記不了等待時間 → 當作等夠了, 寧可不帶 AI 也要送


def clear_ai_wait(alerts: List[Dict]) -> None:
    try:
        state = watchlist_store.load_monitor_state()
        ne_state = state.get("news_event_alert") or {}
        waits = ne_state.get("ai_wait") or {}
        for a in alerts:
            waits.pop(_alert_key(a), None)
        ne_state["ai_wait"] = waits
        state["news_event_alert"] = ne_state
        watchlist_store.save_monitor_state(state)
    except Exception as e:
        print(f"[news_event] clear_ai_wait failed (non-fatal): {e}", flush=True)


def unmark_alerts_sent(alerts: List[Dict]) -> None:
    """回滾 mark_alerts_sent — 送出失敗時呼叫, 把剛 claim 的 (sid, h_hash) 移除, 讓下次能重試."""
    if not alerts:
        return
    try:
        state = watchlist_store.load_monitor_state()
        ne_state = state.get("news_event_alert") or {}
        alerted = set(ne_state.get("alerted") or [])
        alerted_at = ne_state.get("alerted_at") or {}
        for a in alerts:
            for _k in (a.get("h_hash", ""), a.get("link_hash", "")):
                if _k:
                    alerted.discard(_k)
                    alerted_at.pop(_k, None)
        ne_state["alerted"] = sorted(alerted)
        ne_state["alerted_at"] = alerted_at
        # bug fix: mark_alerts_sent 在送出前就把 last_batch_at 設成 now (啟動 30 分冷卻),
        # 但回滾時原本沒清掉 → 這批沒送成功、下一個 tick 卻被冷卻擋住空掃, 急報最多延遲 30 分。
        # 回滾即清掉冷卻錨點, 讓下個 tick 能立刻重掃補送。
        ne_state["last_batch_at"] = None
        state["news_event_alert"] = ne_state
        watchlist_store.save_monitor_state(state)
    except Exception as e:
        print(f"[news_event] unmark_alerts_sent failed: {e}", flush=True)


def mark_alerts_sent(alerts: List[Dict]) -> None:
    """把 (sid, h_hash) 加進已 alerted set. 防重複建議「送出前」就 claim, 送失敗再 unmark 回滾."""
    if not alerts:
        return
    try:
        state = watchlist_store.load_monitor_state()
        ne_state = state.setdefault("news_event_alert", {})
        today_str = (dt.datetime.utcnow() + dt.timedelta(hours=8)).strftime("%Y-%m-%d")  # 台北日期 (#16)
        _roll_day(ne_state, today_str)
        alerted = set(ne_state.get("alerted") or [])
        alerted_at = ne_state.get("alerted_at") or {}
        for a in alerts:
            for _k in (a.get("h_hash", ""), a.get("link_hash", "")):
                if _k:
                    alerted.add(_k)
                    alerted_at[_k] = today_str
        ne_state["alerted"] = sorted(alerted)
        ne_state["alerted_at"] = alerted_at
        ne_state["last_batch_at"] = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None).isoformat()
        state["news_event_alert"] = ne_state
        watchlist_store.save_monitor_state(state)
    except Exception as e:
        print(f"[news_event] mark_alerts_sent failed: {e}", flush=True)
