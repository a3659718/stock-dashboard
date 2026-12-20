"""
analyst_insider_alert.py
分析師升降評 + 內部人 (CEO/CFO) 大額買賣 alert (美股).

來源: Finnhub
  /stock/recommendation-trends — 分析師當月 Strong Buy/Buy/Hold/Sell/Strong Sell
  /stock/insider-transactions — 內部人 Form 4 揭露 (法定 2 天內必須報)

觸發:
  1. 分析師 buy ratio 大幅上升 (升評 wave)
  2. 內部人單筆 ≥ $500K 買進
  3. CEO/CFO 大額買進 (任何金額)

對象: holdings + watchlist + 主流 universe (~25 檔)

API:
  check_analyst_insider() -> List[Dict]
  mark_alerts_sent(alerts) -> None
  analyze_with_gemini(alerts) -> str  # 用 Gemini 解讀
"""
from __future__ import annotations

import re

from radar.core import market_code as _mcode  # 代號 → TW / US (6 碼 / 帶字母的 ETF)
import datetime as dt
from typing import Dict, List

from radar.core import clock
from radar.core import watchlist_store


INSIDER_BUY_THRESHOLD_USD = 500_000      # 一般員工門檻
CEO_INSIDER_BUY_THRESHOLD_USD = 50_000   # CEO/CFO 較低門檻
DEFAULT_UNIVERSE = [
    "NVDA", "AAPL", "MSFT", "GOOGL", "AMZN", "META", "TSLA",
    "AVGO", "AMD", "PLTR", "DELL", "ORCL", "CRM", "LLY",
    "RKLB", "BABA", "TSM", "ARM",
]


def _fetch_analyst_recommendations(symbol: str) -> Dict:
    """Finnhub /stock/recommendation-trends."""
    try:
        from radar.data import data_sources as ds
        import requests
        token = ds.get_finnhub_token()
        if not token:
            return {}
        r = requests.get("https://finnhub.io/api/v1/stock/recommendation-trends",
                          params={"symbol": symbol, "token": token}, timeout=10)
        if r.status_code != 200:
            return {}
        data = r.json() or []
        if not data:
            return {}
        # 排序: period (YYYY-MM-DD) DESC, 取最近 2 月對比
        data = sorted(data, key=lambda x: x.get("period", ""), reverse=True)
        cur = data[0]
        prev = data[1] if len(data) >= 2 else None
        cur_buy = (cur.get("strongBuy", 0) or 0) + (cur.get("buy", 0) or 0)
        cur_total = sum((cur.get(k, 0) or 0) for k in
                        ["strongBuy", "buy", "hold", "sell", "strongSell"])
        cur_ratio = cur_buy / cur_total * 100 if cur_total > 0 else 0
        if prev:
            prev_buy = (prev.get("strongBuy", 0) or 0) + (prev.get("buy", 0) or 0)
            prev_total = sum((prev.get(k, 0) or 0) for k in
                              ["strongBuy", "buy", "hold", "sell", "strongSell"])
            prev_ratio = prev_buy / prev_total * 100 if prev_total > 0 else 0
        else:
            prev_ratio = cur_ratio
        return {
            "symbol": symbol,
            "period": cur.get("period", ""),
            "buy_ratio_cur": round(cur_ratio, 1),
            "buy_ratio_prev": round(prev_ratio, 1),
            "buy_ratio_change_pp": round(cur_ratio - prev_ratio, 1),
            "strongBuy": cur.get("strongBuy", 0),
            "buy": cur.get("buy", 0),
            "hold": cur.get("hold", 0),
            "sell": cur.get("sell", 0),
            "strongSell": cur.get("strongSell", 0),
        }
    except Exception:
        return {}


