"""
holiday_check.py
台股 / 美股 / 日股 / 韓股假日檢測，避免假日空跑推播。

自動化策略：
  1. 優先使用 pandas_market_calendars (社群維護，自動年度更新)
  2. 該套件失敗 / 不可用時，fallback 到寫死的清單

使用方式:
  if holiday_check.is_market_closed_today("TW"):
      print("台股休市，跳過推播")
      sys.exit(0)
"""

from __future__ import annotations

import datetime as dt
import functools
from typing import Dict, List, Optional, Set

# ---------------------------------------------------------------------------
# 嘗試載入 pandas_market_calendars (自動化來源)
# ---------------------------------------------------------------------------
try:
    import pandas_market_calendars as mcal  # type: ignore
    import pandas as pd  # noqa
    PMC_AVAILABLE = True
except Exception:
    PMC_AVAILABLE = False


def _today_tpe() -> dt.date:
    """TPE (UTC+8) 的今天日期.

    Bug fix (2026-08): 這裡原本(以及全部呼叫端)都用 `dt.date.today()`,
    在 GitHub Actions runner 上等於 UTC 日期。TPE = UTC+8, 所以 UTC 16:00-24:00
    這段 (= TPE 00:00-08:00 次日) 用 dt.date.today() 會拿到「還沒跨到的前一天」。
    這支模組的每個呼叫點 (is_market_closed_today 沒傳 today 參數時) 都會中招,
    最明確的案例: scripts/morning_brief.py 在 UTC 23:32 (= TPE 07:32 次日) 跑,
    週日 UTC 23:32 (代表週一 TPE 07:32, 正常開盤日) 時, dt.date.today() 拿到的
    是「週日」, weekday()>=5 直接誤判成「今日休市」— 導致每週一的早安推播都
    誤報「台股/美股今日休市」, 使用者可能因此以為當天不用看盤。
    改用這支 TPE 校正過的日期當預設值, 修掉這整個 root cause。
    """
    # audit #16: 統一改用 radar.core.clock (同一套時區邏輯, 不再各自 +8h)
    from radar.core import clock
    return clock.tpe_today()


def _today_et() -> dt.date:
    """美東 (ET) 的今天日期 — 判斷美股休市要用這個, 不能用 TPE 日期.

    Bug fix (2026-08, 重大): _today_tpe() 是為了修「台股在 TPE 00:00-08:00 被誤判」
    才加的, 但 is_market_closed_today() 對 **所有市場** 都套用它 —— 對美股是錯的。
    美股相關的排程落在 UTC 14:00-23:59, 加 8 小時之後 TPE 日期會【跨到隔天】:

      slot        cron (UTC)      週五觸發     TPE 日期    結果
      us_close    2 22 * * 1-5    週五 22:02   週六        weekday()>=5 → 判「休市」→ skip
      us_mid(EST) 32 16 * * 1-5   週五 16:32   週六 00:32  同上 → skip

    也就是 **每週五的美股收盤總結從來沒有送出過** (冬令時連週五的美股中盤也一起消失)。
    國定假日則是整組差一天: 感恩節前一天 (有交易) 被 skip, 感恩節當天 (休市) 反而
    推了一封「美股收盤分析」。

    ET = UTC-4 (夏令) / UTC-5 (冬令)。DST 由 clock.et_today() 透過 zoneinfo
    (America/New_York) 處理; tzdata 不可用時 clock 內有「3 月第二個週日 ~ 11 月第一個週日」規則備援。
    """
    # audit #16: 改用 radar.core.clock.et_today() (zoneinfo, 精確處理 DST 切換當天)
    from radar.core import clock
    return clock.et_today()


def _today_for_market(market: str) -> dt.date:
    """依市場選日期基準: US 用美東日期, 其餘 (TW/JP/KR) 用 TPE 日期."""
    return _today_et() if str(market).upper() == "US" else _today_tpe()


