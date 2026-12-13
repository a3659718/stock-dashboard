"""推播訊息的手機排版整理 (2026-12-10)。

notifier.send_message 送出前一律經過 tidy(): 所有模板 (含台股盤中 / 盤後這類本機無法實跑的) 都套用同一套規則。

手機上 Telegram 對話泡泡大約 36 個「半形寬」(≈ 18 個中文字) 一行。原本的問題:
  1. 一行塞 5~8 個欄位 (價格 · 漲跌 · 量比 · RSI · 均線 …), 由 Telegram 自己折行 → 常在「RSI」和「52.1」
     中間斷開, 一個項目被拆成兩行, 很難掃讀。
  2. 縮排 5~7 個空白: 手機寬度寶貴, 而且折行後第二行不會跟著縮排, 看起來更亂。
  3. 欄位之間用 2~4 個空白「對齊」: 手機字型不是等寬, 對不齊, 只是浪費寬度。
處理:
  - 超過 2 行寬的長行, 在「 · 」「 | 」「 / 」分隔處重新斷行, 每行盡量塞滿但不拆開單一項目, 續行多縮 2 格。
  - 行首縮排最多 4 格 (1~3 格 → 2 格)。
  - 行內連續空白壓成 1 格。
  - <pre> / <code> 區塊內容完全不動 (等寬表格本來就需要空白)。
"""
from __future__ import annotations

import html as _html
import re
import math
import unicodedata

PHONE_COLS = 36           # 手機一行約 36 半形寬
WRAP_OVER = PHONE_COLS * 2  # 超過 2 行寬才重新斷行 (2 行內交給 Telegram 自己折, 比較自然)
_SEPS = (" · ", " | ", " ｜ ", " / ")
_TAG_RE = re.compile(r"<[^>]+>")
_PRE_RE = re.compile(r"(<pre>.*?</pre>)", re.S)
_CODE_RE = re.compile(r"(<code>.*?</code>)", re.S)


def width(s: str) -> int:
    """顯示寬度: 中日韓全形字與 emoji 算 2, 其他算 1。"""
    w = 0
    for ch in s:
        if unicodedata.combining(ch) or ch in "‍️":
            continue
        if unicodedata.east_asian_width(ch) in ("W", "F") or ord(ch) >= 0x1F300:
            w += 2
        else:
            w += 1
    return w


def visible_width(line: str) -> int:
    return width(_html.unescape(_TAG_RE.sub("", line)))


def _balanced(seg: str) -> bool:
    for tag in ("b", "i", "u", "s", "code", "a"):
        if len(re.findall(rf"<{tag}[\s>]", seg)) != len(re.findall(rf"</{tag}>", seg)):
            return False
    return True


def _wrap_line(line: str) -> list:
    """超長行在分隔符處重新斷行; 分不開 (沒有分隔符 / 標籤跨段) 就原樣回傳。"""
    if visible_width(line) <= WRAP_OVER:
        return [line]
    indent = len(line) - len(line.lstrip(" "))
    body = line[indent:]
    sep = max(_SEPS, key=body.count)
    if body.count(sep) < 2:
        return [line]
    parts = body.split(sep)
    if not all(_balanced(p) for p in parts):
        return [line]
    pad, cont = " " * indent, " " * (indent + 2)
    out, cur = [], parts[0]
    for p in parts[1:]:
        cand = cur + sep + p
        limit = PHONE_COLS - (indent if not out else indent + 2)
        if visible_width(cand) <= max(limit, 20):
            cur = cand
        else:
            out.append(cur)  # 斷行處不留分隔符 (行尾掛著「 ·」看起來像沒寫完)
            cur = p
    out.append(cur)
    return [pad + out[0]] + [cont + x for x in out[1:]]


_DASH_HEADER = re.compile(r"^\s*[-=─━]{3,}\s+(.+?)\s+[-=─━]{3,}\s*$")


def _header(line: str) -> str:
    """'------ 美股隔夜行情 (參考) ------' → '<b>▍美股隔夜行情 (參考)</b>'
    (前後的破折號在手機上常把標題擠成兩行, 改成粗體 + 左側色條, 一樣醒目但短很多)。"""
    m = _DASH_HEADER.match(line)
    if not m or not _balanced(m.group(1)):
        return line
    inner = m.group(1)
    return f"▍{inner}" if inner.startswith("<b>") and inner.endswith("</b>") else f"<b>▍{inner}</b>"


