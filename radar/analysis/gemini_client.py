"""Gemini 呼叫的唯一出口 (2026-12-12)。

為什麼有這支:
  - 全專案 23 個模組原本各自 import 舊套件 google.generativeai, 再寫死 "gemini-2.5-flash"。
    那個套件 2025-11-30 已停止維護; 那個模型 2026-12-01 起被 Google 停用,
    請求被自動轉給較小的 gemini-3.5-flash-lite (程式完全不知道)。
  - 沒有重試、沒有用量紀錄、額度用完就整段 AI 默默變成規則式備案。

這支用 Google 現行的 google-genai SDK, 但對外提供跟舊套件一樣的介面
(configure / GenerativeModel(...).generate_content(...) / resp.text),
所以呼叫端只要把舊套件的 import 換成
`from radar.analysis import gemini_client as genai` 就好, 其餘程式碼不用動。

模型:
  - 預設 MODEL (可用環境變數 / Secrets 的 GEMINI_MODEL 覆蓋)。
  - 呼叫端傳進來的模型名稱一律忽略 (舊程式到處寫死已停用的型號), 全部用這裡的設定。
  - 主模型回 404 (型號不存在) / 429 (額度用完) 時, 自動改用 FALLBACK_MODEL 再試一次;
    5xx 伺服器錯誤先等 2 秒重試一次。
"""
from __future__ import annotations

import atexit
import os
import threading
import time
from typing import Any, Dict, List, Optional

# gemini-3.8-flash: Google 目前最強的 Flash 型號, 免費額度可用 (2026-12 定價頁)。
# gemini-3.5-flash-lite: Google 指定的 2.5-flash 替代型號, 較小較快, 免費額度通常最寬。
DEFAULT_MODEL = "gemini-3.8-flash"
FALLBACK_MODEL = "gemini-3.5-flash-lite"

_lock = threading.Lock()
STATS: Dict[str, int] = {"calls": 0, "ok": 0, "fallback": 0, "retry": 0, "fail": 0}
_client = None
_api_key: Optional[str] = None


def model_name() -> str:
    return (os.environ.get("GEMINI_MODEL") or "").strip() or DEFAULT_MODEL


def configure(api_key: Optional[str] = None, **_kw) -> None:
    """相容舊介面: genai.configure(api_key=...)。"""
    global _api_key, _client
    if api_key and api_key != _api_key:
        _api_key = api_key
        _client = None


def _key() -> str:
    if _api_key:
        return _api_key
    try:
        from radar.data import data_sources as ds
        return (ds._secret("GEMINI_API_KEY") or "").strip()
    except Exception:
        return (os.environ.get("GEMINI_API_KEY") or "").strip()


def _get_client():
    global _client
    if _client is None:
        from google import genai as _g
        _client = _g.Client(api_key=_key())
    return _client


class _Resp:
    """相容舊 SDK 的回應: .text 一定是字串 (被擋 / 空回應時是 "", 不會 raise)。"""

    def __init__(self, raw=None, text: str = "", model: str = ""):
        self.raw = raw
        self.text = text or ""
        self.model = model
        self.candidates = list(getattr(raw, "candidates", None) or [])
        self.prompt_feedback = getattr(raw, "prompt_feedback", None)


def _to_contents(contents: Any) -> Any:
    """舊格式 [prompt, {"mime_type": ..., "data": bytes}] → 新 SDK 的 Part。"""
    if not isinstance(contents, list):
        return contents
    from google.genai import types
    out = []
    for c in contents:
        if isinstance(c, dict) and "data" in c:
            out.append(types.Part.from_bytes(data=c["data"], mime_type=c.get("mime_type", "image/png")))
        else:
            out.append(c)
    return out


def _to_config(generation_config: Optional[Dict], safety_settings: Optional[List]):
    from google.genai import types
    gc = dict(generation_config or {})
    kw = {k: gc[k] for k in ("temperature", "max_output_tokens", "response_mime_type", "top_p", "top_k")
          if gc.get(k) is not None}
    if safety_settings:
        kw["safety_settings"] = [types.SafetySetting(**s) if isinstance(s, dict) else s for s in safety_settings]
    return types.GenerateContentConfig(**kw)


def _code(e: Exception) -> int:
    raw = getattr(e, "code", 0) or 0
    return int(raw) if str(raw).isdigit() else 0


def _bump(k: str) -> None:
    with _lock:
        STATS[k] += 1


def generate(contents: Any, generation_config: Optional[Dict] = None,
             safety_settings: Optional[List] = None) -> _Resp:
    """呼叫 Gemini; 失敗 raise (呼叫端原本就有 try/except → 規則式備案)。"""
    _bump("calls")
    cfg = _to_config(generation_config, safety_settings)
    payload = _to_contents(contents)
    models = [model_name()]
    if FALLBACK_MODEL not in models:
        models.append(FALLBACK_MODEL)
    last: Optional[Exception] = None
    for i, m in enumerate(models):
        for attempt in range(2):
            try:
                raw = _get_client().models.generate_content(model=m, contents=payload, config=cfg)
                try:
                    text = raw.text or ""
                except Exception:
                    text = ""
                _bump("ok")
                if i > 0:
                    _bump("fallback")
                return _Resp(raw, text, m)
            except Exception as e:
                last = e
                code = _code(e)
                if code >= 500 and attempt == 0:
                    _bump("retry")
                    time.sleep(2)
                    continue
                if code in (404, 429) and i == 0:
                    print(f"[gemini] {m} 回 {code} ({str(e)[:120]}) → 改用 {FALLBACK_MODEL}", flush=True)
                break  # 換下一個模型 (或結束)
        if _code(last) not in (404, 429):
            break  # 其他錯誤 (參數 / key 錯) 換模型也沒用
    _bump("fail")
    raise last if last else RuntimeError("Gemini 呼叫失敗")


class GenerativeModel:
    """相容舊介面: genai.GenerativeModel(name, safety_settings=...).generate_content(...)。
    name 一律忽略 (統一用 model_name()), 避免再有模組寫死已停用的型號。"""

    def __init__(self, model_name_ignored: str = "", safety_settings: Optional[List] = None,
                 generation_config: Optional[Dict] = None, **_kw):
        self._safety = safety_settings
        self._gen = generation_config
        self.model_name = model_name()

    def generate_content(self, contents: Any, generation_config: Optional[Dict] = None,
                         safety_settings: Optional[List] = None, **_kw) -> _Resp:
        return generate(contents, generation_config or self._gen, safety_settings or self._safety)


def available() -> bool:
    if not _key():
        return False
    try:
        import google.genai  # noqa: F401
        return True
    except Exception as e:
        print(f"[gemini] google-genai 套件無法載入: {e}", flush=True)
        return False


@atexit.register
def _report() -> None:
    if STATS["calls"]:
        print(f"[gemini] 本次執行呼叫 {STATS['calls']} 次 (成功 {STATS['ok']}, 改用備援模型 {STATS['fallback']}, "
              f"重試 {STATS['retry']}, 失敗 {STATS['fail']}) · 模型 {model_name()}", flush=True)