def _fetch_insider_transactions(symbol: str, days_back: int = 30) -> List[Dict]:
    """Finnhub /stock/insider-transactions — 最近 N 天 Form 4 揭露."""
    try:
        from radar.data import data_sources as ds
        import requests
        token = ds.get_finnhub_token()
        if not token:
            return []
        _today_et = clock.et_today()  # Form 4 揭露日是美東日期 (#16)
        end = _today_et.strftime("%Y-%m-%d")
        start = (_today_et - dt.timedelta(days=days_back)).strftime("%Y-%m-%d")
        r = requests.get("https://finnhub.io/api/v1/stock/insider-transactions",
                          params={"symbol": symbol, "from": start, "to": end, "token": token},
                          timeout=10)
        if r.status_code != 200:
            return []
        data = r.json() or {}
        items = data.get("data") if isinstance(data, dict) else data
        if not items:
            return []
        out = []
        for it in items[:20]:
            # transaction shares × price = total value
            # Bug fix: Finnhub insider-transactions 的 `share` 是「交易後持股」, 本次交易股數是
            # `change` —— 原本用 share × 價格 → 董事買 100 股會被算成整個持股市值 (例 $2 億),
            # 觸發響鈴的「大額買進」。改用 |change|。
            shares = abs(float(it.get("change") or 0))
            price = float(it.get("transactionPrice") or 0)
            value = shares * price
            tx_code = (it.get("transactionCode") or "").upper()  # P=Purchase, S=Sale, A=Award...
            name = it.get("name") or ""
            position = it.get("position") or ""
            # 詞界比對: 原本 "PRESIDENT" 子字串會吃到 VICE PRESIDENT / EVP, 門檻被誤降到 CEO 級。
            import re as _re_role
            is_ceo_cfo = bool(_re_role.search(
                r"\b(CEO|CFO|CHIEF EXECUTIVE|CHIEF FINANCIAL|CHAIRMAN)\b|(?<!VICE )\bPRESIDENT\b",
                (position + " " + name).upper()))
            # 過濾: 買進 + 金額夠大
            if tx_code == "P" and shares > 0:
                threshold = CEO_INSIDER_BUY_THRESHOLD_USD if is_ceo_cfo else INSIDER_BUY_THRESHOLD_USD
                if value >= threshold:
                    out.append({
                        "symbol": symbol,
                        "name": name,
                        "position": position,
                        "is_ceo_cfo": is_ceo_cfo,
                        "shares": int(shares),
                        "price": round(price, 2),
                        "value": int(value),
                        "tx_date": it.get("transactionDate", ""),
                        "filing_date": it.get("filingDate", ""),
                    })
        return out
    except Exception:
        return []


_KEY_RETENTION_DAYS = 45   # > _fetch_insider_transactions 的 days_back (30)


def _alert_key(a: Dict) -> str:
    """去重 key。兩種都把「揭露日 / 統計月份」放在第三段, 讓 prune 能比大小。

    Bug fix: analyst 的 key 原本只有 `analyst:{symbol}` 沒帶 period, 而 Finnhub
    recommendation-trends 是「月」資料 (cur/prev 整個月不變) → buy_ratio_change_pp ≥ 10
    一旦成立, 配上下面每天清空去重表, 就會整個月每天推同一則「升評 wave」。
    """
    sym = a.get("symbol", "")
    if a.get("type") == "analyst_upgrade":
        return f"analyst:{sym}:{a.get('period','')}"
    # Bug fix (2026-12-21): 原本只到揭露日 → 同一天兩位內部人各自申報買進, 第二筆被當重複。
    # 第四段加申報人 (去掉冒號, 不影響 _prune_keys 用第三段比日期)。
    who = re.sub(r"[:\s]+", "_", str(a.get("name", "") or "").strip().upper())[:40]
    return f"insider:{sym}:{a.get('filing_date','')}:{who}"


def _legacy_insider_key(a: Dict) -> str:
    """舊版三段式 key (部署前已推過的申報) — 只用來比對, 不再寫入."""
    return f"insider:{a.get('symbol','')}:{a.get('filing_date','')}"


def _prune_keys(keys) -> set:
    """丟掉超過保留期的 key, 以及舊的兩段式 (不帶日期) key。

    注意: 真正寫回 state 的是 mark_alerts_sent(), 所以 prune 必須在那裡也做一次,
    否則只在 check 的記憶體內生效 → 持久化的 alerted 會無限累積。
    """
    cut = (clock.et_today() - dt.timedelta(days=_KEY_RETENTION_DAYS)).strftime("%Y-%m-%d")
    out = set()
    for k in (keys or []):
        parts = str(k).split(":")
        if len(parts) >= 3 and parts[2] and parts[2][:10] >= cut:
            out.add(str(k))
    return out


def check_analyst_insider() -> List[Dict]:
    """整合掃描. 回 alert list (含 analyst + insider 2 種類型)."""
    state = watchlist_store.load_monitor_state()
    ai_state = state.setdefault("analyst_insider_alert", {})
    today_str = clock.tpe_today_str()
    # Bug fix: 原本去重表每天 clear(), 但 insider 的資料窗是「過去 30 天」, analyst 更是
    # 月資料 → 三週前那筆 CEO 買進每天都還在窗內、每天的 alerted 又是空的, 於是會連推
    # 約 30 個交易日 (而且 insider 是 Tier 1 響鈴)。改成跨日保留, 只 prune 超過
    # _KEY_RETENTION_DAYS 的 key (> 資料窗 30 天, 確保同一筆揭露不會在窗內被重推)。
    # 註: 舊的 `analyst:{symbol}` 兩段式 key 不帶 period, 遷移時丟棄 (最多多推一次)。
    alerted: set = _prune_keys(ai_state.get("alerted"))
    ai_state["date"] = today_str          # 僅供診斷
    ai_state["alerted"] = sorted(alerted)

    # universe: watchlist + holdings + default
    universe = set(DEFAULT_UNIVERSE)
    try:
        # load_watchlist() 回 dict 陣列 → 用 load_watchlist_ids("US") 只取美股代號
        for s in watchlist_store.load_watchlist_ids("US"):
            universe.add(s)
    except Exception:
        pass
    try:
        from radar.core import holdings_store
        for h in holdings_store.load_holdings() or []:
            sid = str(h.get("stock_id", "")).strip().upper()
            mk = h.get("market") or _mcode.detect_market(sid)
            if sid and mk == "US":
                universe.add(sid)
    except Exception:
        pass

    alerts: List[Dict] = []
    from concurrent.futures import ThreadPoolExecutor, as_completed
    # 1. analyst 升評 wave
    with ThreadPoolExecutor(max_workers=3) as ex:
        futs_a = {ex.submit(_fetch_analyst_recommendations, s): s for s in universe}
        for fut in as_completed(futs_a):
            try:
                r = fut.result()
                if not r: continue
                # 升評 wave: buy_ratio 上升 ≥ 10 pp
                if r.get("buy_ratio_change_pp", 0) >= 10:
                    r["type"] = "analyst_upgrade"
                    if _alert_key(r) not in alerted:
                        alerts.append(r)
            except Exception:
                pass
    # 2. insider buy
    with ThreadPoolExecutor(max_workers=3) as ex:
        futs_i = {ex.submit(_fetch_insider_transactions, s): s for s in universe}
        for fut in as_completed(futs_i):
            try:
                items = fut.result()
                for it in items:
                    it["type"] = "insider_buy"
                    if (_alert_key(it) not in alerted
                            and _legacy_insider_key(it) not in alerted):
                        alerts.append(it)
            except Exception:
                pass

    return alerts


