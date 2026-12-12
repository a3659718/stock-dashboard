"""
stock_catalyst.py
為熱門股票自動找出上漲催化劑（產品 / 新聞 / 事件）。

策略：
  1) 對每檔股票抓近 7 天新聞 (TW: FinMind, US: yfinance)
  2) 把所有股票 + 新聞 + 漲幅打包成一個 prompt 餵給 Gemini
  3) Gemini 回 JSON: {stock_id: "1-2 句具體催化劑"}
  4) 一次 Gemini 呼叫處理 10-15 支股票，省 quota

無 Gemini 時會 fallback 顯示第一則新聞 title。
"""

from __future__ import annotations

import datetime as dt
import json
import re
from typing import Dict, List, Optional

import pandas as pd
import streamlit as st

from radar.core import clock
from radar.data import data_sources as ds


# ---------------------------------------------------------------------------
# Sentiment 關鍵字字典 (用於沒有 Gemini 時 fallback)
# ---------------------------------------------------------------------------
BULLISH_KW_TW = [
    # 業績相關
    "EPS 創新高", "創歷史新高", "創新高", "再創高", "暴賺", "獲利大增", "獲利成長",
    "轉虧為盈", "扭虧", "獲利翻倍", "利多", "成長", "營收創高", "營收新高",
    "毛利率提升", "毛利攀升", "上修財測", "上修目標價", "目標價調升",
    # 訂單 / 業務
    "大單", "大量訂單", "簽約", "得標", "入選", "認證通過", "獲認證", "入列供應鏈",
    "出貨", "新單", "接單", "拿下", "搶下", "放量", "擴產", "新廠", "新品上市",
    "推出新品", "合作", "策略結盟", "合資", "結盟",
    # 題材
    "AI 訂單", "AI 概念", "AI 伺服器", "受惠 AI", "AI 紅利", "供應鏈", "黃金供應鏈",
    "電動車", "低軌衛星", "重電", "儲能", "散熱", "矽光子", "ABF",
    # 法人 / 籌碼
    "投信買超", "外資買超", "三大法人買超", "大股東增持", "庫藏股",
    # 股價表現
    "漲停", "亮燈漲停", "強勢", "領漲",
]

BEARISH_KW_TW = [
    "虧損", "下修", "下滑", "減產", "停工", "裁員", "減資", "利空", "看空",
    "賣超", "跌停", "認列損失", "認列減損", "衰退", "衝擊", "停牌", "下市",
    "警示", "全額交割", "訴訟", "罰款", "違法", "失敗", "退單", "縮減", "暫停",
    "大跌", "重挫", "腰斬", "停損", "出售", "減持", "賣出",
    "降評", "目標價調降", "下修目標價", "預期下調", "獲利下滑",
]

BULLISH_KW_EN = [
    "beat", "beats", "raise", "raises", "raised", "upgrade", "upgraded",
    "outperform", "growth", "record high", "record", "all-time high",
    "surge", "surged", "soar", "soared", "rally", "rallied",
    "win", "wins", "won", "deal", "contract", "approval", "approved",
    "expand", "expanded", "launch", "launched", "partnership",
    "boost", "boosted", "exceed", "exceeded", "strong",
    "buyback", "dividend hike", "guidance raised", "AI demand",
]

BEARISH_KW_EN = [
    "miss", "missed", "cut", "downgrade", "downgraded", "underperform",
    "decline", "declined", "loss", "losses", "plunge", "plunged",
    "drop", "dropped", "slump", "slumped", "lawsuit", "fine", "fined",
    "warning", "delay", "delayed", "halt", "halted", "recall",
    "investigation", "probe", "scandal", "weak", "guidance cut",
]


def _score_news_sentiment(title: str, lang: str = "zh") -> Dict:
    """為一則新聞 title 計分.
    回傳 {score, bullish_words[], bearish_words[]}.
    """
    bull_kw = BULLISH_KW_TW if lang == "zh" else BULLISH_KW_EN
    bear_kw = BEARISH_KW_TW if lang == "zh" else BEARISH_KW_EN
    t = title.lower() if lang == "en" else title

    bullish_hits = []
    bearish_hits = []
    for w in bull_kw:
        if (w.lower() if lang == "en" else w) in t:
            bullish_hits.append(w)
    for w in bear_kw:
        if (w.lower() if lang == "en" else w) in t:
            bearish_hits.append(w)
    score = len(bullish_hits) - len(bearish_hits)
    return {"score": score, "bullish": bullish_hits, "bearish": bearish_hits}


def _pick_relevant_news(news_list: List[Dict], lang: str = "zh") -> Optional[Dict]:
    """從新聞列表挑出最有 sentiment 訊號的 (利多優先 → 利空 → 最新)."""
    if not news_list:
        return None
    scored = []
    for n in news_list:
        title = (n.get("title") or "").strip()
        if not title:
            continue
        s = _score_news_sentiment(title, lang=lang)
        scored.append({**n, **s})
    if not scored:
        return None
    # 排序：score 由高到低，相同 score 取較新
    scored.sort(key=lambda x: (x.get("score", 0), x.get("date", "")), reverse=True)
    return scored[0]


