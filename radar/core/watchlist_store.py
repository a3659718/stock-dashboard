"""
watchlist_store.py
自選股持久化 + monitor state 管理。

儲存策略:
  1. 優先 Google Sheets (跨環境共享, 永久保存)
  2. Fallback: local JSON (Streamlit Cloud / GitHub Actions ephemeral)

資料格式:
  watchlist.json: [{stock_id, name, market, entry_price, added_date}, ...]
  monitor_state.json: {
    "watchlist_alerts": {stock_id: {last_pct: int, base_price: float}},
    "index_alerts": {symbol: {last_level: float, last_direction: str}},
    "crypto_alerts": {symbol: {last_pct: float, base_price: float, base_date: str}},
  }
"""

from __future__ import annotations

from radar.core import market_code as _mcode  # 代號 → TW / US (6 碼 / 帶字母的 ETF)
import copy
import datetime as dt
import json
import os
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, List, Optional

import streamlit as st

from radar.data import data_sources as ds


WATCHLIST_FILE = Path("watchlist.json")
MONITOR_STATE_FILE = Path("monitor_state.json")
MAX_WATCHLIST = 15


# ===================================================================
# I1 fix: 批次 state I/O (避免每 check 都打 GSheet API 一次)
# ===================================================================
# 預設 mode: load_monitor_state / save_monitor_state 各打一次 GSheet (4 reads + 6 writes/tick)
# 批次 mode (in batched_state_writes() context):
#   - 第一次 load 從 GSheet 抓, 之後從 cache 拿
#   - save 只更新 cache, 不立即 GSheet write
#   - context 結束時 atomic flush 一次 GSheet write
# = 從每 tick ~10 個 GSheet API call 降到 2 個 (1 read + 1 write)
_BATCH_MODE = False
_BATCH_CACHE: Optional[Dict] = None
_BATCH_DIRTY = False
# Bug fix: batch mode 下 _BATCH_CACHE 是「進入 batch 時的整份 state 快照 + 本次改動」,
# 直接整包丟給 _flush_state 會讓它的 top-level shallow merge 把「monitor 執行期間其他
# workflow 寫入的 key」全部回捲到快照時的值。留一份原始快照, close 時只 flush 真的改過的
# top-level key (詳見 close_batched_state)。
_BATCH_ORIG: Optional[Dict] = None


@contextmanager
def batched_state_writes():
    """Context manager 版 (給可以 indent 的新 code 用).

    在 context 內: load 共享 cache, save 只更新 cache, 不立即寫 GSheet.
    Context 結束時一次性 flush.

    For existing code with deep nested try/except/return, use open_batched_state()
    + close_batched_state() + try/finally 的 pattern.
    """
    open_batched_state()
    try:
        yield
    finally:
        close_batched_state()


def open_batched_state() -> None:
    """開啟 batched mode. 必須跟 close_batched_state 配對 (用 try/finally 保護)."""
    global _BATCH_MODE, _BATCH_CACHE, _BATCH_DIRTY, _BATCH_ORIG
    if _BATCH_MODE:
        # 巢狀 open — 已在 batch 內, no-op
        return
    _BATCH_MODE = True
    _BATCH_CACHE = None
    _BATCH_ORIG = None
    _BATCH_DIRTY = False


def close_batched_state() -> None:
    """關閉 batched mode + flush 已修改的 state. Idempotent (重複呼叫 OK)."""
    global _BATCH_MODE, _BATCH_CACHE, _BATCH_DIRTY, _BATCH_ORIG
    if not _BATCH_MODE:
        return  # 不在 batch 內 (重複呼叫 / 沒開過)
    _BATCH_MODE = False
    if _BATCH_DIRTY and _BATCH_CACHE is not None:
        try:
            # Bug fix: 原本把整份 _BATCH_CACHE 丟進 _flush_state。_BATCH_CACHE 是 monitor
            # 啟動瞬間的整份 state 快照 (load 時 deepcopy) 加上本次改動, 而 _flush_state 的
            # merge 是 top-level shallow「我們手上的 key 覆蓋持久化版本」→ 等於把 monitor
            # 執行期間其他 workflow 寫入的 top-level key 全部回捲到啟動時的值 (只有
            # slot_dedup 因為 union 特例倖存)。monitor 單次可達數分鐘, 與 tw_close 15:03 /
            # pre_market / tw_foreign_chips 重疊時, secondary_push_cap 的每日計數、
            # alert_dedup、strong_stock_alert[today]、holdings_tracker 的 fired_date
            # 都會被回滾 → 推播超過每日上限、同一則重複推。
            # 改成只 flush「本次真的改過的 top-level key」, 其餘交給 merge 保留持久化版本。
            # 註: 沒改過的 key 這次就不會被 _prune_date_keys 清 —— 體積防線改由下一次
            #     非 batch 寫入 (或下次真的改到那個 key 時) 處理, 不影響正確性。
            _payload = _BATCH_CACHE
            if isinstance(_BATCH_ORIG, dict):
                _payload = {k: v for k, v in _BATCH_CACHE.items()
                            if k not in _BATCH_ORIG or _BATCH_ORIG.get(k) != v}
            if _payload:
                _flush_state(_payload)
            else:
                print("[watchlist_store] batched flush: 無實際變更, 略過寫入", flush=True)
        except Exception as _e:
            print(f"[watchlist_store] batched flush failed: {_e}", flush=True)
    _BATCH_CACHE = None
    _BATCH_ORIG = None
    _BATCH_DIRTY = False