def mark_alerts_sent(alerts: List[Dict]) -> None:
    if not alerts:
        return
    try:
        state = watchlist_store.load_monitor_state()
        ai = state.setdefault("analyst_insider_alert", {})
        # 不再按日清空 (見 check_analyst_insider 的 Bug fix): key 已含揭露日 / 月份。
        ai["date"] = clock.tpe_today_str()
        # 寫回時一併 prune — 這裡是唯一真正持久化 alerted 的地方。
        a_set = _prune_keys(ai.get("alerted"))
        for a in alerts:
            a_set.add(_alert_key(a))
        ai["alerted"] = sorted(a_set)
        state["analyst_insider_alert"] = ai
        watchlist_store.save_monitor_state(state)
    except Exception as e:
        print(f"[analyst_insider] mark fail: {e}", flush=True)


def unmark_alerts_sent(alerts: List[Dict]) -> None:
    """回滾 mark_alerts_sent — 送出失敗 / 被 daily cap 擋時呼叫, 把剛 claim 的 key 移除,
    讓下次能重試 (否則這封一天只嘗試一次, 失敗就整天收不到)."""
    if not alerts:
        return
    try:
        state = watchlist_store.load_monitor_state()
        ai = state.get("analyst_insider_alert") or {}
        a_set = set(ai.get("alerted") or [])
        for a in alerts:
            # Bug fix: 原本 analyst 用舊的兩段式 key `analyst:{sym}` 回滾, 但 mark 存的是
            # `analyst:{sym}:{period}` → 送失敗時永遠回滾不掉, 這波升評整個月都不會再推。
            # 改成跟 mark 共用同一個 _alert_key()。
            a_set.discard(_alert_key(a))
        ai["alerted"] = sorted(a_set)
        state["analyst_insider_alert"] = ai
        watchlist_store.save_monitor_state(state)
    except Exception as _ue:
        print(f"[analyst_insider] unmark fail: {_ue}", flush=True)


def analyze_with_gemini(alerts: List[Dict]) -> str:
    """對 alert 用 Gemini 分析「為什麼 + 該不該跟」. 失敗回空字串."""
    if not alerts:
        return ""
    try:
        from radar.analysis import ai_analyzer
        if not ai_analyzer.gemini_available():
            return ""
        # 只挑 top 3 給 Gemini (省 quota)
        top = alerts[:3]
        ctx_lines = ["以下美股近期出現分析師升評或內部人(CEO/CFO)大額買進, 請逐個分析:"]
        for a in top:
            if a.get("type") == "analyst_upgrade":
                ctx_lines.append(
                    f"[{a['symbol']}] 分析師升評: 上月 BUY {a['buy_ratio_prev']}% "
                    f"→ 本月 {a['buy_ratio_cur']}% (+{a['buy_ratio_change_pp']:.2f} pp)"
                )
            else:
                ctx_lines.append(
                    f"[{a['symbol']}] 內部人 {a['position']} ({a['name']}) "
                    f"買進 ${a['value']:,} ({a['shares']:,} 股 @ ${a['price']:.2f})"
                )
        prompt = (
            "\n".join(ctx_lines) +
            "\n\n請每個 2 句中文白話: (1) 可能原因 (2) 該不該跟進"
            "(BUY/觀望/AVOID). 不要列數據, 聚焦結論."
        )
        from radar.analysis.ai_analyzer import _get_model
        model = _get_model()
        if model is None:
            return ""
        resp = model.generate_content(prompt)
        text = (resp.text or "").strip() if resp else ""
        return text
    except Exception as e:
        print(f"[analyst_insider] gemini fail: {e}", flush=True)
        return ""