# pandas_market_calendars 的交易所 ISO 代碼
EXCHANGE_MAP = {
    "TW": "XTAI",  # Taiwan Stock Exchange (TWSE)
    "US": "NYSE",  # 紐約證交所
    "JP": "XTKS",  # 東京證交所 (JPX)
    "KR": "XKRX",  # 韓國交易所 (KRX)
}


# ---------------------------------------------------------------------------
# Fallback 假日清單 (pmc 失敗時用)
# 萬一 pmc 故障 / 沒裝，用這份保底
# ---------------------------------------------------------------------------
TW_HOLIDAYS_FALLBACK: Set[str] = {
    # 2026 (台灣證交所)
    "2026-01-01",                                                    # 元旦
    "2026-02-13", "2026-02-16", "2026-02-17", "2026-02-18",
    "2026-02-19", "2026-02-20", "2026-02-27", "2026-02-28",          # 春節+228連假
    "2026-04-03", "2026-04-06",                                       # 兒童節+清明
    "2026-05-01",                                                     # 勞動節
    "2026-06-19",                                                     # 端午節
    "2026-09-25",                                                     # 中秋節
    "2026-10-09",                                                     # 雙十節
    # 2027 — 2026-12-21 修正: 原本春節抓成 2/8~2/15 (實際 2/11 已開紅盤), 5/1 是週六
    # (勞動節改 4/30 休), 漏了 228 補假 3/1、教師節 9/28、光復節補假 10/25。
    # 依 exchange_calendars XTAI 逐日比對 + 證交所春節公告 (2/1 封關, 2/2~2/3 只辦交割不交易)。
    "2027-01-01",
    "2027-02-02", "2027-02-03", "2027-02-04", "2027-02-05",
    "2027-02-08", "2027-02-09", "2027-02-10",                          # 春節 (2/11 開紅盤)
    "2027-03-01",                                                     # 228 補假
    "2027-04-05",                                                     # 清明
    "2027-04-30",                                                     # 勞動節 (5/1 週六)
    "2027-06-09",                                                     # 端午
    "2027-09-15",                                                     # 中秋
    "2027-09-28",                                                     # 教師節
    "2027-10-11",                                                     # 雙十補假
    "2027-10-25",                                                     # 光復節
}
US_HOLIDAYS_FALLBACK: Set[str] = {
    # 2026 (NYSE)
    "2026-01-01",   # New Year
    "2026-01-19",   # MLK Day
    "2026-02-16",   # Presidents Day
    "2026-04-03",   # Good Friday
    "2026-05-25",   # Memorial Day
    "2026-06-19",   # Juneteenth
    "2026-07-03",   # Independence Day (observed)
    "2026-09-07",   # Labor Day
    "2026-11-26",   # Thanksgiving
    "2026-12-25",   # Christmas
    # 2027
    "2027-01-01",
    "2027-01-18",
    "2027-02-15",
    "2027-03-26",
    "2027-05-31",
    "2027-06-18",
    "2027-07-05",
    "2027-09-06",
    "2027-11-25",
    "2027-12-24",
}
JP_HOLIDAYS_FALLBACK: Set[str] = {
    # 2026 (東証 — JPX)
    "2026-01-01", "2026-01-02", "2026-01-03",   # 元旦休市
    "2026-01-12",                                # 成人之日
    "2026-02-11",                                # 建國記念日
    "2026-02-23",                                # 天皇誕生日
    "2026-03-20",                                # 春分之日
    "2026-04-29",                                # 昭和之日
    "2026-05-04", "2026-05-05", "2026-05-06",    # 黃金週 (5/3 落在週日)
    "2026-07-20",                                # 海之日
    "2026-08-11",                                # 山之日
    "2026-09-21", "2026-09-22", "2026-09-23",    # 敬老/秋分
    "2026-11-03",                                # 文化之日
    "2026-11-23",                                # 勤労感謝
    "2026-12-31",                                # 大納會 (年終休市)
}
KR_HOLIDAYS_FALLBACK: Set[str] = {
    # 2026 (KRX 韓國交易所)
    "2026-01-01",                                # 新年
    "2026-02-16", "2026-02-17", "2026-02-18",    # 春節 (설날)
    "2026-03-02",                                # 三一節 (3/1 落在週日 → 振替)
    "2026-05-01",                                # 勞動節 ← 之前漏了
    "2026-05-05",                                # 어린이날
    "2026-05-25",                                # 釋迦誕辰 (依國曆變動)
    "2026-06-03",                                # 地方選舉日 (4 年一次)
    "2026-06-06",                                # 顯忠日
    "2026-08-17",                                # 光復節振替
    "2026-09-24", "2026-09-25", "2026-09-26",    # 추석
    "2026-10-05",                                # 開天節振替
    "2026-10-09",                                # 한글날
    "2026-12-25",                                # 聖誕節
    "2026-12-31",                                # 年終休市
}

