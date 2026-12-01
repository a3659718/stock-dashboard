"""Telegram 互動指令 — 在 Telegram 輸入 /q 2330、/q NVDA 就能查個股 (2026-12-01 新增)。

內容與網頁「🔍 個股分析 + 入場評估」同一套計算 (radar.analysis.entry_evaluator),
外加籌碼、新聞、深度分析、AI 觀點等按鈕。長駐的 long-poll 迴圈在 scripts/tg_callback_listener.py,
由 .github/workflows/tg_bot.yml 在 GitHub Actions 常駐執行。

這個模組只負責「解析指令 → 產生訊息文字與按鈕」, 不直接打 Telegram API, 方便離線測試。
"""
from __future__ import annotations

import datetime as dt
import html
import re
import threading
import time
from typing import Dict, List, Optional, Tuple

# 一則查詢結果在記憶體裡保留多久 (按「籌碼 / AI」等按鈕時重用, 不用整份重算)
CACHE_TTL_SEC = 180
# 族群比較要抓 ~20 檔: 美股約 8 秒 (等它), 台股約 60~90 秒 (先出卡片, 背景算完自動更新)
PEERS_WAIT_SEC = {"US": 12, "TW": 1}

_CACHE: Dict[Tuple[str, str], Dict] = {}
_CACHE_LOCK = threading.Lock()
_PEERS_RUNNING: set = set()

HELP_TEXT = (
    "<b>📟 股票查詢機器人</b>\n"
    "直接輸入代號或名稱就能查 (台股 / 美股都可以):\n"
    "  <code>2330</code>　<code>台積電</code>　<code>NVDA</code>　<code>$aapl</code>\n\n"
    "<b>指令</b>\n"
    "/q 代號 — 個股總覽 (價格、技術、籌碼、族群、基本面、入場評分)\n"
    "/chip 代號 — 三大法人與融資融券 (台股)\n"
    "/news 代號 — 近期新聞\n"
    "/deep 代號 — 深度分析 (重大訊息、估值、K 線形態)\n"
    "/ai 代號 — AI 進出場建議 (目標價 / 停損)\n"
    "/wl — 我的自選股 (點一下就能查)\n"
    "/add 代號 — 加入自選　/del 代號 — 移出自選\n\n"
    "查詢結果下方有按鈕, 可以直接看籌碼、新聞、AI 分析或重新整理。"
)

# 給 setMyCommands 用: 在 Telegram 輸入框打 "/" 會跳出這份選單
BOT_COMMANDS = [
    ("q", "查個股總覽, 例: /q 2330 或 /q NVDA"),
    ("chip", "三大法人與融資融券 (台股)"),
    ("news", "近期新聞"),
    ("deep", "深度分析"),
    ("ai", "AI 進出場建議"),
    ("wl", "我的自選股"),
    ("add", "加入自選"),
    ("del", "移出自選"),
    ("help", "使用說明"),
]

_CMD_ALIASES = {
    "q": "q", "quote": "q", "s": "q", "stock": "q", "查": "q",
    "chip": "chip", "chips": "chip", "籌碼": "chip",
    "news": "news", "n": "news", "新聞": "news",
    "deep": "deep", "深度": "deep",
    "ai": "ai",
    "wl": "wl", "watchlist": "wl", "list": "wl", "自選": "wl",
    "add": "add", "del": "del", "remove": "del", "rm": "del",
    "help": "help", "start": "help", "menu": "help",
}

_TW_RE = re.compile(r"^\d{4,6}[A-Z]?$")
_US_RE = re.compile(r"^[A-Z]{1,5}([.-][A-Z]{1,2})?$")


def esc(s) -> str:
    return html.escape(str(s if s is not None else ""), quote=False)


# ---------------------------------------------------------------------------
# 指令解析
# ---------------------------------------------------------------------------
def parse_command(text: str) -> Optional[Tuple[str, str]]:
    """'/q 2330' → ('q', '2330'); '/q@MyBot nvda' → ('q', 'nvda'); '2330' / 'NVDA' / '$aapl' / '台積電'
    → ('q', ...) (直接打代號也算查詢); 看不懂 → None。"""
    t = (text or "").strip()
    if not t:
        return None
    if t.startswith("/"):
        head, _, rest = t[1:].partition(" ")
        head = head.split("@", 1)[0].strip().lower()
        cmd = _CMD_ALIASES.get(head)
        if not cmd:
            return ("unknown", head)
        return (cmd, rest.strip())
    if len(t) > 20 or " " in t:
        return None
    if t.startswith("$"):
        return ("q", t[1:])
    if _TW_RE.match(t.upper()) or (t.isupper() and _US_RE.match(t)):
        return ("q", t)
    if re.search(r"[一-鿿]", t):  # 中文 → 當股票名稱試試
        return ("q", t)
    return None