# ---------------------------------------------------------------------------
# 抓個股新聞
# ---------------------------------------------------------------------------
@st.cache_data(ttl=1800, show_spinner=False)
def fetch_news_for_stock(stock_id: str, market: str = "TW", max_items: int = 8,
                          days: int = 30) -> List[Dict]:
    """取近 N 天個股新聞.
    TW: 先試 FinMind, 拿不到 fallback 用 yfinance ".TW" / ".TWO".
    US: yfinance.
    """
    items: List[Dict] = []

    if market == "TW":
        today = clock.tpe_today()  # 台股 FinMind 新聞區間 (#16)
        end = today.strftime("%Y-%m-%d")
        start = (today - dt.timedelta(days=days)).strftime("%Y-%m-%d")
        # 1) FinMind TaiwanStockNews
        try:
            df = ds._finmind_get("TaiwanStockNews", data_id=stock_id,
                                  start_date=start, end_date=end)
            if df is not None and not df.empty:
                # FinMind 依日期「舊→新」回傳; 原本 head() 取到的是 14 天內最舊的新聞
                if "date" in df.columns:
                    df = df.sort_values("date", ascending=False)
                for _, r in df.head(max_items).iterrows():
                    items.append({
                        "title": str(r.get("title", "") or "")[:200],
                        "date": str(r.get("date", "") or "")[:10],
                        "source": str(r.get("source", "") or "FinMind")[:30],
                        "link": str(r.get("link", "") or ""),
                    })
        except Exception:
            pass

        # 2) Fallback: yfinance with .TW / .TWO 後綴
        if not items:
            for suffix in [".TW", ".TWO"]:
                yf_items = ds.fetch_yahoo_news(stock_id + suffix, max_n=max_items)
                if yf_items:
                    for it in yf_items:
                        title = it.get("title", "") or ""
                        if not title:
                            continue
                        ts = ""
                        ppt = it.get("providerPublishTime")
                        if ppt:
                            try:
                                ts = clock.tpe_date_from_ts(int(ppt)).strftime("%Y-%m-%d")  # 發布日以台北日期顯示 (#16)
                            except Exception:
                                pass
                        items.append({
                            "title": title[:200],
                            "date": ts,
                            "source": (it.get("publisher", "") or "Yahoo")[:30],
                            "link": it.get("link", "") or "",
                        })
                    break  # 抓到一個就停
        return items

    # US
    yf_items = ds.fetch_yahoo_news(stock_id, max_n=max_items)
    for it in yf_items:
        title = it.get("title", "") or ""
        if not title:
            continue
        ts = ""
        ppt = it.get("providerPublishTime")
        if ppt:
            try:
                ts = clock.tpe_date_from_ts(int(ppt)).strftime("%Y-%m-%d")  # 發布日以台北日期顯示 (#16)
            except Exception:
                pass
        items.append({
            "title": title[:200],
            "date": ts,
            "source": (it.get("publisher", "") or "Yahoo")[:30],
            "link": it.get("link", "") or "",
        })
    return items


# ---------------------------------------------------------------------------
# Gemini 批次催化劑摘要
# ---------------------------------------------------------------------------
def _gemini_batch_catalysts(payload: List[Dict], market: str = "TW",
                              model: str = "gemini-2.5-flash") -> Dict[str, str]:
    """payload: [{stock_id, name, today_pct, news_titles: [str,...]}, ...]
    回傳 {stock_id: 1-2 句催化劑}.
    """
    try:
        from radar.analysis import ai_analyzer as _ai  # avoid circular at top-level
    except ImportError:
        return {}
    if not _ai.gemini_available():
        return {}

    if not payload:
        return {}

    # 組 prompt (每支股票一段)
    blocks = []
    for s in payload:
        sid = s.get("stock_id", "")
        name = s.get("name", "")
        pct = s.get("today_pct")
        news_titles = s.get("news_titles", []) or []
        news_str = "\n".join(f"  - {t}" for t in news_titles[:5]) if news_titles else "  (無近期新聞，請推測可能原因)"
        pct_str = f"{pct:+.2f}%" if isinstance(pct, (int, float)) else "—"
        blocks.append(f"### {sid} {name} (今日 {pct_str})\n{news_str}")

    market_label = "台股" if market == "TW" else "美股"
    blocks_text = "\n\n".join(blocks)
    prompt = f"""你是專業{market_label}分析師。下面有 {len(payload)} 檔今日熱門股，請為每檔列出 **1-2 句具體上漲催化劑** (產品 / 客戶 / 訂單 / 法說 / 政策 / 政治事件 / 產業利多 等)。

催化劑必須來自下面列的新聞。新聞裡找不到明顯催化劑時，可以根據公司主業寫市場可能反應的題材，但**一定要用「推測：」開頭**，
而且不可以寫出新聞裡沒有的具體客戶、訂單或數字 (讀者會把它當成事實)。

請用嚴格 JSON 格式回應，key 是 stock_id，value 是 1-2 句中文。格式範例:
{{"代號A": "依新聞寫的具體催化劑", "代號B": "推測：依主業推測的可能題材"}}

不要加任何前後 markdown，只回 JSON。

待分析個股：

{blocks_text}"""

    try:
        from radar.analysis import gemini_client as genai  # 新 SDK + 統一模型 (2026-12-12)
        genai.configure(api_key=_ai.get_gemini_key())
        m = genai.GenerativeModel(model)
        resp = m.generate_content(
            prompt,
            generation_config={"temperature": 0.4, "max_output_tokens": 1500 + 4096,
                                "response_mime_type": "application/json"},
            safety_settings=_ai.get_safety_settings(),
        )
        text = (resp.text or "").strip()
        if not text:
            return {}
        # 防呆: 移除 markdown code fence
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.MULTILINE)
        data = json.loads(text)
        if not isinstance(data, dict):
            return {}
        return {str(k): str(v) for k, v in data.items()}
    except Exception as e:
        # 容錯：解析失敗就回空，不讓整個推播 fail
        print(f"[stock_catalyst] Gemini batch failed ({len(payload)} 檔): {e}", flush=True)
        return {}