# 2026-11 補齊 (與 exchange_calendars 4.13 的 XTAI / XTKS / XKRX 逐日比對):
#  - TW 2026: 春節前封關 2/12、2025 年修法新增的教師節 9/28、光復節補假 10/26、行憲紀念日 12/25。
#    (TW 2027 證交所尚未公告, 不臆測; pmc 正常時以 pmc 為準。)
#  - JP: 2026 體育之日 10/12 + 2027 全年 (日本假日依固定規則, 可預先排定)。
#  - KR: 2027 全年 (春節 / 中秋依農曆)。
TW_HOLIDAYS_FALLBACK |= {"2026-02-12", "2026-09-28", "2026-10-26", "2026-12-25"}
JP_HOLIDAYS_FALLBACK |= {
    "2026-10-12",
    "2027-01-01", "2027-01-11", "2027-02-11", "2027-02-23", "2027-03-22", "2027-04-29",
    "2027-05-03", "2027-05-04", "2027-05-05", "2027-07-19", "2027-08-11", "2027-09-20",
    "2027-09-23", "2027-10-11", "2027-11-03", "2027-11-23", "2027-12-31",
}
KR_HOLIDAYS_FALLBACK |= {
    "2027-01-01", "2027-02-08", "2027-02-09", "2027-03-01", "2027-05-05", "2027-05-13",
    "2027-08-16", "2027-09-14", "2027-09-15", "2027-09-16", "2027-10-04", "2027-10-11",
    "2027-12-27", "2027-12-31",
}

# 行事曆套件沒有、但確定不交易的日子 (優先於 pmc)。
# 春節封關後「只辦結算交割」的日子 exchange_calendars 會當成交易日。
EXTRA_CLOSED: Dict[str, Set[str]] = {
    "TW": {"2027-02-02", "2027-02-03"},
}

_OVERRIDE_TTL_SEC = 300
_override_cache: Dict[str, object] = {"ts": 0.0, "data": {}}


def _manual_closed_days(market: str) -> Set[str]:
    """用戶在 Telegram 用 /closed 標記的停市日 (颱風假等臨時停市, 行事曆不會有)。
    存在 monitor_state["market_closed_override"] = {"TW": ["YYYY-MM-DD", ...]}; 5 分鐘快取。
    讀不到 state 一律當沒有 (不能因為這個讓整個系統以為休市)。"""
    import time as _t
    now = _t.time()
    if now - float(_override_cache["ts"]) > _OVERRIDE_TTL_SEC:
        data: dict = {}
        try:
            from radar.core import watchlist_store
            raw = (watchlist_store.load_monitor_state() or {}).get("market_closed_override")
            if isinstance(raw, dict):
                data = raw
        except Exception as e:
            print(f"[holiday_check] 讀手動停市標記失敗 (當作沒有): {e}", flush=True)
            data = {}
        _override_cache.update({"ts": now, "data": data})
    days = (_override_cache["data"] or {}).get(market.upper()) or []
    return {str(d) for d in days} if isinstance(days, list) else set()