def _tw_info():
    try:
        from radar.data import data_sources as ds
        return ds.get_taiwan_stock_info()
    except Exception as e:
        print(f"[tg_bot] stock info fail: {e}", flush=True)
        return None


def tw_name(sid: str) -> str:
    info = _tw_info()
    try:
        if info is not None and not info.empty:
            hit = info[info["stock_id"].astype(str) == str(sid)]
            if not hit.empty:
                return str(hit.iloc[0]["stock_name"])
    except Exception as e:
        print(f"[tg_bot] name lookup {sid} fail: {e}", flush=True)
    return ""


def resolve(arg: str) -> Dict:
    """把使用者輸入轉成 {market, sid, name}; 名稱對到多檔時回 {candidates: [(sid, name), ...]};
    看不懂回 {error: ...}。"""
    a = (arg or "").strip().lstrip("$").strip()
    if not a:
        return {"error": "請在指令後面加上股票代號, 例如 <code>/q 2330</code> 或 <code>/q NVDA</code>"}
    up = a.upper()
    if _TW_RE.match(up):
        return {"market": "TW", "sid": up, "name": tw_name(up)}
    if _US_RE.match(up):
        return {"market": "US", "sid": up, "name": ""}
    if re.search(r"[一-鿿]", a):
        info = _tw_info()
        if info is None or info.empty:
            return {"error": "目前查不到台股名稱對照表, 請改用代號 (例如 2330)"}
        df = info.drop_duplicates("stock_id")
        names = df["stock_name"].astype(str)
        exact = df[names == a]
        if len(exact) >= 1:
            r = exact.iloc[0]
            return {"market": "TW", "sid": str(r["stock_id"]), "name": str(r["stock_name"])}
        part = df[names.str.contains(re.escape(a), na=False)]
        if len(part) == 1:
            r = part.iloc[0]
            return {"market": "TW", "sid": str(r["stock_id"]), "name": str(r["stock_name"])}
        if len(part) > 1:
            return {"candidates": [(str(r["stock_id"]), str(r["stock_name"])) for _, r in part.head(8).iterrows()]}
        return {"error": f"找不到名稱含「{esc(a)}」的台股"}
    return {"error": f"看不懂「{esc(a)}」, 台股請用 4~6 碼代號, 美股請用 ticker (例如 NVDA)"}


# ---------------------------------------------------------------------------
# 資料 (與網頁同一套 entry_evaluator)
# ---------------------------------------------------------------------------
def _peers_worker(market: str, sid: str) -> None:
    from radar.analysis import entry_evaluator as ee
    try:
        peers = ee._tw_peers(sid) if market == "TW" else ee._us_peers(sid)
    except Exception as e:
        print(f"[tg_bot] peers {sid} fail: {e}", flush=True)
        peers = {}
    with _CACHE_LOCK:
        _PEERS_RUNNING.discard((market, sid))
        c = _CACHE.get((market, sid))
        if c is not None:
            c["peers"] = peers or {}
            c["peers_done"] = True
            c["verdict"] = ee._verdict(c["snap"], c["peers"], c["rs"], c["fund"])


def get_data(market: str, sid: str, force: bool = False, peers_wait: Optional[float] = None) -> Dict:
    """回 {snap, fund, rs, peers, peers_done, verdict, name, ts}; 失敗的部分是空值, 不 raise。"""
    from radar.analysis import entry_evaluator as ee
    key = (market, sid)
    with _CACHE_LOCK:
        c = _CACHE.get(key)
        if c and not force and time.time() - c["ts"] < CACHE_TTL_SEC:
            return c
    snap = ee._stock_snapshot(sid, market)
    try:
        snap = ee._enrich_chip_signal(snap, sid, market)
    except Exception as e:
        print(f"[tg_bot] chip enrich {sid} fail: {e}", flush=True)
    rs = ee._market_rs(snap, market)
    try:
        fund = ee._fundamentals(sid, market) or {}
    except Exception as e:
        print(f"[tg_bot] fundamentals {sid} fail: {e}", flush=True)
        fund = {}
    c = {"snap": snap, "fund": fund, "rs": rs, "peers": {}, "peers_done": False,
         "name": tw_name(sid) if market == "TW" else "", "ts": time.time()}
    c["verdict"] = ee._verdict(snap, {}, rs, fund)
    with _CACHE_LOCK:
        _CACHE[key] = c
        start = key not in _PEERS_RUNNING
        if start:
            _PEERS_RUNNING.add(key)
    if start:
        threading.Thread(target=_peers_worker, args=(market, sid), daemon=True).start()
    if peers_wait is None:
        peers_wait = PEERS_WAIT_SEC.get(market, 5)
    deadline = time.time() + max(0.0, peers_wait)
    while time.time() < deadline:
        with _CACHE_LOCK:
            if c.get("peers_done"):
                break
        time.sleep(0.25)
    return c