def _read_persisted_raw() -> Dict:
    """直接從 backend 讀目前持久化的 monitor_state (不碰 batch cache) — 給 _flush_state merge 用."""
    sheet = _get_sheet("monitor_state")
    if sheet is not None:
        import time as _time
        _last_err = None
        for _attempt in range(3):  # 讀取額度偶發失敗 → 退避重試, 避免一次失敗就略過寫入 (claim 遺失)
            try:
                cell = sheet.acell("A1").value
                return json.loads(cell) if cell else {}  # 空的 = 讀成功但真的沒資料
            except Exception as e:
                _last_err = e
                if _attempt < 2:
                    _time.sleep(1 + _attempt)
        if _last_err is not None:
            e = _last_err
            # Bug fix: 原本讀失敗 (Sheets 讀取額度 60/分 很容易撞到) 回 {} = 「什麼都沒存」,
            # merge 被略過, 只帶「改過的 key」的 payload 直接整格覆寫 A1 → slot_dedup / signals /
            # 每日上限全被抹掉。回 None 讓 _flush_state 知道「不確定」, 不去覆寫 Sheets。
            print(f"[watchlist_store] 讀取持久化 monitor_state 失敗: {e}", flush=True)
            return None
    if MONITOR_STATE_FILE.exists():
        try:
            return json.loads(MONITOR_STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


# ---------------------------------------------------------------------------
# monitor_state 體積防線 (2026-09-20)
# ---------------------------------------------------------------------------
# 背景: 整份 monitor_state 以一個 JSON 字串存在 Google Sheet 的「單一儲存格」(A1),
# 而 Google Sheets 單格上限是 50,000 字元。state 裡有 5 個「以日期當 key」的累積器
# 完全沒有任何清理, 每個交易日各長一個 key:
#     tx_futures_alert[YYYY-MM-DD]              (tx_futures_alert.py:267)
#     strong_stock_alert[YYYY-MM-DD]            (strong_stock_alert.py:293)
#     intraday_strong_alert[YYYY-MM-DD]         (strong_stock_alert.py:533)
#     intraday_weak_alert[YYYY-MM-DD]           (short_candidates.py:244)
#     trump_policy_alert.daily_count[YYYY-MM-DD](trump_policy_alert.py:632)
# 再加上原本用 indent=2 序列化 (實測比 compact 大 ~40%), 估算約 500 字元/交易日 →
# 一年 ~12 萬字元 → 幾個月內就會撐爆 50,000。
#
# 撐爆後的失效模式才是真正危險的地方: update_acell 拋例外只被 except 印一行 log,
# 但「讀取」仍然成功 (A1 還留著最後一份合法 blob) → 全系統從此讀到一份凍結的 state:
#   - push_cap 每次看到 date 不符 → 重置 count=0 → 每日推播上限等於取消
#   - slot_dedup / alert_dedup 凍結 → 備援 cron 與跨類去重各自重推
# 也就是「某一天開始被推播洗版, 而 log 裡只有一行 gsheets update failed」。
#
# 這裡集中處理三件事, 讓它不再是靜默失敗:
#   1. 緊湊序列化 (separators) — 對現況實測省 ~29%, 日期 key 越多省越多
#   2. 泛用 prune — 掃出所有「YYYY-MM-DD」形狀的 key 依保留天數清掉 (含未來新增的)
#   3. 體積告警 — 超過軟門檻就大聲印出來, 不要等它撞上硬上限
_STATE_SOFT_LIMIT = 35000      # 超過就告警
_STATE_HARD_LIMIT = 50000      # Google Sheets 單格硬上限
_DATE_KEY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# 保留天數例外 — 跟該模組自己的邏輯一致 (holdings_tracker 自己就留 60 天給準確率統計)
_PRUNE_RETENTION_DAYS = {"holdings_tracker.predictions": 60}
_PRUNE_DEFAULT_DAYS = 21


def _prune_date_keys(state: Dict) -> int:
    """清掉 state 裡所有「以日期當 key」且過期的項目, 回傳清掉幾個。

    只處理深度 1 與 2 (state[k] 或 state[k][k2] 本身是 {日期: ...} 的 dict),
    其餘結構一概不動。日期以 TPE 為準 (與各模組寫入時一致)。
    這支是泛用的 — 日後任何新模組再開一個日期累積器, 不必改這裡就會被涵蓋。
    """
    removed = 0
    today = (dt.datetime.utcnow() + dt.timedelta(hours=8)).date()

    def _prune_one(d: Dict, path: str) -> int:
        keys = [k for k in d.keys() if isinstance(k, str) and _DATE_KEY_RE.match(k)]
        if not keys:
            return 0
        days = _PRUNE_RETENTION_DAYS.get(path, _PRUNE_DEFAULT_DAYS)
        cutoff = (today - dt.timedelta(days=days)).strftime("%Y-%m-%d")
        cnt = 0
        for k in keys:
            if k < cutoff:
                d.pop(k, None)
                cnt += 1
        return cnt

    for k, v in list(state.items()):
        if not isinstance(v, dict):
            continue
        removed += _prune_one(v, k)
        for k2, v2 in list(v.items()):
            if isinstance(v2, dict):
                removed += _prune_one(v2, f"{k}.{k2}")
    return removed


def _shrink_to_fit(state: Dict, blob: str) -> str:
    """體積超過軟上限時, 依序裁掉「最不重要的舊資料」直到塞得進 Google Sheets 單格。

    Bug fix: signals 上限 2000 筆 (~330 字/筆 ≈ 66 萬字)、push_history 500 筆 (~100 字/筆),
    都遠大於單格 5 萬字上限。一旦超過, Sheets 寫入失敗但讀取仍成功 → 去重表 / 每日上限凍結在
    舊值 → 推播洗版。寧可少留一點歷史, 也要讓去重狀態寫得進去。
    裁切順序: push_history → cron_runs → 已驗收 signals (舊的先) → 未驗收 signals (舊的先)。
    註 (2026-11): signals 平常已改存獨立的 "signals" worksheet (見 load_signal_records), blob 裡
    只剩「signals sheet 不可用時的 fallback 寫入」, 下次 sheet 可用時會被搬走; 這裡的裁切保留
    給那種情況與舊資料。
    """
    def _size() -> int:
        return len(json.dumps(state, ensure_ascii=False, separators=(",", ":")))

    trimmed = []
    for key, keep in (("push_history", 150), ("cron_runs", 50)):
        v = state.get(key)
        if isinstance(v, list) and len(v) > keep:
            state[key] = v[-keep:]
            trimmed.append(f"{key} {len(v)}→{keep}")
    size = _size()
    sig = state.get("signals")
    if size > _STATE_SOFT_LIMIT and isinstance(sig, list) and sig:
        n0 = len(sig)
        for want_pending in (False, True):  # 先丟已驗收, 不夠再丟最舊的未驗收
            while size > _STATE_SOFT_LIMIT:
                idx = next((i for i, r in enumerate(sig)
                            if isinstance(r, dict) and ((r.get("hit") is None) == want_pending)), None)
                if idx is None:
                    break
                drop = max(1, len(sig) // 20)  # 一次丟 5%, 避免逐筆重算
                removed = 0
                i = idx
                while i < len(sig) and removed < drop:
                    r = sig[i]
                    if isinstance(r, dict) and ((r.get("hit") is None) == want_pending):
                        sig.pop(i)
                        removed += 1
                    else:
                        i += 1
                size = _size()
        trimmed.append(f"signals {n0}→{len(sig)}")
    if trimmed:
        print(f"[watchlist_store] monitor_state 體積防線: {', '.join(trimmed)} (現 {size} 字元)", flush=True)
    return json.dumps(state, ensure_ascii=False, separators=(",", ":"))


def _flush_state(state: Dict) -> bool:
    """實際寫入 state (本地檔案 + GSheet). 跟舊版 save_monitor_state 邏輯相同.

    Bug fix (lost-update): 各模組各自管自己的 top-level key (push_cap→secondary_push_cap /
    push_dedup→slot_dedup / alert_priority→alert_dedup …), 但原本每次都「整包覆寫」, 後寫的
    會蓋掉前一個模組/另一個併發 runner 剛寫的 key → 去重表/每日上限/計數器無聲遺失 → 重複或漏推。
    這裡寫入前先讀回目前持久化的版本, 做 shallow top-level merge: 我們手上的 key 覆蓋, 其餘保留。
    monitor_state 沒有任何「刪頂層 key」的用法 (刪除都在子 dict 內), 故 merge 安全。
    註: 仍非真正的鎖, 同一 key 的併發更新 (e.g. 兩個 runner 同時 +1 計數) 仍可能 last-writer-wins;
        但「不同 key 互相覆蓋」這個主要 lost-update 已消除。
    """
    _skip_sheet_write = False
    try:
        persisted = _read_persisted_raw()
        if persisted is None:
            _skip_sheet_write = True
            persisted = {}
            if MONITOR_STATE_FILE.exists():
                try:
                    persisted = json.loads(MONITOR_STATE_FILE.read_text(encoding="utf-8"))
                except Exception:
                    persisted = {}
        if isinstance(persisted, dict) and persisted:
            merged = dict(persisted)
            merged.update(state)  # 我們的 top-level key 覆蓋, 其餘 (別人寫的) 保留
            # 併發安全 (slot_dedup): 這個 key 只會「新增 claim + prune 舊的」, 沒有語意刪除,
            # 所以兩個 runner 的 claim 用 union 合併 (同 slot 取較新 ISO 時間) → 不會因 last-writer-wins
            # 丟掉對方剛寫的 dedup claim (那會導致同一 slot 被重複推播)。其餘 key 維持 shallow merge。
            try:
                _pd_a = persisted.get("slot_dedup") or {}
                _pd_b = state.get("slot_dedup") or {}
                if isinstance(_pd_a, dict) and isinstance(_pd_b, dict) and (_pd_a or _pd_b):
                    _u = dict(_pd_a)
                    for _k, _v in _pd_b.items():
                        if _k not in _u or str(_v) > str(_u[_k]):  # 同格式 ISO 字串比大小 = 比時間
                            _u[_k] = _v
                    # 聯集之後再清一次超過 1 天的 claim (2026-12-15): 以前只在寫入方清,
                    # 聯集又把雲端那份的舊 key (tw_open@日期 這種一天一個) 加回來 → 只增不減,
                    # 約 60 天撐到 4 萬字, 超過 Sheets 單格上限後去重 / 每日上限全部凍結。
                    from radar.core import push_dedup as _pdm
                    merged["slot_dedup"] = _pdm._prune(_u)
            except Exception:
                pass
            # gemini_usage: 每個 run 寫自己的紀錄, 兩個 run 同時存檔時取聯集 (否則會少算一次)
            if "gemini_usage" in state and "gemini_usage" in persisted:
                try:
                    from radar.core import system_health as _sh
                    merged["gemini_usage"] = _sh.merge_gemini_usage(persisted.get("gemini_usage"),
                                                                   state.get("gemini_usage"))
                except Exception as _ge:
                    print(f"[watchlist_store] gemini_usage merge skipped: {_ge}", flush=True)
            # push_history / cron_runs 是只會 append 的紀錄 → 併發的兩個 run 各自加的都要留下
            # (原本 last-writer-wins: 晚到的 monitor flush 會蓋掉同時段準時推播寫的紀錄)。
            for _lk in ("push_history", "cron_runs"):
                try:
                    _la = persisted.get(_lk) or []
                    _lb = state.get(_lk) or []
                    if isinstance(_la, list) and isinstance(_lb, list) and _la and _lb:
                        _seen, _ul = set(), []
                        for _it in _la + _lb:
                            _key = json.dumps(_it, sort_keys=True, ensure_ascii=False)
                            if _key not in _seen:
                                _seen.add(_key)
                                _ul.append(_it)
                        _ul.sort(key=lambda x: str(x.get("ts", "")) if isinstance(x, dict) else "")
                        merged[_lk] = _ul
                except Exception as _ue:
                    print(f"[watchlist_store] {_lk} union merge skipped: {_ue}", flush=True)
            state = merged
    except Exception as _me:
        print(f"[watchlist_store] monitor_state merge skip (non-fatal): {_me}", flush=True)
    # 體積防線 (見上方 _prune_date_keys 的說明): 先清過期日期 key, 再緊湊序列化。
    try:
        _pruned = _prune_date_keys(state)
        if _pruned:
            print(f"[watchlist_store] monitor_state prune: 清掉 {_pruned} 個過期日期 key",
                  flush=True)
    except Exception as _pe:
        print(f"[watchlist_store] monitor_state prune skip (non-fatal): {_pe}", flush=True)
    # separators 去掉 indent 的空白 — 同樣內容, 對現況實測省 ~29%。
    # (要人眼看 monitor_state.json 時用 `python -m json.tool monitor_state.json`)
    blob = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    if len(blob) > _STATE_SOFT_LIMIT:
        blob = _shrink_to_fit(state, blob)
    if len(blob) > _STATE_SOFT_LIMIT:
        print(f"[watchlist_store] ⚠️ monitor_state 已達 {len(blob)} 字元 / 上限 "
              f"{_STATE_HARD_LIMIT} (Google Sheets 單格)。超過上限後 GSheet 寫入會失敗而"
              f"讀取仍成功 → 去重表與每日上限會凍結在舊值, 症狀是推播洗版。"
              f"請檢查是哪個 key 在長大。", flush=True)
    try:
        _atomic_write_text(MONITOR_STATE_FILE, blob)
    except Exception as _e:
        print(f"[watchlist_store] monitor_state local write failed: {_e}", flush=True)
    sheet = None if _skip_sheet_write else _get_sheet("monitor_state")
    if _skip_sheet_write:
        print("[watchlist_store] ⚠️ 無法讀回 Sheets 上的 state → 本次不覆寫 Sheets (避免用不完整的資料蓋掉)",
              flush=True)
    if sheet is not None:
        try:
            # Bug fix: 原本 clear() 再 update_acell, 中間有空窗, 併發 reader 會讀到空 → state 當預設值
            #          (去重表/每日上限瞬間被當成清空). update_acell 本就會整格覆寫, clear() 多餘且有害, 移除.
            sheet.update_acell("A1", blob)
        except Exception as _e:
            print(f"[watchlist_store] monitor_state gsheets update failed: {_e}", flush=True)
            return False
    return not _skip_sheet_write


def _atomic_write_text(path: Path, blob: str) -> None:
    """Atomic 寫入 — 寫到 .tmp 後 os.replace, 防併發 cron 互相覆蓋.

    GH Actions cron 啟動有 ~30s 抖動, monitor (每 30 min) + tw_close (07:00 UTC)
    可能在同分鐘觸發. 用 rename 的 atomic 性, 確保不會看到半寫狀態.
    """
    import tempfile
    parent = path.parent if str(path.parent) else Path(".")
    parent.mkdir(parents=True, exist_ok=True)
    # mkstemp 在同 dir 才能 atomic rename (跨 fs 會 fall back 到 copy)
    fd, tmp_str = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(blob)
            try:
                f.flush()
                os.fsync(f.fileno())
            except Exception:
                pass
        os.replace(tmp_str, str(path))
    except Exception:
        # 寫失敗 — 清掉 tmp
        try:
            os.unlink(tmp_str)
        except Exception:
            pass
        raise


# ---------------------------------------------------------------------------
# Watchlist (15 檔上限)
# ---------------------------------------------------------------------------
def sheets_configured() -> bool:
    return bool(ds._secret("GCP_SERVICE_ACCOUNT_JSON") and ds._secret("GOOGLE_SHEETS_ID"))


def read_sheet_records(get_sheet, tag: str, attempts: int = 3) -> tuple:
    """讀整張表 → (狀態, rows)。狀態: "ok" / "none" (沒設定 Sheets) / "error" (有設定但讀不到)。

    Bug fix (2026-12-23): 原本讀失敗 (429 / 逾時) 被吞掉、退回本機檔 (雲端重啟後不存在) 當成
    空清單, 接著新增 / 刪除一檔就把整張表覆寫成只剩那一檔 → 自選股 / 持倉全部消失。
    現在編輯前一定要先確定讀到了, 讀不到就不寫。
    """
    import time as _time
    err = None
    for i in range(attempts):
        try:
            sheet = get_sheet()
            if sheet is not None:
                return "ok", sheet.get_all_records(numericise_ignore=["all"])  # 保留 0050 前導零
            if not sheets_configured():
                return "none", []
            err = "無法連線到 Google Sheets"
        except Exception as e:
            err = e
        if i < attempts - 1:
            _time.sleep(1 + i)
    print(f"[watchlist_store] {tag} 讀取失敗: {err}", flush=True)
    return "error", []


def write_sheet_records(get_sheet, tag: str, cols: List[str], items: List[Dict], max_rows: int) -> bool:
    """寫整張表; 沒設定 Sheets 算成功 (只存本機), 有設定但寫不進去回 False。"""
    import time as _time
    err = None
    for i in range(3):
        try:
            sheet = get_sheet()
            if sheet is not None:
                _write_sheet_grid(sheet, cols, items, max_rows)
                return True
            if not sheets_configured():
                return True
            err = "無法連線到 Google Sheets"
        except Exception as e:
            err = e
        if i < 2:
            _time.sleep(1 + i)
    print(f"[watchlist_store] {tag} 寫入失敗: {err}", flush=True)
    return False


def _load_local_watchlist() -> List[Dict]:
    if WATCHLIST_FILE.exists():
        try:
            data = json.loads(WATCHLIST_FILE.read_text(encoding="utf-8"))
            return [_normalize_item(d) for d in data][:MAX_WATCHLIST]
        except Exception as e:
            print(f"[watchlist_store] 本機自選股讀取失敗: {e}", flush=True)
    return []


def _load_watchlist_for_edit() -> Optional[List[Dict]]:
    """編輯用: 讀不到雲端資料回 None (呼叫端必須放棄存檔)。"""
    status, data = read_sheet_records(lambda: _get_sheet("watchlist"), "watchlist")
    if status == "error":
        return None
    if data:
        return [_normalize_item(d) for d in data][:MAX_WATCHLIST]
    return _load_local_watchlist()


def load_watchlist() -> List[Dict]:
    """讀取自選股 (顯示用). 優先 Google Sheets, fallback local JSON."""
    status, data = read_sheet_records(lambda: _get_sheet("watchlist"), "watchlist", attempts=2)
    if data:
        return [_normalize_item(d) for d in data][:MAX_WATCHLIST]
    return _load_local_watchlist()


def load_watchlist_ids(market: Optional[str] = None) -> List[str]:
    """只取自選股的「代號字串」清單 — 給所有 alert 模組掃描 universe 用。

    為什麼要有這支 (2026-08 修正):
      load_watchlist() 回的是 dict 陣列 ({"stock_id","name","market",...}), 但 8 個 alert 模組
      都把它當成「代號字串陣列」直接用, 兩種壞法都是靜默的:
        (a) str(dict) → "{'STOCK_ID': '6669', ...}", .isdigit() 為 False → 被當美股代號丟給
            yfinance, 必然抓不到;
        (b) list(dict.fromkeys(universe + wl)) → TypeError: unhashable type: 'dict',
            被外層 except 吞掉 → 整份自選股靜靜消失, log 完全沒有痕跡。
      結果是使用者加進自選股的標的, 量爆/籌碼/新聞/突破/強弱勢/大盤警報全都沒真的掃到。
      統一走這支, 之後新增模組也不會再踩到同一個坑。

    market: "TW" / "US" → 只回該市場; None → 全部。
      市場判定優先用 item 自己的 market 欄位, 沒有才退回「純數字 = 台股」的猜法。
    """
    out: List[str] = []
    for item in (load_watchlist() or []):
        try:
            if isinstance(item, dict):
                sid = str(item.get("stock_id", "")).strip().upper()
                mkt = str(item.get("market", "")).strip().upper()
            else:
                # 相容: 萬一哪天來源退化成字串陣列
                sid = str(item).strip().upper()
                mkt = ""
            if not sid:
                continue
            if not mkt:
                mkt = _mcode.detect_market(sid)
            if market and mkt != str(market).strip().upper():
                continue
            if sid not in out:
                out.append(sid)
        except Exception:
            continue
    return out


def _write_sheet_grid(sheet, cols: List[str], items: List[Dict], max_rows: int) -> None:
    """單次 update() 覆寫整張表 (含 header), 完全不呼叫 clear().

    Bug fix (race condition): 原本 save_watchlist/save_holdings 是 sheet.clear()
    後逐列 append_row() — clear 跟寫完之間有空窗, 若這時另一個 Streamlit session
    或 cron 剛好 load_watchlist()/load_holdings(), 會讀到清空後、尚未寫完的表,
    把使用者的自選股/持倉當成空清單; 若 append_row 迴圈中途因網路逾時 / API
    額度失敗而中斷, 表上會永久留下清空且不完整的資料, 直到下次成功儲存為止。
    改法: 把資料 pad 到固定的 max_rows (含 header), 一次 update() 整個範圍覆寫,
    跟 monitor_state._flush_state 的修法一致 — 沒有任何「先清空」的中間狀態,
    舊資料多出的列也會被這次的空白列一起蓋掉, 不會殘留。
    """
    header = list(cols)
    rows = [header] + [[str(d.get(c, "")) for c in cols] for d in items]
    n_cols = len(cols)
    total_rows = max_rows + 1  # +1 for header row
    while len(rows) < total_rows:
        rows.append([""] * n_cols)
    last_col = chr(ord("A") + n_cols - 1)
    range_name = f"A1:{last_col}{total_rows}"
    sheet.update(values=rows, range_name=range_name)


def save_watchlist(items: List[Dict]) -> bool:
    """儲存自選股. 同步到 Sheets + local."""
    items = items[:MAX_WATCHLIST]
    items = [_normalize_item(d) for d in items]

    # 先寫 Sheets: 失敗就回 False, 本機檔也不動 (否則畫面說「已新增」, 重新整理又不見)
    cols = ["stock_id", "name", "market", "entry_price", "added_date"]
    if not write_sheet_records(lambda: _get_sheet("watchlist"), "watchlist", cols, items, MAX_WATCHLIST):
        return False
    try:
        _atomic_write_text(
            WATCHLIST_FILE,
            json.dumps(items, ensure_ascii=False, indent=2),
        )
    except Exception as _e:
        print(f"[watchlist_store] local write failed: {_e}", flush=True)
        return sheets_configured()
    return True


def add_to_watchlist(stock_id: str, name: str = "", market: str = "TW",
                      entry_price: Optional[float] = None) -> bool:
    """加 1 檔. 已存在則更新. 回 False = 已滿, 或 Google Sheets 讀寫失敗 (原清單不動)."""
    items = _load_watchlist_for_edit()
    if items is None:
        return False
    sid = str(stock_id).strip().upper()
    if not sid:
        return False
    # 已存在則更新
    found = False
    for i in items:
        if str(i.get("stock_id", "")).upper() == sid:
            i["name"] = name or i.get("name", "")
            if entry_price is not None:
                i["entry_price"] = entry_price
            found = True
            break
    if not found:
        if len(items) >= MAX_WATCHLIST:
            return False  # 滿了
        items.append({
            "stock_id": sid,
            "name": name,
            "market": market.upper(),
            "entry_price": entry_price,
            "added_date": (dt.datetime.utcnow() + dt.timedelta(hours=8)).date().strftime("%Y-%m-%d"),
        })
    return save_watchlist(items)


def remove_from_watchlist(stock_id: str) -> bool:
    items = _load_watchlist_for_edit()
    if items is None:
        return False
    sid = str(stock_id).strip().upper()
    items = [i for i in items if str(i.get("stock_id", "")).upper() != sid]
    if not save_watchlist(items):
        return False
    # 同時清掉這檔的 alert state
    state = load_monitor_state()
    if "watchlist_alerts" in state and sid in state["watchlist_alerts"]:
        del state["watchlist_alerts"][sid]
        save_monitor_state(state)
    return True


def _normalize_item(d: Dict) -> Dict:
    out = {
        "stock_id": str(d.get("stock_id", "")).strip().upper(),
        "name": str(d.get("name", "")).strip(),
        "market": str(d.get("market", "TW")).strip().upper(),
        "entry_price": d.get("entry_price"),
        "added_date": str(d.get("added_date", "")).strip(),
    }
    try:
        out["entry_price"] = float(out["entry_price"]) if out["entry_price"] not in (None, "") else None
    except Exception:
        out["entry_price"] = None
    return out


# ---------------------------------------------------------------------------
# Monitor state
# ---------------------------------------------------------------------------
# 每次 load 回傳的 dict → 載入當下的快照。save 時只寫「這個呼叫端真的改過的 top-level key」。
# Bug fix (stale snapshot rollback): 呼叫端常見模式是 load → 做事 (期間 send_message 會寫
# secondary_push_cap / push_history, alert_priority 會寫 alert_dedup …) → save(整包舊 state)。
# 原本整包覆寫 → 中間別的模組剛寫的 key 全部被回滾 (每日推播上限不計數、跨類去重失效)。
_LOAD_SNAPSHOTS: Dict[int, tuple] = {}
_LOAD_SNAPSHOTS_MAX = 64


def _remember_snapshot(state: Dict) -> Dict:
    if isinstance(state, dict):
        _LOAD_SNAPSHOTS[id(state)] = (state, copy.deepcopy(state))  # 持有物件參考, id 不會被重用
        while len(_LOAD_SNAPSHOTS) > _LOAD_SNAPSHOTS_MAX:
            _LOAD_SNAPSHOTS.pop(next(iter(_LOAD_SNAPSHOTS)))
    return state


def _changed_keys(state: Dict) -> Optional[Dict]:
    """state 若是 load_monitor_state() 回傳的物件 → 回傳改過的 top-level key; 否則 None (整包寫)。

    不會自動前進快照 —— 等真的寫成功再呼叫 _advance_snapshot(), 否則寫入失敗 (例 Sheets 讀取
    失敗而略過寫入) 時, 同一物件下次 save 就不會再帶這些 key, 變更 (例 slot claim) 永久遺失。
    """
    entry = _LOAD_SNAPSHOTS.get(id(state))
    if not entry or entry[0] is not state:
        return None
    snap = entry[1]
    return {k: v for k, v in state.items() if k not in snap or snap[k] != v}


def _advance_snapshot(state: Dict) -> None:
    entry = _LOAD_SNAPSHOTS.get(id(state))
    if entry and entry[0] is state:
        _LOAD_SNAPSHOTS[id(state)] = (state, copy.deepcopy(state))


def load_monitor_state() -> Dict:
    return _remember_snapshot(_load_monitor_state_impl())


def _load_monitor_state_impl() -> Dict:
    """讀全部 monitor state. 結構:
    {
      "watchlist_alerts": {sid: {last_pct: int, base_price: float}},
      "index_alerts": {sym: {last_level: float, last_direction: str, last_alert: str}},
      "crypto_alerts": {sym: {last_pct: float, base_price: float, base_date: str}},
    }

    I1 fix: 在 batched_state_writes() context 內共享 cache, 避免重複 GSheet read.
    """
    global _BATCH_CACHE, _BATCH_ORIG
    # 在 batch mode 內 — 直接拿 cache 副本
    if _BATCH_MODE and _BATCH_CACHE is not None:
        return copy.deepcopy(_BATCH_CACHE)

    # 不在 batch mode 或 cache 還沒裝 — 走實際 load
    sheet = _get_sheet("monitor_state")
    if sheet is not None:
        try:
            cell = sheet.acell("A1").value
            if cell:
                loaded = json.loads(cell)
                if _BATCH_MODE:
                    _BATCH_CACHE = copy.deepcopy(loaded)
                    _BATCH_ORIG = copy.deepcopy(loaded)
                return loaded
        except Exception:
            pass
    if MONITOR_STATE_FILE.exists():
        try:
            loaded = json.loads(MONITOR_STATE_FILE.read_text(encoding="utf-8"))
            if _BATCH_MODE:
                _BATCH_CACHE = copy.deepcopy(loaded)
                _BATCH_ORIG = copy.deepcopy(loaded)
            return loaded
        except Exception:
            pass
    # 走到這裡 = GSheet 沒設定/失敗, 且本地檔不存在 (GitHub Actions 每次全新容器必然如此)。
    # 這代表「所有去重 / 冷卻 / 每日上限」的記憶都會歸零 → 同一則新聞每個 tick 重複推。
    # 以前這裡靜默回空, 完全看不出來 → 大聲警告。
    print(
        "[watchlist_store] ⚠️ monitor_state 載入失敗 (GSheet 未設定/失敗, 本地檔不存在) → "
        "回空 state。後果: 去重/冷卻/每日上限全部失效, 會重複推播。"
        "請確認 GCP_SERVICE_ACCOUNT_JSON / GOOGLE_SHEETS_ID 這兩個 secret 有設且有傳進 workflow env。",
        flush=True,
    )
    default = {"watchlist_alerts": {}, "index_alerts": {}, "crypto_alerts": {}}
    if _BATCH_MODE:
        _BATCH_CACHE = copy.deepcopy(default)
        _BATCH_ORIG = copy.deepcopy(default)
    return default


def save_monitor_state(state: Dict, immediate: bool = False) -> None:
    """儲存 monitor state.

    I1 fix:
      - 預設模式: 立刻寫本地檔案 + GSheet (跟舊版相同)
      - batched_state_writes() context 內: 只更新 cache, context 結束時 flush.
    """
    global _BATCH_CACHE, _BATCH_DIRTY
    changed = _changed_keys(state)
    if changed is not None and not changed:
        return  # 沒有任何變更
    payload = changed if changed is not None else state
    if _BATCH_MODE:
        # 批次模式 — 只更新 cache, 不打 GSheet。只套用改過的 key, 不讓舊快照蓋掉 cache 裡
        # 其他模組在同一個 batch 內剛寫進去的 key。
        if changed is None or _BATCH_CACHE is None:
            _BATCH_CACHE = copy.deepcopy(state)
        else:
            _BATCH_CACHE.update(copy.deepcopy(changed))
        _BATCH_DIRTY = True
        _advance_snapshot(state)
        if not immediate:
            return
        # immediate=True: 「已推播 / 已觸發」這類 claim 必須馬上讓其他並行的 run 看得到
        # (batch 要等整個 monitor 跑完才寫; 被 20 分鐘 timeout 砍掉時更是完全不寫)。
        _flush_state(copy.deepcopy(payload))
        return
    # 預設 — 立刻 flush (只寫改過的 key, 其餘由 _flush_state 的 merge 保留持久化版本)
    if _flush_state(payload):
        _advance_snapshot(state)


# ---------------------------------------------------------------------------
# 訊號紀錄獨立 worksheet (2026-11)
# ---------------------------------------------------------------------------
# 背景: signal_tracker 的紀錄原本放在 monitor_state["signals"], 跟去重表 / 每日上限擠在同一個
# 儲存格 (A1, 上限 5 萬字)。_shrink_to_fit 為了讓去重狀態寫得進去會先砍舊 signals →
# 去重沒事, 但準確率統計的歷史被默默截斷。改成一筆訊號一列, 存在獨立的 "signals" worksheet:
#   - 寫入只用 append_rows (一批一次 API call), 從不整張覆寫 → 併發 runner 各自 append 的列
#     都會留下。同一筆訊號的「更新」(驗收結果) 也是 append 一列新版本。
#   - 讀取時以 signal_key (predicted_at|signal_type|stock_id = record_signal 的去重 key) 去重:
#     已驗收 > 已放棄 (_no_data) > 未驗收; 同級取 updated_at 較新者, 再同取較後面的列。
#     → 兩個 runner 同時記同一檔 (uuid 不同) 也只算一筆; 舊版本列被新版本蓋過。
#   - 偶爾 (重複版本太多 / 有超過保留期限的舊列) 做一次 compaction: 持 lease 後把「讀取當下」
#     的範圍改寫成去重 + 裁期限後的結果, 再 delete_rows 掉多出的尾巴。讀取之後別人 append 的
#     列都在原範圍之後 (表格保持連續, 中間不留空白列), 不會被蓋掉也不會被刪。
#   - 舊 blob 的 signals: 每個 process 第一次成功讀到 signals sheet 時搬一次 (只搬 sheet 沒有、
#     或 sheet 版本較舊的), 搬成功才把 blob 的 signals 設成 [] (之後 signal_tracker 不再寫 blob)。
#     搬到一半失敗 → blob 不清, 下次再搬; 重搬的列讀取時會被去重 → idempotent。
#   - 任何一步失敗 (沒 credentials / 額度 / 網路) → 回 None / False, signal_tracker 退回舊的
#     blob 模式, 絕不讓推播 run 掛掉。
SIGNAL_SHEET_NAME = "signals"
SIGNAL_COLS = [
    "key", "id", "signal_type", "stock_id", "name", "predicted_at", "predicted_price",
    "expected_direction", "evaluate_after_days", "evaluate_at", "actual_price",
    "actual_date", "actual_pct", "hit", "extras", "updated_at",
]
_SIG_FLOAT_COLS = ("predicted_price", "actual_price", "actual_pct")
SIGNAL_RETENTION_DAYS = 730          # 保留 ~2 年 (以 predicted_at 計)
_SIG_COMPACT_GRACE_DAYS = 30         # 最舊的列超過保留期限再 30 天才觸發 → 約每月清一次, 不是每次跑
_SIG_COMPACT_MIN_DUP = 200           # 重複版本列數 > max(200, 有效筆數/2) 才觸發
_SIG_LEASE_CELL = "Q1"               # 資料欄 A..P 之外的一格, 放 compaction lease
_SIG_LEASE_TTL_SEC = 600
_SIG_LEASE_SETTLE_SEC = 2.0          # 寫 lease 後等一下再讀回確認 (後寫的人贏, 先寫的放棄)
_SIG_CACHE_TTL_SEC = 60              # 唯讀查詢 (一封推播會叫好幾次 accuracy_summary) 共用快取
_SIG_APPEND_CHUNK = 1000
_SIG_WS = None                       # 本 process 快取的 worksheet (省掉每次 authorize + open)
_SIG_WS_FAIL_TS = 0.0
_SIG_CACHE: Optional[tuple] = None   # (monotonic ts, [records])
_SIG_HEADER: Optional[List[str]] = None
_SIG_MIGRATED = False


def _reset_signal_sheet_cache() -> None:
    """清掉本 process 的 signals sheet 快取 (測試 / 長時間執行的 Streamlit 用)."""
    global _SIG_WS, _SIG_WS_FAIL_TS, _SIG_CACHE, _SIG_HEADER, _SIG_MIGRATED
    _SIG_WS = None
    _SIG_WS_FAIL_TS = 0.0
    _SIG_CACHE = None
    _SIG_HEADER = None
    _SIG_MIGRATED = False


def signal_key(r: Dict) -> str:
    """訊號的穩定 key — 跟 record_signal 的去重條件一致 (同日 + 同 signal_type + 同 stock_id)."""
    pa = str(r.get("predicted_at") or "")
    st_ = str(r.get("signal_type") or "")
    sid = str(r.get("stock_id") or "")
    if pa and st_ and sid:
        return f"{pa}|{st_}|{sid}"
    return f"id:{r.get('id') or ''}"


def _sig_rank(r: Dict) -> int:
    if r.get("hit") is not None:
        return 2
    if (r.get("extras") or {}).get("_no_data"):
        return 1
    return 0


def _dedupe_signals(records: List[Dict]) -> List[Dict]:
    """依 signal_key 去重 (records 依列順序), 保留第一次出現的順序."""
    best: Dict[str, tuple] = {}
    order: List[str] = []
    for i, r in enumerate(records):
        if not isinstance(r, dict):
            continue
        k = signal_key(r)
        score = (_sig_rank(r), str(r.get("updated_at") or ""), i)
        cur = best.get(k)
        if cur is None:
            order.append(k)
            best[k] = (score, r)
        elif score > cur[0]:
            best[k] = (score, r)
    return [best[k][1] for k in order]


def _col_letter(n: int) -> str:
    return chr(ord("A") + n - 1)


def _tpe_today() -> dt.date:
    return (dt.datetime.utcnow() + dt.timedelta(hours=8)).date()


def _sig_to_row(r: Dict, header: List[str]) -> List[str]:
    """一筆紀錄 → 一列 (全部存成字串, 以 RAW 寫入: 0050 不會掉前導零、日期不會被轉格式、
    小數點不受試算表地區設定影響)。"""
    vals: Dict[str, str] = {}
    for c in SIGNAL_COLS:
        if c == "key":
            v = signal_key(r)
        elif c == "extras":
            v = json.dumps(r.get("extras") or {}, ensure_ascii=False,
                           separators=(",", ":"), default=str)
        elif c == "hit":
            h = r.get("hit")
            v = "" if h is None else ("TRUE" if h else "FALSE")
        else:
            x = r.get(c)
            v = "" if x is None else str(x)
        vals[c] = v
    return [vals.get(h, "") for h in header]


def _row_to_sig(row: List, idx: Dict[str, int]) -> Optional[Dict]:
    def _get(c: str) -> str:
        i = idx.get(c)
        return str(row[i]).strip() if i is not None and i < len(row) else ""

    r: Dict = {}
    for c in SIGNAL_COLS:
        if c == "key":
            continue
        v = _get(c)
        if c in _SIG_FLOAT_COLS:
            try:
                r[c] = float(v) if v else None
            except ValueError:
                r[c] = None
        elif c == "evaluate_after_days":
            try:
                r[c] = int(float(v)) if v else 1
            except ValueError:
                r[c] = 1
        elif c == "hit":
            r[c] = True if v.upper() == "TRUE" else (False if v.upper() == "FALSE" else None)
        elif c == "extras":
            try:
                ex = json.loads(v) if v else {}
            except ValueError:
                ex = {}
            r[c] = ex if isinstance(ex, dict) else {}
        elif c == "actual_date":
            r[c] = v or None
        elif c == "expected_direction":
            r[c] = v or "up"
        else:
            r[c] = v
    if not (r.get("signal_type") or r.get("id")):
        return None
    return r


def _parse_signal_values(values: List[List]) -> tuple:
    """get_all_values() 的結果 → (寫入用 header, [records 依列順序])."""
    if values and any(str(c).strip() == "signal_type" for c in values[0]):
        header = [str(c).strip() for c in values[0]]
        data = values[1:]
    else:
        # 沒有 header (理論上不會發生, 例如當初寫 header 失敗) → 當作預設欄位順序
        header = list(SIGNAL_COLS)
        data = values
    idx = {h: i for i, h in enumerate(header) if h in SIGNAL_COLS}
    write_header = [h if h in SIGNAL_COLS else "" for h in header]
    while write_header and not write_header[-1]:
        write_header.pop()  # 去掉尾端非資料欄 (例如 Q1 的 lease)
    out: List[Dict] = []
    for row in data:
        if not any(str(c).strip() for c in row):
            continue
        r = _row_to_sig(row, idx)
        if r is not None:
            out.append(r)
    return (write_header or list(SIGNAL_COLS)), out


def _get_signal_sheet():
    """signals worksheet (沒有就建立); 失敗回 None, 60 秒內不重試 (避免每次查詢都撞額度)."""
    global _SIG_WS, _SIG_WS_FAIL_TS
    import time as _time
    if _SIG_WS is not None:
        return _SIG_WS
    if _SIG_WS_FAIL_TS and _time.monotonic() - _SIG_WS_FAIL_TS < 60:
        return None
    sheet = _get_sheet(SIGNAL_SHEET_NAME, rows=1000, cols=len(SIGNAL_COLS) + 1)  # +1 = lease 欄
    if sheet is None:
        _SIG_WS_FAIL_TS = _time.monotonic()
        return None
    _SIG_WS = sheet
    return sheet


def _read_signal_values(sheet) -> Optional[List[List]]:
    """讀整張 signals 表; 跟 _read_persisted_raw 一樣退避重試 3 次, 全失敗回 None (= 不確定)."""
    import time as _time
    last_err = None
    for attempt in range(3):
        try:
            return sheet.get_all_values() or []
        except Exception as e:
            last_err = e
            if attempt < 2:
                _time.sleep(1 + attempt)
    print(f"[watchlist_store] 讀取 signals sheet 失敗 → 退回 blob 模式: {last_err}", flush=True)
    return None


def _append_signal_rows(sheet, header: List[str], records: List[Dict], stamp: bool = True) -> bool:
    """append (不覆寫) 一批紀錄。stamp=True 時把 updated_at 設成現在 (UTC ISO)。"""
    import time as _time
    now = dt.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S")
    rows = []
    for r in records:
        if stamp:
            r["updated_at"] = now
        rows.append(_sig_to_row(r, header))
    for i in range(0, len(rows), _SIG_APPEND_CHUNK):
        chunk = rows[i:i + _SIG_APPEND_CHUNK]
        last_err = None
        for attempt in range(2):
            try:
                # INSERT_ROWS + table_range=A1: 一律插在表格尾端之後, 不會蓋到任何既有列。
                # (重試若造成重複列也無妨 — 讀取時會依 signal_key 去重)
                sheet.append_rows(chunk, value_input_option="RAW",
                                  insert_data_option="INSERT_ROWS", table_range="A1")
                last_err = None
                break
            except Exception as e:
                last_err = e
                if attempt == 0:
                    _time.sleep(1)
        if last_err is not None:
            print(f"[watchlist_store] signals append 失敗: {last_err}", flush=True)
            return False
    return True


def _migrate_legacy_signals(sheet, header: List[str], records: List[Dict]) -> tuple:
    """把舊 blob (monitor_state["signals"]) 搬進 signals sheet, 每個 process 只做一次。

    回 (合併後的 records, 是否有 append 新列)。
    """
    global _SIG_MIGRATED
    try:
        state = load_monitor_state()
    except Exception as e:
        print(f"[watchlist_store] signals 搬移: 讀 monitor_state 失敗, 下次再搬: {e}", flush=True)
        return records, False
    legacy = state.get("signals") if isinstance(state, dict) else None
    if not isinstance(legacy, list) or not legacy:
        _SIG_MIGRATED = True
        return records, False
    best = {signal_key(r): r for r in records}
    to_add = []
    for r in legacy:
        if not isinstance(r, dict) or not (r.get("signal_type") or r.get("id")):
            continue
        cur = best.get(signal_key(r))
        if cur is None or _sig_rank(r) > _sig_rank(cur):
            to_add.append(copy.deepcopy(r))
    if to_add and not _append_signal_rows(sheet, header, to_add, stamp=False):
        print(f"[watchlist_store] signals 搬移失敗 → blob 保留, 下次再搬", flush=True)
        return _dedupe_signals(records + to_add), False  # 這次 run 的統計仍看得到舊紀錄
    # 搬完 (或本來就都在 sheet 上) → 清掉 blob 的 signals。save 只會寫這個改過的 key;
    # 若 _flush_state 讀不回 Sheets 而略過寫入, blob 沒清掉 → 下個 process 再試一次 (到時
    # to_add 為空, 只做清除)。
    state["signals"] = []
    try:
        save_monitor_state(state)
    except Exception as e:
        print(f"[watchlist_store] signals 搬移: 清 blob 失敗 (下次再清): {e}", flush=True)
    _SIG_MIGRATED = True
    print(f"[watchlist_store] signals 搬移: blob {len(legacy)} 筆 → sheet 新增 {len(to_add)} 列",
          flush=True)
    return _dedupe_signals(records + to_add), bool(to_add)


def _acquire_compact_lease(sheet) -> Optional[str]:
    """簡易 lease: 先看有沒有未過期的 lease, 沒有就寫自己的, 等一下再讀回, 還是自己才算拿到。"""
    import time as _time
    import uuid as _uuid
    try:
        cur = str(sheet.acell(_SIG_LEASE_CELL).value or "")
        if cur:
            try:
                ts = dt.datetime.strptime(cur.split("|", 1)[0], "%Y-%m-%dT%H:%M:%S")
                if (dt.datetime.utcnow() - ts).total_seconds() < _SIG_LEASE_TTL_SEC:
                    return None
            except ValueError:
                print(f"[watchlist_store] signals lease 格式不明, 視為過期: {cur!r}", flush=True)
        token = f"{dt.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%S')}|{_uuid.uuid4().hex[:8]}"
        sheet.update_acell(_SIG_LEASE_CELL, token)
        _time.sleep(_SIG_LEASE_SETTLE_SEC)
        if str(sheet.acell(_SIG_LEASE_CELL).value or "") != token:
            return None
        return token
    except Exception as e:
        print(f"[watchlist_store] signals compaction lease 失敗, 這次不整理: {e}", flush=True)
        return None


def _maybe_compact_signals(sheet, values: List[List], n_rows: int,
                            records: List[Dict]) -> List[Dict]:
    """偶爾整理 signals sheet: 去掉被新版本蓋過的舊列 + 保留期限外的紀錄。"""
    live = len(records)
    today = _tpe_today()
    cutoff = (today - dt.timedelta(days=SIGNAL_RETENTION_DAYS)).strftime("%Y-%m-%d")
    trigger_old = (today - dt.timedelta(days=SIGNAL_RETENTION_DAYS + _SIG_COMPACT_GRACE_DAYS)
                   ).strftime("%Y-%m-%d")
    oldest = min((str(r.get("predicted_at")) for r in records if r.get("predicted_at")), default="")
    dup = n_rows - live
    if not ((oldest and oldest < trigger_old) or dup > max(_SIG_COMPACT_MIN_DUP, live // 2)):
        return records
    token = _acquire_compact_lease(sheet)
    if not token:
        return records
    try:
        keep = [r for r in records
                if not r.get("predicted_at") or str(r.get("predicted_at")) >= cutoff]
        hdr = list(SIGNAL_COLS)
        rows = [hdr] + [_sig_to_row(r, hdr) for r in keep]
        total = len(values)  # 讀取當下的列數 (含 header); 之後別人 append 的列都在它之後
        width = len(hdr)
        # 只改寫 1..len(rows), 再刪掉 len(rows)+1..total —— 全程表格連續、沒有空白列,
        # 所以併發的 append (INSERT_ROWS, 接在表格尾端) 一定落在我們碰的範圍之外。
        sheet.update(values=rows, range_name=f"A1:{_col_letter(width)}{len(rows)}")
        if total > len(rows):
            sheet.delete_rows(len(rows) + 1, total)
        print(f"[watchlist_store] signals compaction: {n_rows} 列 → {len(keep)} 列 "
              f"(重複版本 {dup}, 裁掉 {live - len(keep)} 筆超過 {SIGNAL_RETENTION_DAYS} 天)",
              flush=True)
        return keep
    except Exception as e:
        # 改寫到一半失敗: 最壞是殘留重複列 (讀取會去重), 下次再整理
        print(f"[watchlist_store] signals compaction 失敗 (non-fatal): {e}", flush=True)
        return records
    finally:
        try:
            sheet.update_acell(_SIG_LEASE_CELL, "")
        except Exception as e:
            print(f"[watchlist_store] signals lease 釋放失敗 (會自然過期): {e}", flush=True)


def load_signal_records(fresh: bool = False) -> Optional[List[Dict]]:
    """從 signals sheet 讀全部訊號 (已去重)。sheet 不可用 / 讀取失敗 → None (呼叫端退回 blob)。

    fresh=False: 60 秒內的快取可用 (唯讀查詢); fresh=True: 一定重讀 (read-modify-write 用),
    且只有 fresh 讀取才會考慮 compaction。
    """
    global _SIG_CACHE, _SIG_HEADER
    import time as _time
    if not fresh and _SIG_CACHE is not None and _time.monotonic() - _SIG_CACHE[0] < _SIG_CACHE_TTL_SEC:
        return [dict(r) for r in _SIG_CACHE[1]]
    sheet = _get_signal_sheet()
    if sheet is None:
        return None
    values = _read_signal_values(sheet)
    if values is None:
        return None
    if not values:
        # 全新 (剛建立) 的表 → 先寫 header; 寫不進去就當這次不可用
        try:
            sheet.update(values=[list(SIGNAL_COLS)],
                         range_name=f"A1:{_col_letter(len(SIGNAL_COLS))}1")
        except Exception as e:
            print(f"[watchlist_store] signals sheet 寫 header 失敗 → 退回 blob 模式: {e}", flush=True)
            return None
        values = [list(SIGNAL_COLS)]
    header, raw = _parse_signal_values(values)
    _SIG_HEADER = header
    records = _dedupe_signals(raw)
    migrated_rows = False
    if not _SIG_MIGRATED:
        records, migrated_rows = _migrate_legacy_signals(sheet, header, records)
    if fresh and not migrated_rows:
        records = _maybe_compact_signals(sheet, values, len(raw), records)
    _SIG_CACHE = (_time.monotonic(), records)
    return [dict(r) for r in records]


def append_signal_records(records: List[Dict]) -> bool:
    """把新增 / 改過的紀錄 append 到 signals sheet (一次 API call 一批)。失敗回 False。"""
    global _SIG_CACHE
    recs = [copy.deepcopy(r) for r in (records or []) if isinstance(r, dict)]
    if not recs:
        return True
    sheet = _get_signal_sheet()
    if sheet is None:
        return False
    if not _append_signal_rows(sheet, _SIG_HEADER or list(SIGNAL_COLS), recs):
        return False
    if _SIG_CACHE is not None:
        _SIG_CACHE = (_SIG_CACHE[0], _dedupe_signals(list(_SIG_CACHE[1]) + recs))
    return True


def clear_signal_records() -> Optional[int]:
    """清空 signals sheet (只留 header), 回原本有效筆數; sheet 不可用回 None。"""
    global _SIG_CACHE
    sheet = _get_signal_sheet()
    if sheet is None:
        return None
    values = _read_signal_values(sheet)
    if values is None:
        return None
    n = len(_dedupe_signals(_parse_signal_values(values)[1]))
    try:
        sheet.clear()
        sheet.update(values=[list(SIGNAL_COLS)],
                     range_name=f"A1:{_col_letter(len(SIGNAL_COLS))}1")
    except Exception as e:
        print(f"[watchlist_store] signals sheet 清空失敗: {e}", flush=True)
        return None
    _SIG_CACHE = None
    return n


# ---------------------------------------------------------------------------
# Google Sheets backend (optional)
# ---------------------------------------------------------------------------
def _get_sheet(name: str, rows: int = 200, cols: int = 10):
    """取得 worksheet by name; 不存在則建立 (rows/cols = 新建時的格線大小)."""
    try:
        import gspread  # type: ignore
        from google.oauth2.service_account import Credentials  # type: ignore
    except Exception:
        return None
    sa_raw = ds._secret("GCP_SERVICE_ACCOUNT_JSON")
    sheet_id = ds._secret("GOOGLE_SHEETS_ID")
    if not (sa_raw and sheet_id):
        return None
    try:
        info = json.loads(sa_raw) if isinstance(sa_raw, str) else dict(sa_raw)
        scopes = ["https://www.googleapis.com/auth/spreadsheets"]
        creds = Credentials.from_service_account_info(info, scopes=scopes)
        gc = gspread.authorize(creds)
        wb = gc.open_by_key(sheet_id)
        try:
            return wb.worksheet(name)
        except Exception:
            return wb.add_worksheet(title=name, rows=rows, cols=cols)
    except Exception:
        return None