def set_manual_closed(market: str, date_str: str, closed: bool = True) -> List[str]:
    """新增 / 取消一個手動停市日, 回傳該市場目前的清單 (只保留今天以後)。"""
    from radar.core import watchlist_store
    st = watchlist_store.load_monitor_state() or {}
    ov = st.get("market_closed_override")
    if not isinstance(ov, dict):
        ov = {}
    m = market.upper()
    today = _today_for_market(m).strftime("%Y-%m-%d")
    days = {str(d) for d in (ov.get(m) or []) if str(d) >= today}
    if date_str == "all" and not closed:
        days = set()
    elif closed:
        days.add(date_str)
    else:
        days.discard(date_str)
    ov[m] = sorted(days)
    st["market_closed_override"] = ov
    watchlist_store.save_monitor_state(st, immediate=True)
    _override_cache.update({"ts": 0.0, "data": {}})
    return ov[m]


_FALLBACK_MAP = {
    "TW": TW_HOLIDAYS_FALLBACK,
    "US": US_HOLIDAYS_FALLBACK,
    "JP": JP_HOLIDAYS_FALLBACK,
    "KR": KR_HOLIDAYS_FALLBACK,
}


# ---------------------------------------------------------------------------
# 自動化檢測 (有 cache，避免重複呼叫)
# ---------------------------------------------------------------------------
@functools.lru_cache(maxsize=512)
def _is_open_via_pmc(exchange_code: str, date_str: str) -> Optional[bool]:
    """用 pandas_market_calendars 查指定日期該交易所是否開盤.
    回傳 True/False，無法判斷則 None.
    """
    if not PMC_AVAILABLE:
        return None
    try:
        import pandas as pd
        cal = mcal.get_calendar(exchange_code)
        target = pd.Timestamp(date_str)
        schedule = cal.schedule(start_date=target, end_date=target)
        return not schedule.empty
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 對外 API
# ---------------------------------------------------------------------------
def is_market_closed_today(market: str, today: Optional[dt.date] = None) -> bool:
    """檢查當日 market 是否休市.
    market: 'TW' | 'US' | 'JP' | 'KR'

    today 沒傳時, 依 market 選日期基準 (見 _today_for_market):
      TW / JP / KR → TPE 日期 (避免 TPE 00:00-08:00 被誤判成前一天)
      US           → 美東日期 (避免 UTC 14:00-24:00 的美股排程被加成台北的隔天,
                       導致每週五的美股推播被當成「週六休市」整個 skip)
    """
    if today is None:
        today = _today_for_market(market)

    # 1. 週末直接 True
    if today.weekday() >= 5:
        return True

    market_upper = market.upper()
    date_str = today.strftime("%Y-%m-%d")

    # 1b. 行事曆沒有的停市 (春節只辦交割日 / 颱風假手動標記)
    if date_str in EXTRA_CLOSED.get(market_upper, set()):
        return True
    if date_str in _manual_closed_days(market_upper):
        return True

    # 2. 優先 pandas_market_calendars 自動判斷
    exchange = EXCHANGE_MAP.get(market_upper)
    if exchange:
        result = _is_open_via_pmc(exchange, date_str)
        if result is not None:
            return not result  # pmc 說「open=True」→ 「closed=False」

    # 3. Fallback 到寫死清單
    return date_str in _FALLBACK_MAP.get(market_upper, set())


def market_status_summary(today: Optional[dt.date] = None) -> dict:
    """回傳所有市場的開休市狀態 (debug 用).

    today 不傳時讓每個市場各自用自己的日期基準 (US 用美東, 其餘用 TPE);
    有傳就一律用指定日期 (方便測試特定日子)。
    """
    return {
        market: ("休市" if is_market_closed_today(market, today) else "開盤")
        for market in EXCHANGE_MAP.keys()
    }


def get_data_source_info() -> str:
    """回傳目前實際使用的資料源 (debug 用)."""
    return (
        f"pandas_market_calendars: {'✓ 自動化' if PMC_AVAILABLE else '✗ 未安裝 → 使用寫死 fallback'}"
    )