# ---------------------------------------------------------------------------
# 格式化
# ---------------------------------------------------------------------------
def _f(v, fmt="{:+.2f}", suffix="", na="—") -> str:
    try:
        if v is None:
            return na
        return fmt.format(float(v)) + suffix
    except Exception:
        return na


def _price(v, market: str) -> str:
    if v is None:
        return "—"
    return f"${float(v):,.2f}" if market == "US" else f"{float(v):,.2f}"


def _tpe_now_str() -> str:
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=8)).strftime("%m/%d %H:%M")


_TREND = {"uptrend": "📈 多頭排列", "downtrend": "📉 空頭排列", "sideways": "↔️ 盤整"}


def title_line(market: str, sid: str, name: str = "") -> str:
    flag = "🇹🇼" if market == "TW" else "🇺🇸"
    return f"{flag} <b>{esc(sid)}{' ' + esc(name) if name else ''}</b>"


def fmt_quote(market: str, sid: str, d: Dict) -> str:
    snap, fund, verdict = d.get("snap") or {}, d.get("fund") or {}, d.get("verdict") or {}
    peers = d.get("peers") or {}
    name = d.get("name") or ""
    if snap.get("current") is None:
        return (f"{title_line(market, sid, name)}\n⚠️ 抓不到這檔的價格資料 "
                f"(代號打錯、已下市, 或資料源暫時沒回應)。")
    sector = peers.get("sector") or fund.get("industry") or ""
    tp = snap.get("today_pct")
    arrow = "🔺" if (tp or 0) > 0 else ("🔻" if (tp or 0) < 0 else "▪️")
    lines = [
        f"{title_line(market, sid, name)}" + (f"  <i>{esc(sector)}</i>" if sector else ""),
        f"💰 <b>{_price(snap.get('current'), market)}</b>  {arrow} {_f(tp, suffix='%')}"
        f"  (前收 {_price(snap.get('prev_close'), market)})",
        "",
        f"{verdict.get('verdict_emoji', '')} 入場結論 <b>{esc(verdict.get('verdict', '?'))}</b>"
        f" · 評分 <b>{verdict.get('score', '—')}</b>/100",
    ]
    if verdict.get("position_action"):
        lines.append(f"{verdict.get('position_emoji', '')} 持倉建議: {esc(verdict['position_action'])}"
                     f" — {esc(verdict.get('position_detail', ''))}")
    lines += [
        "",
        "<b>📐 技術面</b>",
        f"{_TREND.get(snap.get('trend'), '趨勢 —')} · RSI {_f(snap.get('rsi14'), '{:.1f}')}"
        f" · 量比 {_f(snap.get('vol_ratio'), '{:.2f}', 'x')}",
        f"距 MA20 {_f(snap.get('ma20_dist_pct'), suffix='%')} · 距 MA60 {_f(snap.get('ma60_dist_pct'), suffix='%')}",
        f"距半年高 {_f(snap.get('from_52w_high_pct'), suffix='%')} · 距半年低 {_f(snap.get('from_52w_low_pct'), suffix='%')}",
    ]
    if market == "TW" and snap.get("foreign_streak_days") is not None:
        st_ = snap.get("foreign_streak_days") or 0
        streak = "連 5 日買超" if st_ >= 5 else ("連 5 日賣超" if st_ <= -5 else "買賣互見")
        lines += ["", "<b>🏦 籌碼</b>",
                  f"外資近 5 日 {streak} · 累計 {_f(snap.get('foreign_5d_pct_outstanding'), suffix='%')} 股本"]
    rs = d.get("rs")
    lines += ["", "<b>👥 族群 / 相對強弱</b>"]
    if peers.get("peers"):
        lines.append(f"{esc(peers.get('sector', ''))} 平均 {_f(peers.get('sector_avg_pct'), suffix='%')}"
                     f" · 上漲比 {_f((peers.get('up_ratio') or 0) * 100, '{:.0f}', '%')}")
        top = " · ".join(f"{esc(p.get('stock_id'))} {_f(p.get('today_pct'), suffix='%')}"
                         for p in peers["peers"][:4])
        lines.append(f"同族群: {top}")
    elif not d.get("peers_done"):
        lines.append("<i>⏳ 族群比較計算中 (台股約 1~2 分鐘), 完成後這張卡會自動更新評分</i>")
    lines.append(f"5 日相對{'加權' if market == 'TW' else 'S&P 500'}: {_f(rs, suffix=' pp')}")
    fparts = []
    if fund.get("pe"):
        fparts.append(f"PE {esc(fund.get('pe_label') or _f(fund['pe'], '{:.1f}'))}")
    if fund.get("forward_pe"):
        fparts.append(f"預估 PE {_f(fund['forward_pe'], '{:.1f}')}")
    if fund.get("peg"):
        fparts.append(f"PEG {_f(fund['peg'], '{:.2f}')}")
    if fund.get("eps_yoy_pct") is not None:
        fparts.append(f"EPS YoY {_f(fund['eps_yoy_pct'], '{:+.1f}', '%')}")
    if fund.get("revenue_yoy_pct") is not None:
        fparts.append(f"營收 YoY {_f(fund['revenue_yoy_pct'], '{:+.1f}', '%')}")
    if fund.get("marketcap") and fund.get("marketcap") != "—":
        fparts.append(f"市值 {esc(fund['marketcap'])}")
    if fund.get("earnings_date"):
        fparts.append(f"下次財報 {esc(fund['earnings_date'])}")
    if fparts:
        lines += ["", "<b>📊 基本面</b>", " · ".join(fparts)]
    reasons = verdict.get("reasons") or []
    if reasons:
        lines += ["", "<b>🧮 評分依據</b>"] + [esc(r) for r in reasons[:10]]
    lines += ["", f"<i>🕐 {_tpe_now_str()} 台北 · 報價可能延遲 15~20 分 · 僅供參考, 非投資建議</i>"]
    return "\n".join(lines)