# 同一次執行內的催化劑快取 (2026-12-12): 台股盤後會呼叫兩次 compute_strong_sectors、開盤時熱門題材與強勢族群
# 也常有同一批股票 → 同一檔 30 分鐘內不重問 Gemini, 只問還沒有結果的。
_CAT_CACHE: Dict[tuple, tuple] = {}
_CAT_TTL_SEC = 30 * 60


def _cat_cache_get(market: str, sid: str) -> Optional[str]:
    import time as _t
    hit = _CAT_CACHE.get((market, sid))
    if hit and _t.time() - hit[0] < _CAT_TTL_SEC:
        return hit[1]
    return None


def _cat_cache_put(market: str, items: Dict[str, str]) -> None:
    import time as _t
    now = _t.time()
    for sid, txt in items.items():
        _CAT_CACHE[(market, str(sid))] = (now, txt)


# ---------------------------------------------------------------------------
# 對外: 對 picks 補催化劑
# ---------------------------------------------------------------------------
def annotate_picks_with_catalysts(picks_data: List[Dict], market: str = "TW") -> Dict[str, str]:
    """
    picks_data: list of dicts/rows with at least stock_id / stock_name / 今日%

    回傳 {stock_id: catalyst_text}.

    當沒有 Gemini 時，fallback 用最新一則新聞 title 取代。
    """
    if not picks_data:
        return {}

    # 整理成 batch payload
    payload: List[Dict] = []
    for r in picks_data:
        sid = str(r.get("stock_id", "") or r.get("代號", "") or r.get("symbol", ""))
        if not sid:
            continue
        nm = r.get("stock_name", "") or r.get("名稱", "") or ""
        pct = r.get("今日%")
        if pct is None:
            pct = r.get("daily_%")
        news = fetch_news_for_stock(sid, market=market, max_items=8, days=14)
        payload.append({
            "stock_id": sid,
            "name": nm,
            "today_pct": pct,
            "news_titles": [n["title"] for n in news[:5] if n.get("title")],
            "_news_list": news[:8],
        })

    # 嘗試 Gemini 批次 (已在本次執行問過的股票直接用快取, 只問新的)
    cached = {s["stock_id"]: _cat_cache_get(market, s["stock_id"]) for s in payload}
    todo = [s for s in payload if cached.get(s["stock_id"]) is None]
    fresh = _gemini_batch_catalysts(todo, market=market) if todo else {}
    if fresh:
        _cat_cache_put(market, fresh)
    catalysts = {sid: txt for sid, txt in cached.items() if txt is not None}
    catalysts.update(fresh)
    if len(catalysts) >= len(payload):
        return catalysts
    # 有股票沒拿到 AI 結果 (Gemini 失敗 / 漏回) → 只對那幾檔用新聞備案, 已有的保留

    # Fallback: 用關鍵字 sentiment 挑最相關新聞並標 利多 / 利空 / 中性
    fallback: Dict[str, str] = {}
    lang = "zh" if market == "TW" else "en"
    for s in payload:
        sid = s["stock_id"]
        news_list = s.get("_news_list") or []
        if not news_list:
            fallback[sid] = ""
            continue

        best = _pick_relevant_news(news_list, lang=lang)
        if not best:
            fallback[sid] = ""
            continue

        title = best.get("title", "")
        score = best.get("score", 0)
        if score > 0:
            kws = "、".join(best.get("bullish", [])[:3]) if lang == "zh" else ", ".join(best.get("bullish", [])[:3])
            tag = f"〔{kws}〕" if kws else ""
            fallback[sid] = f"📈 利多：{title} {tag}"
        elif score < 0:
            kws = "、".join(best.get("bearish", [])[:3]) if lang == "zh" else ", ".join(best.get("bearish", [])[:3])
            tag = f"〔{kws}〕" if kws else ""
            fallback[sid] = f"📉 注意利空：{title} {tag}"
        else:
            fallback[sid] = f"📰 {title}"
    fallback.update(catalysts)  # AI / 快取有結果的優先
    return fallback
