"""手機版 (2026-12-01 新增) — 網址加 ?view=m 開啟, 用 Chrome「加到主畫面」就像一個 App。

免費: 直接跑在現有的 Streamlit Community Cloud 上, 不需要另外的主機或上架費。
內容與 Telegram 機器人 (radar/notify/tg_bot.py) 共用同一套資料與格式, 兩邊看到的一樣。
"""
from __future__ import annotations

import re
from typing import Dict, List

import streamlit as st

from radar.notify import tg_bot

_CSS = """
<style>
/* 手機版: 拿掉側邊欄與上方空白, 內容寬度貼齊螢幕 */
[data-testid="stSidebar"], [data-testid="collapsedControl"] { display: none !important; }
.block-container { padding: 3.2rem 0.8rem 3rem !important; max-width: 640px !important; }
/* Streamlit 在窄螢幕會把 columns 改成上下排 → 按鈕列強制維持左右並排 */
div[data-testid="stHorizontalBlock"] { flex-wrap: nowrap !important; }
div[data-testid="stColumn"], div[data-testid="column"] { min-width: 0 !important; width: auto !important;
                                                         flex: 1 1 0 !important; }
.m-card { border: 1px solid rgba(128,128,128,0.28); border-radius: 14px; padding: 12px 14px;
          background: rgba(128,128,128,0.06); line-height: 1.55; font-size: 0.95rem;
          overflow-wrap: anywhere; }
.m-card pre { font-size: 0.8rem; background: rgba(128,128,128,0.10); padding: 8px; border-radius: 8px;
              overflow-x: auto; white-space: pre; margin: 6px 0; }
.m-card a { text-decoration: none; }
.m-title { font-size: 1.25rem; font-weight: 700; margin: 0.2rem 0 0.4rem; }
div[data-testid="stHorizontalBlock"] { gap: 0.4rem !important; }
.stButton button { width: 100%; padding: 0.35rem 0.2rem; }
</style>
"""

_SECTIONS = ["總覽", "籌碼", "新聞", "深度", "AI"]


def tg_html_to_web(text: str) -> str:
    """Telegram 的 HTML 子集 → 網頁: 換行轉 <br> (<pre> 區塊內保留原樣)。"""
    parts = re.split(r"(<pre>.*?</pre>)", text or "", flags=re.S)
    return "".join(p if p.startswith("<pre>") else p.replace("\n", "<br>") for p in parts)


def _card(html_text: str) -> None:
    # 跟 Telegram 一樣先整理 (AI 的 Markdown → 粗體 / 項目符號、& 跳脫) 再轉成網頁換行
    from radar.notify import mobile_layout
    st.markdown(f'<div class="m-card">{tg_html_to_web(mobile_layout.tidy(html_text))}</div>',
                unsafe_allow_html=True)


# 各區塊快取: Streamlit 每次點按鈕都會整頁重跑, 沒快取會一直重抓
@st.cache_data(ttl=600, show_spinner=False)
def _chips(sid: str, name: str) -> str:
    return tg_bot.fmt_chips(sid, name)


@st.cache_data(ttl=900, show_spinner=False)
def _news(market: str, sid: str, name: str) -> str:
    return tg_bot.fmt_news(market, sid, name)


@st.cache_data(ttl=1800, show_spinner=False)
def _deep(market: str, sid: str, name: str) -> str:
    return tg_bot.fmt_deep(market, sid, name)


@st.cache_data(ttl=1800, show_spinner=False)
def _ai(market: str, sid: str) -> str:
    return tg_bot.fmt_ai(market, sid)


@st.cache_data(ttl=300, show_spinner=False)
def _watchlist() -> List[Dict]:
    try:
        from radar.core import watchlist_store
        out = []
        for it in watchlist_store.load_watchlist() or []:
            sid = str(it.get("stock_id", "")).strip().upper()
            if sid:
                mkt = str(it.get("market") or ("TW" if sid[:1].isdigit() else "US")).upper()
                out.append({"sid": sid, "market": mkt, "name": str(it.get("name") or "")})
        return out
    except Exception as e:
        print(f"[mobile] watchlist fail: {e}", flush=True)
        return []


def _select(market: str, sid: str, name: str = "") -> None:
    st.session_state["m_sel"] = {"market": market, "sid": sid, "name": name}
    st.session_state["m_reset_section"] = True  # 區塊選單可能已畫出來, 下次重跑前才能改它的值
    recent = [r for r in st.session_state.get("m_recent", []) if r["sid"] != sid]
    st.session_state["m_recent"] = ([{"market": market, "sid": sid, "name": name}] + recent)[:8]


def _chip_buttons(items: List[Dict], key: str, per_row: int = 4) -> None:
    for i in range(0, len(items), per_row):
        cols = st.columns(per_row)
        for col, it in zip(cols, items[i:i + per_row]):
            label = f"{it['sid']} {it.get('name', '')}".strip()[:12]
            if col.button(label, key=f"{key}_{it['market']}_{it['sid']}"):
                _select(it["market"], it["sid"], it.get("name", ""))
                st.rerun()