def quote_keyboard(market: str, sid: str) -> Dict:
    # 台股用 Yahoo 股市 (上市 / 上櫃都能開), 美股用 TradingView
    tv = (f"https://tw.stock.yahoo.com/quote/{sid}/technical-analysis" if market == "TW"
          else f"https://www.tradingview.com/chart/?symbol={sid}")
    row1 = [{"text": "🔄 更新", "callback_data": f"qt:{market}:{sid}"}]
    if market == "TW":
        row1.append({"text": "🏦 籌碼", "callback_data": f"ch:{market}:{sid}"})
    row1.append({"text": "📰 新聞", "callback_data": f"nw:{market}:{sid}"})
    return {"inline_keyboard": [
        row1,
        [{"text": "🔬 深度分析", "callback_data": f"dp:{market}:{sid}"},
         {"text": "🤖 AI 建議", "callback_data": f"ai:{market}:{sid}"}],
        [{"text": "⭐ 加自選", "callback_data": f"wl:{market}:{sid}"},
         {"text": "🛡️ 設停損", "callback_data": f"sl:{market}:{sid}"},
         {"text": "📈 K 線", "url": tv}],
    ]}


def candidates_keyboard(cands: List[Tuple[str, str]]) -> Dict:
    rows, row = [], []
    for sid, name in cands:
        row.append({"text": f"{sid} {name}", "callback_data": f"qt:TW:{sid}"})
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return {"inline_keyboard": rows}