def _tidy_plain(chunk: str) -> str:
    """不含 <pre> 的片段: 標題、縮排上限、行內空白壓縮、長行重新斷行。<code> 內容保持原樣。"""
    lines = []
    for line in chunk.split("\n"):
        stripped = _header(line.rstrip())
        n = len(stripped) - len(stripped.lstrip(" "))
        indent = 0 if n == 0 else (2 if n <= 3 else 4)
        parts = _CODE_RE.split(stripped.lstrip(" "))
        body = "".join(p if p.startswith("<code>") else re.sub(r" {2,}", " ", p) for p in parts)
        lines.extend(_wrap_line(" " * indent + body if body else ""))
    return "\n".join(lines)


_LONG_FLOAT = re.compile(r"(?<![\w.])(-?\d+\.\d{5,})(?![\w.])")
_TAG_SPLIT = re.compile(r"(<[^>]+>)")


_BARE_AMP = re.compile(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)")


def _escape_bare_amp(chunk: str) -> str:
    """Telegram HTML 模式下, 不是實體的「&」(S&P、F&G、R&D) 會讓整封解析失敗 → notifier 退回純文字,
    整封的粗體 / 連結全部消失。標籤外的裸 & 一律轉成 &amp;。"""
    return "".join(p if p.startswith("<") else _BARE_AMP.sub("&amp;", p) for p in _TAG_SPLIT.split(chunk))


def _round_long_floats(chunk: str) -> str:
    """'226.49999999' / '1.2345678%' 這種沒四捨五入就印出來的數字 → 2 位小數 (只動標籤外的文字)。
    好幾個模板直接把 float 塞進 f-string, 統一在這裡兜底。
    2026-12-14: 小於 0.1 的數字保留 2 位有效數字 (0.0000123456 → 0.000012, 以前會變 0.00);
    <code> 內容不動 (跟 <pre> 一樣, 是刻意原樣顯示的)。"""
    def _r(m):
        try:
            x = float(m.group(1))
        except ValueError:
            return m.group(1)
        if x == 0 or abs(x) >= 0.1:
            return f"{x:.2f}"
        decimals = -math.floor(math.log10(abs(x))) + 1
        return f"{x:.{decimals}f}"

    def _text_only(part: str) -> str:
        return "".join(p if p.startswith("<") else _LONG_FLOAT.sub(_r, p) for p in _TAG_SPLIT.split(part))
    return "".join(p if p.startswith("<code>") else _text_only(p) for p in _CODE_RE.split(chunk))


_MD_HEAD = re.compile(r"^(\s*)#{1,4}\s+(.+?)\s*#*\s*$")
# 前後不能緊貼英數字: 避免把 2**10 和 3**2 這種算式當粗體 (中文字緊貼可以, Gemini 常這樣寫)
_MD_BOLD = re.compile(r"(?<![0-9A-Za-z*])\*\*(?=\S)(.+?)(?<=\S)\*\*(?![0-9A-Za-z*])")
_MD_BULLET = re.compile(r"^(\s*)[*\-]\s+(?=\S)")


def _markdown_to_tg(chunk: str) -> str:
    """Gemini 回的 Markdown → Telegram HTML (2026-12-12)。
    很多模板只把 AI 文字跳脫後原樣貼上, 手機上會看到滿滿的 `**`、`* `、`##`。
    **粗體** → <b>粗體</b>; 行首 `* ` / `- ` → `• `; 行首 `## 標題` → <b>標題</b>。"""
    out = []
    for line in chunk.split("\n"):
        m = _MD_HEAD.match(line)
        if m and "<" not in m.group(2):
            line = f"{m.group(1)}<b>{m.group(2)}</b>"
        # 只轉標籤外的文字: 標籤屬性裡的 ** (例如網址) 轉了會讓整封 HTML 被 Telegram 拒收
        line = "".join(p if p.startswith("<") else
                       _MD_BOLD.sub(lambda mm: f"<b>{mm.group(1)}</b>", p)
                       for p in _TAG_SPLIT.split(line))
        line = _MD_BULLET.sub(lambda mm: f"{mm.group(1)}• ", line)
        out.append(line)
    return "\n".join(out)


def tidy(text: str) -> str:
    """整理整則訊息; 任何例外都回原文 (排版不能害推播失敗)。"""
    if not text:
        return text
    try:
        return "".join(_escape_bare_amp(p) if p.startswith("<pre>")
                       else _tidy_plain(_markdown_to_tg(_round_long_floats(_escape_bare_amp(p))))
                       for p in _PRE_RE.split(text))
    except Exception as e:
        print(f"[mobile_layout] tidy fail (送原文): {e}", flush=True)
        return text