def _search() -> None:
    with st.form("m_search", clear_on_submit=True, border=False):
        c1, c2 = st.columns([4, 1])
        q = c1.text_input("搜尋", placeholder="2330、台積電、NVDA", label_visibility="collapsed")
        go = c2.form_submit_button("查詢")
    if go and q.strip():
        r = tg_bot.resolve(q)
        if r.get("error"):
            st.warning(re.sub(r"<[^>]+>", "", r["error"]))
        elif r.get("candidates"):
            st.session_state["m_cands"] = [{"market": "TW", "sid": s, "name": n} for s, n in r["candidates"]]
        else:
            st.session_state.pop("m_cands", None)
            _select(r["market"], r["sid"], r.get("name", ""))
    if st.session_state.get("m_cands"):
        st.caption("對到好幾檔, 選一個:")
        _chip_buttons(st.session_state["m_cands"], "cand", per_row=2)


@st.fragment(run_every=5)
def _quote_card_live(market: str, sid: str) -> None:
    """台股族群比較在背景算 (1~2 分鐘); 這個區塊每 5 秒自己檢查, 算完就更新, 不用整頁重跑。"""
    d = tg_bot._CACHE.get((market, sid)) or {}
    if not d or d.get("peers_done"):
        st.rerun()  # 算完 (或快取過期) → 整頁重畫成一般卡片, 停止每 5 秒檢查
    _card(tg_bot.fmt_quote(market, sid, d))


def _overview(market: str, sid: str, force: bool) -> None:
    with st.spinner("查詢中…"):
        d = tg_bot.get_data(market, sid, force=force)
    if d.get("peers_done") or (d.get("snap") or {}).get("current") is None:
        _card(tg_bot.fmt_quote(market, sid, d))
    else:
        _quote_card_live(market, sid)


def _result() -> None:
    sel = st.session_state.get("m_sel")
    if not sel:
        return
    market, sid = sel["market"], sel["sid"]
    name = sel.get("name") or tg_bot.display_name(market, sid)
    if st.session_state.pop("m_reset_section", False):
        st.session_state["m_section"] = "總覽"
    section = st.radio("區塊", _SECTIONS, horizontal=True, key="m_section", label_visibility="collapsed")
    force = False
    c1, c2, c3 = st.columns(3)
    if c1.button("🔄 更新", key="m_refresh"):
        force = True
        {"籌碼": _chips, "新聞": _news, "深度": _deep, "AI": _ai}.get(section, _watchlist).clear()
    if c2.button("⭐ 加自選", key="m_add"):
        try:
            from radar.core import watchlist_store
            ok = watchlist_store.add_to_watchlist(sid, name=name, market=market)
            st.toast(f"✅ {sid} 已加入自選" if ok else f"⚠️ {sid} 加入失敗 (自選已滿, 或 Google Sheets 暫時連不上)")
            _watchlist.clear()
        except Exception as e:
            st.toast(f"⚠️ 加自選失敗: {e}")
    chart = (f"https://tw.stock.yahoo.com/quote/{sid}/technical-analysis" if market == "TW"
             else f"https://www.tradingview.com/chart/?symbol={sid}")
    c3.link_button("📈 K 線", chart)

    if section == "總覽":
        _overview(market, sid, force)
    elif section == "籌碼":
        if market != "TW":
            st.info("籌碼明細目前只支援台股。")
        else:
            with st.spinner("抓三大法人 / 信用交易…"):
                _card(_chips(sid, name))
    elif section == "新聞":
        with st.spinner("整理新聞 (同一事件已合併)…"):
            _card(_news(market, sid, name))
    elif section == "深度":
        with st.spinner("深度分析中…"):
            _card(_deep(market, sid, name))
    elif section == "AI":
        if st.session_state.get(f"m_ai_{sid}") or st.button("🤖 產生 AI 進出場建議 (約 10 秒)", key="m_ai_go"):
            st.session_state[f"m_ai_{sid}"] = True
            with st.spinner("AI 分析中…"):
                _card(_ai(market, sid))


def render() -> None:
    st.markdown(_CSS, unsafe_allow_html=True)
    st.markdown('<div class="m-title">📈 台美股雷達</div>', unsafe_allow_html=True)
    _search()
    _result()
    st.divider()
    wl = _watchlist()
    if wl:
        st.caption("⭐ 自選股")
        _chip_buttons(wl[:24], "wl")
    recent = st.session_state.get("m_recent") or []
    if recent:
        st.caption("🕘 最近查過")
        _chip_buttons(recent, "recent")
    st.caption("資料與 Telegram 機器人相同 · 報價可能延遲 15~20 分 · 僅供參考, 非投資建議 · "
               "[完整版網站](?view=full)")