# ---------------------------------------------------------------------------
# 籌碼 / 新聞 / 深度 / AI
# ---------------------------------------------------------------------------
def fmt_chips(sid: str, name: str = "") -> str:
    if not re.match(r"^\d", sid):
        return f"{title_line('US', sid)}\n籌碼明細目前只支援台股。"
    from radar.data import data_sources as ds
    from radar.core import clock
    today = clock.tpe_today()
    start = (today - dt.timedelta(days=21)).isoformat()
    end = today.isoformat()
    lines = [f"🏦 {title_line('TW', sid, name)} 籌碼", ""]
    try:
        df = ds.fetch_institutional_universe((sid,), start, end)
    except Exception as e:
        df = None
        print(f"[tg_bot] institutional {sid} fail: {e}", flush=True)
    if df is None or getattr(df, "empty", True) or "name" not in df.columns:
        lines.append("三大法人: 暫時抓不到資料 (FinMind)")
    else:
        df = df.copy()
        df["net"] = (df["buy"].astype(float) - df["sell"].astype(float)) / 1000.0
        nm = df["name"].astype(str)
        df["who"] = "自營商"
        df.loc[nm.str.contains("Foreign|外資", regex=True), "who"] = "外資"
        df.loc[nm.str.contains("Investment_Trust|投信", regex=True), "who"] = "投信"
        piv = df.pivot_table(index="date", columns="who", values="net", aggfunc="sum").fillna(0).sort_index()
        piv = piv.tail(5)
        cols = [c for c in ("外資", "投信", "自營商") if c in piv.columns]
        # 等寬表格 (<pre>)
        body = ["日期  " + "".join(f"{c:>7}" for c in cols)]
        for d, r in piv.iterrows():
            body.append(f"{str(d)[5:10]:<6}" + "".join(f"{r[c]:>+9,.0f}" for c in cols))
        tot = piv[cols].sum()
        body.append("合計  " + "".join(f"{tot[c]:>+9,.0f}" for c in cols))
        lines += ["<b>三大法人買賣超 (張, 近 5 日)</b>", "<pre>" + esc("\n".join(body)) + "</pre>"]
    try:
        mdf = ds.fetch_margin_universe((sid,), start, end)
        if mdf is not None and not mdf.empty:
            mdf = mdf.sort_values("date")
            mcol = next((c for c in ("MarginPurchaseTodayBalance",) if c in mdf.columns), None)
            scol = next((c for c in ("ShortSaleTodayBalance",) if c in mdf.columns), None)
            parts = []
            for col, label in ((mcol, "融資"), (scol, "融券")):
                if col:
                    s = mdf[col].astype(float)
                    chg = s.iloc[-1] - s.iloc[-6] if len(s) >= 6 else s.iloc[-1] - s.iloc[0]
                    parts.append(f"{label}餘額 {s.iloc[-1]:,.0f} 張 (5 日 {chg:+,.0f})")
            if parts:
                lines += ["", "<b>信用交易</b>"] + parts
    except Exception as e:
        print(f"[tg_bot] margin {sid} fail: {e}", flush=True)
    try:
        from radar.analysis import chip_advanced as ca
        lend = ca.fetch_securities_lending(sid) or {}
        if lend.get("lending_change_pct_5d") is not None:
            lines += ["", f"借券賣出餘額 {lend.get('lending_balance_now', 0) / 1000:,.0f} 張"
                          f" (5 日 {lend['lending_change_pct_5d']:+.1f}%)"]
    except Exception as e:
        print(f"[tg_bot] lending {sid} fail: {e}", flush=True)
    return "\n".join(lines)


def _google_news(query: str, lang: str, max_n: int) -> List[Dict]:
    import urllib.parse
    import xml.etree.ElementTree as ET
    import requests
    if lang == "zh":
        params = "hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
    else:
        params = "hl=en-US&gl=US&ceid=US:en"
    url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&{params}"
    r = requests.get(url, timeout=15)
    if r.status_code != 200:
        return []
    out = []
    for it in ET.fromstring(r.content).iter("item"):
        title = (it.findtext("title") or "").strip()
        if not title:
            continue
        src = (it.findtext("source") or "").strip()
        if src and title.endswith(" - " + src):
            title = title[: -len(src) - 3]
        date, ts = "", 0.0
        try:
            from email.utils import parsedate_to_datetime
            pub = parsedate_to_datetime(it.findtext("pubDate"))
            ts = pub.timestamp()
            date = (pub + dt.timedelta(hours=8)).strftime("%m/%d")
        except Exception as e:
            print(f"[tg_bot] news date parse fail: {e}", flush=True)
        out.append({"title": title, "link": it.findtext("link") or "", "source": src, "date": date, "ts": ts})
    out.sort(key=lambda x: x["ts"], reverse=True)  # Google 依相關度排序 → 改成最新在前
    return out[:max_n]


def fetch_news(market: str, sid: str, name: str = "", max_n: int = 8) -> List[Dict]:
    items: List[Dict] = []
    try:
        from radar.analysis import stock_catalyst as sc
        items = sc.fetch_news_for_stock(sid, market=market, max_items=max_n, days=14) or []
        items = [{"title": i.get("title", ""), "link": i.get("link", ""), "source": i.get("source", ""),
                  "date": str(i.get("date", ""))[5:10].replace("-", "/")} for i in items if i.get("title")]
    except Exception as e:
        print(f"[tg_bot] news {sid} fail: {e}", flush=True)
    if not items:  # Yahoo 新聞常常掛掉 → Google News 備援
        try:
            if market == "TW":
                items = _google_news(f"{name or sid} 股票 when:14d" if name else f"{sid} 股票 when:14d", "zh", max_n)
            else:
                items = _google_news(f"{sid} stock when:14d", "en", max_n) or _google_news(sid, "en", max_n)
        except Exception as e:
            print(f"[tg_bot] google news {sid} fail: {e}", flush=True)
    return items[:max_n]


def fmt_news(market: str, sid: str, name: str = "") -> str:
    items = fetch_news(market, sid, name)
    head = f"📰 {title_line(market, sid, name)} 近期新聞"
    if not items:
        return head + "\n\n目前沒有抓到新聞。"
    lines = [head, ""]
    for i, it in enumerate(items, 1):
        t = esc(it["title"][:120])
        link = it.get("link") or ""
        t = f'<a href="{html.escape(link, quote=True)}">{t}</a>' if link.startswith("http") else t
        meta = " · ".join(x for x in (it.get("date"), esc(it.get("source", ""))) if x)
        lines.append(f"{i}. {t}" + (f"\n    <i>{meta}</i>" if meta else ""))
    return "\n".join(lines)


def fmt_deep(market: str, sid: str, name: str = "") -> str:
    from radar.analysis import stock_deep_analyzer as sda
    deep = sda.get_deep_analysis(sid, market=market)
    body = (sda.fmt_deep_analysis_for_prompt(deep) or "（目前沒有足夠的深度資料）")[:3500]
    note = "" if market == "TW" else "\n<i>美股深度分析目前只有 K 線形態 (其他需付費資料源)。</i>"
    return f"🔬 {title_line(market, sid, name)} 深度分析\n\n{esc(body)}{note}"


def fmt_ai(market: str, sid: str) -> str:
    """網頁「🤖 AI 進出場建議 (含目標價 / 進場 / 停損 / 出場時機)」同一個 prompt。"""
    from radar.analysis import ai_analyzer
    from radar.analysis import entry_evaluator as ee
    d = get_data(market, sid)
    name = d.get("name") or ""
    if not ai_analyzer.gemini_available():
        return f"🤖 {title_line(market, sid, name)}\n沒有設定 GEMINI_API_KEY, 無法產生 AI 建議。"
    text = ee._ai_verdict(sid, d["snap"], d.get("peers") or {}, d.get("rs"), d.get("fund") or {},
                          d.get("verdict") or {})
    if not text:
        return f"🤖 {title_line(market, sid, name)}\nAI 暫時沒有回應, 請稍後再試。"
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)[:3500]  # Telegram 單則上限 4096 字
    return f"🤖 {title_line(market, sid, name)} AI 進出場建議\n\n{esc(text)}\n\n<i>AI 產生, 僅供參考</i>"


def fmt_watchlist() -> Tuple[str, Optional[Dict]]:
    from radar.core import watchlist_store
    items = watchlist_store.load_watchlist() or []
    if not items:
        return "⭐ 自選股是空的。用 <code>/add 2330</code> 加入。", None
    lines = [f"⭐ <b>我的自選股</b> ({len(items)} 檔) — 點按鈕查詢", ""]
    buttons = []
    for it in items:
        sid = str(it.get("stock_id", "")).strip().upper()
        if not sid:
            continue
        mkt = str(it.get("market") or ("TW" if sid[:1].isdigit() else "US")).upper()
        nm = str(it.get("name") or "")
        lines.append(f"• {esc(sid)} {esc(nm)}".rstrip())
        buttons.append({"text": f"{sid} {nm}".strip()[:20], "callback_data": f"qt:{mkt}:{sid}"})
    rows = [buttons[i:i + 3] for i in range(0, min(len(buttons), 30), 3)]
    return "\n".join(lines), {"inline_keyboard": rows}
