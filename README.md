# 台美股雷達 Dashboard

Streamlit 網站 + GitHub Actions 排程推播。手機 / 桌機都能開，涵蓋台股盤後篩選、即時強勢族群、美股精選、
市場情緒、持倉 / 自選股警報、政策情境族群，並推送到 Telegram。

> **本專案僅供研究參考，非投資建議。**

---

## 目錄

1. [功能](#功能)
2. [專案結構](#專案結構)
3. [部署](#部署)
4. [推播延遲（重要）](#推播延遲重要)
5. [Telegram 互動查詢](#telegram-互動查詢)
6. [手機版（Android 免費）](#手機版android-免費)
7. [政策情境族群：2027 民主黨國會](#政策情境族群2027-民主黨國會)
8. [本機開發與測試](#本機開發與測試)
9. [已知限制](#已知限制)

---

## 功能

| 分頁 / 推播 | 內容 |
|---|---|
| 🇹🇼 台股篩選 | 突破 MA20 / MA60、量能倍增、融券增加、投信首買，可切換命中條件數 |
| 🚀 強勢族群 | 流動性 Top 200 依產業 / 題材分組，族群熱度、龍頭、潛伏題材、漲停前兆 |
| 🇺🇸 美股 | 技術面 + 動能 + 相對 SPY 強度 + 新聞題材，進場 / 停損 / 目標價 |
| 🧭 市場情緒 | Fear & Greed、板塊輪動矩陣、市場新聞、**政策情境族群** |
| 💼 持倉 / ⭐ 自選 | 停損、漲跌門檻、條件觸發（價位、均線、KD、MACD；**觸發即推播**，收盤後判斷交叉） |
| 📦 主動式 ETF | 00981A 前十大持股異動監控（MoneyDJ） |
| 💬 Telegram 查詢 | 在 Telegram 輸入 `2330`、`NVDA`、`台積電` 或 `/q 代號`，回傳網頁「個股分析」同一套內容，附籌碼 / 新聞 / AI 按鈕 |
| 📱 手機版 | 網址加 `?view=m`：搜尋代號 / 名稱，總覽 / 籌碼 / 新聞 / 深度 / AI 五個區塊，自選股與最近查過一鍵查詢 |
| ✈️ 排程推播 | 晨報、盤前（日韓）、台股開盤 / 中盤 / 盤後、外資籌碼、美股盤前 / 開盤 / 中盤 / 收盤、盤中監控、週報 |

---

## 專案結構

2026-11 重構：原本根目錄 98 個平鋪的 `.py` 依職責搬進 `radar/` 套件。入口不變：
Streamlit 跑 `app.py`，排程跑 `scripts/*.py`。

```
stock_dashboard/
├── app.py                      # Streamlit 入口 (Main file path 仍是 app.py)
├── radar/                      # 核心套件
│   ├── core/                   # 基礎設施: 推播去重 push_dedup / 上限 push_cap、遲到守衛 schedule_guard、
│   │                           #   狀態 watchlist_store / holdings_store、健康 system_health / heartbeat、
│   │                           #   訊號追蹤 signal_tracker / pick_review、安全格式化 safe_fmt
│   ├── data/                   # 外部資料: data_sources (FinMind / yfinance / F&G)、news_sources、
│   │                           #   event_sources、asia_markets、fundamentals_us、earnings / econ_calendar
│   ├── notify/                 # notifier — Telegram 送出 (分段 / 重試 / 429) + 所有訊息模板;
│   │                           #   tg_bot — Telegram 互動指令 (/q 2330 …)
│   ├── analysis/               # 分析引擎: 指標、籌碼、題材、族群、AI 評分、進場評估、回測、policy_regime
│   ├── screeners/              # 選股器: tw_screener / us_screener / upside / actionable_picks …
│   ├── alerts/                 # 各類排程警報: index_alerts、pre_market_alert、watchlist_alerts …
│   └── ui/                     # Streamlit 輔助: app_styles、dashboard_actions、mobile_view (手機版 ?view=m)
├── scripts/
│   ├── market_open_alert.py    # 排程主入口 (依 market 參數分派)
│   ├── morning_brief.py        # 08:00 晨報
│   ├── tg_callback_listener.py # Telegram 機器人常駐程式 (指令 + 推播按鈕)
│   ├── punctual_slots.json     # 準時觸發時刻表 (單一來源)
│   ├── setup_cronjob_org.py    # 一鍵註冊 cron-job.org 雲端準時鬧鐘
│   ├── gh_dispatch.ps1 / register_punctual_tasks.ps1   # 備案: 用 Windows 工作排程器準時觸發
│   ├── smoke_test_full.py / check_conventions.py / daily_selfcheck.py   # 靜態與健康檢查
│   └── test_*.py               # 離線測試 (不打網路、不發 TG)
├── .github/workflows/          # market_open_alert / pre_market / morning_brief / ci_smoke / tg_bot
├── .streamlit/                 # config.toml、secrets.toml.example
└── requirements.txt
```

**import 慣例**：一律從套件匯入，例如

```python
from radar.notify import notifier
from radar.data import data_sources as ds
from radar.screeners.tw_screener import TWParams
```

新增模組時放進對應子資料夾即可；`scripts/` 底下的程式已自行把專案根目錄加進 `sys.path`。

---

## 部署

### 1. 用 git 同步到 GitHub

2026-11 起 GitHub 上的程式已是 `radar/` 套件版本（舊的根目錄平鋪 `.py` 已刪除）。
**請改用 git 同步，不要再用網頁「Add files via upload」**——上傳不會刪除舊檔，容易出現兩份程式碼或漏傳
`__init__.py`。建議直接拿 clone 下來的資料夾當工作目錄：

```bash
git clone https://github.com/a3659718/stock-dashboard.git
```

改完之後：

```bash
git add -A
git commit -m "說明這次改了什麼"
git push
```

`.gitignore` 已排除 secrets、狀態檔 (`monitor_state.json` 等)、log、虛擬環境與本機備份資料夾
（`_backup_*`、`Claude outputs`、`_workflow_updates`）。

> ⚠️ 不要把 `.streamlit/secrets.toml` 推上 GitHub（`.gitignore` 已擋）。任何 token 都只放在
> Streamlit Secrets / GitHub Actions Secrets，**不要寫進 README 或範例檔**。

### 2. Streamlit Cloud

<https://share.streamlit.io> → New app → 選 repo，Branch `main`，Main file path `app.py`。
Settings → Secrets 貼上（格式見 `.streamlit/secrets.toml.example`）：

```toml
FINMIND_TOKEN = "..."
TELEGRAM_BOT_TOKEN = "..."     # 向 @BotFather 取得
TELEGRAM_CHAT_ID = "..."
GEMINI_API_KEY = "..."
# FINNHUB_TOKEN = "..."         # 選填
# US_WATCHLIST = "AAPL,MSFT,NVDA"  # 選填
```

### 3. GitHub Actions Secrets

repo → Settings → Secrets and variables → Actions，新增：
`FINMIND_TOKEN`、`TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`、`GEMINI_API_KEY`、`FINNHUB_API_KEY` /
`FINNHUB_TOKEN`、`GCP_SERVICE_ACCOUNT_JSON`、`GOOGLE_SHEETS_ID`（去重狀態存 Google Sheets，缺了所有去重失效）、
`US_WATCHLIST`（選填）。

---

## 推播延遲（重要）

### 問題出在哪

實測 GitHub API 的 run 紀錄（2026-07 ~ 11）：**`schedule:` cron 在這個 repo 常態延遲 4 ~ 6.5 小時，且逐月變長**。

| 推播 | 排定（台北） | 實際開跑（台北，2026-11 上旬） |
|---|---|---|
| 晨報 | 08:02 | 13:54 ~ 14:39 |
| 盤前（日韓） | 08:17 / 08:33 | 14:21 ~ 15:19 |

每次 run 本身只跑 40 秒 ~ 5 分鐘，**延遲幾乎全部發生在 GitHub 的排程佇列**，不是程式慢。
GitHub 官方說明排程在高負載時可能延遲或跳過，調 cron 分鐘、加備援 cron 都救不了。

### 這次的處理

1. **準時觸發（真正的解法）**：在準點呼叫 GitHub API 的 `workflow_dispatch`，這條路徑幾乎立即開跑。
   預設用下面的「GitHub 內建準時排程器」，不需要任何外部服務或個人 token；cron-job.org 為備選。
2. **遲到守衛 `radar/core/schedule_guard.py`**：GitHub cron 觸發的 run 若遲到超過該推播的容忍值
   （例如盤前 40 分、開盤 60 分，盤前 / 晨報另有 09:00 絕對截止），就**不推送已過時的內容**，
   避免收盤後才收到「盤前買進」。盤後總結、心跳、週報等晚到仍有價值的不擋；準時 / 手動觸發一律放行。
   被擋下且準時觸發當天沒有跑到時，每天會收到一則靜音的「⏰ 推播延遲提醒」
   （準時 run 有跑但沒內容可推、或該 slot 不在準時排程內，都不會提醒）。
   要關閉守衛：repo → Settings → Variables → 新增 `STALE_GUARD` = `0`。
3. **去重窗 5 小時 → 16 小時**：準時觸發推完後，數小時後才到的 GitHub cron 不會再推一次。
4. **快取整個 Python 環境**：命中時跳過 `pip install`，每次 run 省 40 ~ 90 秒。
5. **Telegram 429 限流**：照 Telegram 回應的 `retry_after` 等待後重送（上限 30 秒），不再 1、2 秒就放棄。

### GitHub 內建準時排程器（預設，不需設定）

`.github/workflows/punctual_scheduler.yml` + `scripts/punctual_scheduler.py`：

- 一個常駐在 GitHub Actions 的 workflow，每輪約 5 小時 45 分。到了 `scripts/punctual_slots.json`
  的每個時間點，就用 GitHub 自動提供的 `GITHUB_TOKEN` 觸發對應的 workflow。
- 開跑時先觸發「下一輪的自己」排隊，本輪結束時下一輪立刻接手，全天不中斷；
  接手時只補上一輪沒做到的時間點，不會重複觸發。
- 斷鏈保險：每 3 小時有一條 `schedule:` 嘗試重啟（延遲也沒關係）；push 到 `main` 改了排程相關檔案也會立刻重啟。
- 查看狀態：GitHub → **Actions → Punctual Scheduler**，應該永遠有一個「執行中」的 run，
  log 會列出本輪的觸發計畫與每次觸發結果。若沒有在跑，按 **Run workflow** 手動啟動一次即可。
- 本機預覽觸發計畫：`python scripts/punctual_scheduler.py --plan-hours 24`

> 注意：這個排程器會 24 小時佔用一個 GitHub Actions runner。公開 repo 的 Actions 不收費，但 GitHub 的
> 使用條款不鼓勵把 Actions 當長駐服務使用，有被限制的風險；若被限制，改用下面的 cron-job.org。
> 兩者同時開著也不會重複推播（每天一次的推播有去重），只是盤中監控會多跑一次。

### 備選：cron-job.org（一次，約 10 分鐘）

1. **GitHub Fine-grained PAT**：GitHub → Settings → Developer settings → Fine-grained tokens →
   Repository access 只選 `stock-dashboard` → Permissions：**Actions = Read and write**。
2. **cron-job.org**：免費註冊 → Settings → API → 建立 API key。
3. 開 **Windows PowerShell**（開始選單搜尋 PowerShell），執行：

```powershell
cd C:\Users\user\Desktop\Project\stock_dashboard
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\setup_cronjob_org.ps1
```

   依提示貼上兩組金鑰（**按滑鼠右鍵貼上**，畫面不會顯示字元），各按一次 Enter。
   金鑰只存在該視窗記憶體，不寫檔。腳本會先檢查 GitHub token 權限，再建立 job（每分鐘最多 5 個，約 4 分鐘）。
4. 到 cron-job.org 對任一 job 按 **Test run**，GitHub Actions 頁面應立刻出現一個 `workflow_dispatch` run。

會建立 18 個 job（時刻表在 `scripts/punctual_slots.json`，比目標時間早約 2~3 分觸發）：

| 類別 | 台北 / 美東時間 |
|---|---|
| 晨報、盤前 08:15 / 08:30、台股開盤 / 中盤 / 盤後 / 外資籌碼 | 08:01、08:13、08:29、09:29、10:59、15:00、16:29（台北，平日） |
| **台股盤中監控**（大跌 / 反轉 / 強勢股 / 新聞 / 籌碼 / 自選股觸發） | 09:05 ~ 13:05 每 30 分（台北，平日） |
| 假日重大消息 / 週末摘要 | 每天 22:29 / 週六日 21:59（台北） |
| 美股新興突破、盤前 BUY、開盤、中盤、收盤 | 06:59、08:29、09:59、11:29、17:59（美東，平日） |
| **美股盤中監控** | 09:45、10:15 ~ 15:45 每 30 分（美東，平日） |

美股 job 直接用 `America/New_York` 時區，夏令 / 冬令自動換算。重跑腳本只會更新、不會重複建立，
時刻表裡已移除的舊 job 會自動刪掉；`-Delete` 參數可全部移除。GitHub 上原本的 cron 保留當備援
（同一則已推過的會被去重擋掉）。

> ⚠️ **為什麼盤中監控也要準時觸發**：GitHub 排程除了延遲 4~7 小時，實測還會**直接丟掉約一半的執行**；
> 盤中監控只在開盤時段內才動作，延遲後落在收盤後 → 盤中警報幾乎全部失效。
>
> **GitHub token 到期**後所有 job 會失敗（cron-job.org 會寄信通知），重新產生 token 再跑一次上面的腳本即可。
>
> **怎麼知道準時觸發壞了**：時效性推播因 GitHub 延遲被擋下、且準時觸發沒有先推過時，會收到一則靜音的
> 「⏰ 推播延遲提醒」（每天最多一則）。收到它就代表準時觸發沒在運作：先看 Actions → Punctual Scheduler
> 有沒有執行中的 run；用 cron-job.org 的話再檢查 token 過期 / 權限不對 / job 被停用。
>
> **GitHub 60 天規則**：公開 repo 超過 60 天沒有任何 commit，GitHub 會自動停用所有 `schedule:` 排程
> （備援 cron 全停，準時觸發不受影響）。到 Actions 頁面按「Enable workflow」即可恢復。

> 備案：若不想用第三方服務，`scripts/register_punctual_tasks.ps1` 可註冊到 Windows 工作排程器
> （需要電腦開機）。

---

## Telegram 互動查詢

直接在跟機器人的聊天室輸入就能查股票，內容和網頁「🔍 個股分析 + 入場評估」是同一套計算。

| 輸入 | 回覆 |
|---|---|
| `2330`、`NVDA`、`台積電`、`$aapl`、`/q 2330` | 個股總覽：價格、入場結論與評分、持倉建議、技術面、外資籌碼、族群比較、相對大盤、基本面、評分依據 |
| `/chip 2330` | 三大法人近 5 日買賣超、融資融券、借券賣出餘額（台股） |
| `/news NVDA` | 近 2 週新聞：同一事件多家媒體的報導合併成一則（標示幾家報導），去掉節目 / 論壇 / 盤勢流水帳 / 排行榜 / 基金申報 / 報價頁，標 🟢 偏多 🔴 偏空 |
| `/deep 2330` | 深度分析：重大訊息、估值、持股變化、K 線形態 |
| `/ai 2330` | AI 進出場建議（目標價 / 停損 / 出場時機，需要 `GEMINI_API_KEY`） |
| `/wl`、`/add 2330`、`/del 2330` | 自選股清單（點按鈕直接查）、加入、移出 |
| `/help` | 使用說明；輸入 `/` 會跳出指令選單 |

**互動**：先回「⏳ 查詢中」，約 2~5 秒後同一則訊息變成結果卡片（價格、籌碼、相對大盤、基本面平行抓取；基本面快取 6 小時，啟動時先預載自選股）。卡片下方有按鈕：🔄 更新（原地刷新）、🏦 籌碼、📰 新聞、
🔬 深度分析、🤖 AI 建議、⭐ 加自選、🛡️ 設停損（現價 -8%）、📈 K 線。台股的族群比較要 1~2 分鐘，卡片會先出來，
算完後自動更新評分。名稱對到多檔時（例如輸入「電子」）會列出候選按鈕讓你選。排程推播上原本的 ⭐ / 🛡️ / 🤖 按鈕也由同一個程式處理。

**運作方式**：`.github/workflows/tg_bot.yml` 在 GitHub Actions 常駐（一輪約 5h45m，開跑時先排好下一輪接力；
每 3 小時的 schedule 是斷鏈保險）。公開 repo 的 Actions 不收費。交接空檔約 1 分鐘，期間傳的訊息接手後會補回；
停機超過 2 小時的舊訊息不回。改了機器人程式後，要等目前這輪結束才會換新版（想立刻生效：Actions → Telegram Bot →
取消正在跑的那一輪）。

**安全**：只回應 `TELEGRAM_CHAT_ID` 這個聊天室，其他人找到這個機器人也查不到東西。想多開放其他聊天室，
在 Secrets 加 `TG_ALLOWED_CHAT_IDS`（逗號分隔）。機器人的回覆一律靜音。

**第一次啟用**：push 後會自動開始；或 Actions → **Telegram Bot** → Run workflow。

---

## 手機版（Android 免費）

不用另外架主機、不用上架費：手機版就是現有 Streamlit 網站的另一個畫面，跟 Telegram 機器人用同一套資料。

**安裝（一次，約 1 分鐘）**
1. 手機用 Chrome 打開你的網站網址，後面加上 `?view=m`，例如 `https://你的app.streamlit.app/?view=m`。
2. 右上角 ⋮ →「加到主畫面」→ 名稱改成「台美股雷達」→ 新增。
3. 之後從主畫面的圖示打開，就像一個 App。

**使用**：上方搜尋 `2330`、`台積電`、`NVDA`；下方選 總覽 / 籌碼 / 新聞 / 深度 / AI；🔄 更新、⭐ 加自選、📈 K 線。
自選股和最近查過的股票會變成按鈕。台股族群比較在背景算，算完卡片自己更新。頁尾「完整版網站」回到原本的大儀表板。

**限制**
- Streamlit Community Cloud 的 App 約 12 小時沒人用會休眠，休眠後第一次打開要按「Yes, get this app back up」並等約 30~60 秒。
- 網站目前是公開的，任何知道網址的人都看得到（包含自選股）。想限制只有自己能看：Streamlit Cloud → 這個 App 的
  Settings → Sharing → 改成只允許指定的 email。
- 為什麼不做 APK / 獨立 App：需要一台常駐的 API 主機。Hugging Face Spaces 免費 CPU 自 2026 年中起新帳號已不太能用，
  Google Cloud Run 要綁信用卡，上架 Play 商店要 25 美元，所以先用「現有網站 + 主畫面捷徑」達到免費。

---

## 政策情境族群：2027 民主黨國會

**背景**：2026-11-03 期中選舉，依 AP / CBS 等初步結果，民主黨拿下**參眾兩院**；2027-01-03 新國會就任，
川普任期後半段為**分裂政府**。關稅、行政命令仍在白宮手上；新的減稅、去監管、預算刪減需要國會，難度大增；
國會監督聽證與預算 / 舉債上限攻防會變多。

清單在 `radar/analysis/policy_regime.py`，Dashboard「🧭 市場情緒 → 🏛️ 政策情境族群」可即時計算，
排程每週一 09:47 推一次週報（`policy_watch`，也可手動觸發）。

| 方向 | 族群 | 理由 | 美股代表 | 台股代表 |
|---|---|---|---|---|
| 🟢 受惠 | 健保 ACA / Medicaid | 延長 ACA 補貼、回補 Medicaid 是民主黨首要談判籌碼 | CNC MOH OSCR ELV HCA THC | — |
| 🟢 受惠 | 綠能 / 電網 | IRA 抵免不會再被砍、可能延長；電網為兩黨共識 | FSLR ENPH NEE PWR ETN GEV | 1513 1519 1503 9958 |
| 🟢 受惠 | 利率敏感 | 大規模財政刺激難過 → 殖利率下行 | XLU XLRE TLT IYR | 00679B 00687B |
| 🟢 受惠 | 必需消費 | 政策僵局 + 成長放緩時的防禦 | XLP PG KO WMT COST | 1216 2912 |
| 🟡 觀察 | 大型科技平台 | 基本面強，但反壟斷 / 隱私聽證增加 | AAPL MSFT GOOGL META AMZN | 2330 2317 3008 |
| 🟡 觀察 | 關稅 / 台灣出口鏈 | 國會可能限縮總統關稅權（利多），但白宮仍可另起關稅 | EWT SOXX | 2330 2454 2303 3711 |
| 🔴 受壓 | AI 資料中心 / 算力基建 | 多州新任州長主張資料中心暫停、電價與用水審查 | CRWV NBIS VST CEG SMCI VRT | 2382 3231 6669 2308 |
| 🔴 受壓 | 國防軍工 | 國防預算增幅需國會撥款，可能被卡或改分配 | LMT RTX NOC GD ITA | 2634 |
| 🔴 受壓 | 金融 / 去監管 | 去監管動能消失、監督加強、利差收窄 | XLF JPM GS SCHW KRE | — |
| 🔴 受壓 | 藥價 | 擴大 Medicare 議價是少數兩黨都想做的事 | PFE MRK BMY ABBV XLV | — |
| 🔴 受壓 | 傳統油氣 | 鑽探鬆綁類立法停滯（油價仍是主因） | XOM CVX OXY XLE | 6505 |

**怎麼讀「價格驗證」欄**：族群籃子近 20 日報酬減大盤（美股對 SPY、台股對 0050），
受惠族群跑贏 ≥2% =「市場已反映」，跑輸 ≥2% =「與假設相反」，其餘「尚未反映」。
它只描述價格是否支持假設，不預測未來。

**要盯的時間點**：2027-01 新國會就任 → 年度撥款 / 停擺期限 → 舉債上限 → ACA 補貼與 IRA 抵免談判 →
國會限縮關稅權法案 → 各州資料中心法規。

資料來源：[CBS 眾院結果](https://www.cbsnews.com/live-updates/house-election-results-2026/)、
[US News](https://www.usnews.com/news/national-news/articles/2026-midterm-election-results-maps-show-how-democrats-took-congress)、
[CNBC 投資影響](https://www.cnbc.com/2026/11/04/2026-midterms-investments.html)、
[Morgan Stanley](https://www.morganstanley.com/insights/articles/2026-election-market-impact-investor-guide)、
[Morningstar](https://www.morningstar.com/markets/us-midterms-how-markets-are-reacting-democrat-victory)。
結果仍屬初步，以 AP 最終認證為準。

---

## 本機開發與測試

```bash
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
copy .streamlit\secrets.toml.example .streamlit\secrets.toml   # 填入 token
.venv\Scripts\streamlit run app.py
```

> Windows 中文環境請先設 `set PYTHONUTF8=1`，否則 pip 讀 `requirements.txt` 的中文註解會報 cp950 錯誤。

離線測試（不打網路、不發 Telegram）：

```bash
python scripts/smoke_test_full.py --static     # 語法 / import 符號 / 排程覆蓋
python scripts/smoke_test_full.py              # 實際匯入全部模組 + fmt_* 空輸入
python scripts/check_conventions.py            # 專案慣例 (claim 回滾、silent except …)
python scripts/test_tg_regressions.py
python scripts/test_schedule_guard.py
python scripts/test_policy_regime.py
python scripts/test_core_fixes.py              # state 回滾 / 批次 / 體積防線 / 詞界比對 等回歸
python scripts/test_delivery_fixes.py          # 條件觸發送達 / 盤中推播回滾 / 新聞 AI 等待上限
python scripts/test_pick_review.py
python scripts/test_tabs_integration.py
python -m unittest discover -s scripts -p test_dashboard_ui.py   # 真實 Streamlit AppTest, 約 2 分鐘
```

---

## 更新紀錄

### 2026-12-30

**減少推播裡的重複內容。** 原則: 前一封「確定送達」的內容, 下一封不再印; 前一封沒送到就照印完整版。

- 盤前 08:15 / 08:30: 晨報送達後不再重印美股隔夜與 Fear & Greed; 強勢族群只在 08:15 列一次; AI 建議集中到 08:30 (少一次 Gemini)
- 晨報 08:00: 清晨美股收盤推播送達後, 美股只留一行漲跌、不重列板塊; AI 新聞與總經新聞合併同一事件, 昨夜新聞警報推過的不再列; 籌碼-價量模式不再列昨天 15:00 推過的同檔同模式。順便修正 "again" / "gains" 被當成 AI 新聞
- 台股中盤 / 美股中盤: 只列新出現的股票, 開盤名單縮成一行現況; 國際訊號與沒變的大盤狀態不重印
- 台股盤後 15:00: 加權、一句話、準確率、強弱族群、隔日建議各只出現一次; 持倉日報每個數字只印一次
- 美股收盤: 開盤時列過的台股潛力股縮成一行; 下午推過的組合風險警語不重複
- 盤中強勢股 / 弱勢股: 同一檔一天推一次, 漲跌幅再擴大 3 個百分點才再推
- 週日摘要: 週六已推完整版, 週日只推新消息 (沒有就不推); 同一則 Trump 言論不重複
- 新模組 `radar/core/push_seen.py`, 測試 `scripts/test_push_dedup_content.py` (24 項)

### 2026-12-23（第四輪隱藏 bug 稽核，12 項）
- **跌破停損當天不一定提醒**：TG 與每日建議的停損只在 09:29、10:59 檢查，11 點後跌破、美股晚上跌破都漏掉。現在台股 / 美股盤中每 30 分鐘、收盤後再檢查一次；美股用美東日期去重，跨過台北午夜不會重推；只認當天的 K 棒。
- **自選股 / 持倉可能整份消失**：Google Sheets 讀取失敗會被當成空清單，這時新增或刪除一檔就把整張表蓋掉。現在讀不到就不寫，並重試 3 次；寫入失敗會如實顯示失敗。
- **賣掉再買回誤報停損**：移除持倉時一併清掉停損；比買進日還早的舊停損不採用。
- **同一次跌破推兩封**：停損統一由 `holdings_tracker` 判斷，持倉盤中警報只管大跌與高點回吐。
- **跌破後停損多下移一天**：改記「哪一個停損價推過警報」，重設一次後就不再下移。
- **持股準確率**：超過 25 天沒驗收的預測不再拿錯日期的收盤價驗收。
- **台股月營收年增率一直空白**：FinMind 沒有 `last_year_revenue` 欄位，改用去年同月計算；月份標籤改成營收所屬月。
- **台股新股推播從來沒送出**：原本用的兩個 FinMind 資料集不存在，改用證交所「公開申購公告」（初上市 + 初上櫃，含實際承銷價）。沒辦公開申購抽籤的新股不會出現。
- **持倉分析沒有新聞**：改用相容新版 yfinance 格式的 `fetch_yahoo_news`，美股持倉也抓得到。
- **個股頁停損高於現價**：股價在月線下方時改用現價 −7%，月線改標「阻力」。
- **00981A、00679B 這類 ETF**：網頁新增自選、完整分析、批次清單都認得是台股。
- **追蹤紀錄**：同一天重複掃描只算一次；匯入 CSV 保留 0050 的前導零，並寫進 Google Sheets。
- **其他**：休市日橫幅不再顯示「開盤中」；美股新股單一價格不再顯示 $0，沒有價格寫「未定價」；`/closed 取消` 清掉所有停市標記（只取消一天用 `/closed 取消 2027-08-01`）。

### 2026-12-21（第三輪隱藏 bug 稽核，9 項）
- **停損跟著股價往下移**：每天收盤直接用當日建議覆蓋停損價，規則式備案是「現價 × 0.93」，股票每天小跌，停損就一路下移、永遠不會「跌破」；TG「🛡️ 設停損」也隔天被蓋掉。現在停損只能上調不能下調、TG 手動設的不覆蓋（跌破且推過警報後才允許重設），停損檢查也會讀持倉自己設的 `stop_price`。
- **大跌推過後跌破停損不再提醒**：持倉盤中警報每檔一天只推一次、不分種類 → 早上推「今日大跌」，下午跌破停損被吞掉。改成每檔「每種觸發」一天一次，跌破停損也不受 25 分鐘冷卻限制。
- **冷卻時間等於監控間隔**：持倉盤中警報與新聞警報的冷卻原本 30 分 = 監控間隔，下一輪常差幾秒被擋、延後一小時。改成 25 分。
- **新聞警報達上限後白燒 Gemini**：先跑 AI 影響分析才被每日推播上限擋下，之後每 30 分又重跑一次。現在上限已滿就不跑。
- **持股準確率對錯收盤價**：隔天假日或今天的 K 棒還沒出來，會拿預測當天的收盤驗收（漲跌 ≈ 0%）；美股持股永遠不會被驗收。現在用預測日後第一個真的收盤的交易日，美股也驗。
- **健康日報看不到推播失敗**：日報不看推播有沒有送成功，而檢查這項的 `daily_selfcheck.py` 沒被任何排程執行。日報現在會檢查過去 24h 推播失敗，並加進準時排程（台北 14:29，cron 14:32 留作備援，健康時也登記避免重跑）。
- **同一天第二位內部人買進不推**：去重 key 只到揭露日，加上申報人。
- **2027 台股休市表 + 颱風假**：備用假日表的 2027 春節等日期錯誤，已依證交所公告與 exchange_calendars 更正；春節封關後「只辦交割」的 2/2、2/3 行事曆套件沒有，另外補上。新增 TG 指令 `/closed`（`/closed 明天`、`/closed 2027-08-01`、`/closed 取消`）手動標記颱風停市，當天台股推播會跳過。
- **準時排程器偶爾重觸發**：斷鏈保險 cron 或 push 觸發的那輪沒有「上一輪做到哪」，一律補最近 10 分鐘。現在會查上一輪何時結束，從那裡接手。

### 2026-12-15（隱藏 bug 稽核，9 項）
- **去重表只增不減**：存檔時跟雲端那份取聯集，會把已清掉的舊 claim（`tw_open@日期` 這種一天一個）加回來，約 60 天會撐到 4 萬字；超過 Google Sheets 單格上限後去重 / 每日上限全部凍結（症狀是推播洗版）。聯集後再清一次超過 1 天的 claim。
- **監控重複推播**：準時排程器觸發的監控跟 cron 的監控原本分在兩個排隊組、可以同時跑（美股 09:45 / 10:15 剛好重疊），同一則警報推兩次。現在同一組。
- **昨天的突破被當成今天**：爆量突破 / 整理突破直接拿最後一根 K 棒當今天，休市日或台股剛開盤（今天的 K 棒還沒出）時會把昨天的「+5%、量 4 倍」再推一次。現在先檢查最後一根是不是今天。
- **晨報美股開休市錯一天**：台北 08:00 時紐約還是前一天 → 每週一都寫「美股今日休市」，感恩節 / 聖誕節當晚反而沒提醒。改用台北日期判斷今晚那一場。
- **AI 隔日上漲 Top 3**：Gemini 回 `3017.TW` / `3017奇鋐` 這種代號時名稱、價格空白、沒記進準確率；機率 0.62 被記成 0%。現在代號會整理、編造的代號丟掉、小數機率換成百分比。
- **逾時保護沒生效到結束**：卡住的檢查會拖住程式結束時的存檔（monitor 整批的「已推播」紀錄只在那時寫入），被 20 分鐘上限砍掉就整批沒存 → 下一輪全部重推。改用背景執行緒，不再拖住。
- **台股 ETF 被當美股**：006208、00981A、00679B 這類 6 碼 / 帶字母的代號以前被當美股（抓不到資料、評分停在「觀望」、突破警報不會觸發）。判斷集中到 `radar/core/market_code.py`，11 個地方改用它。
- **AI 潛力股重複計入準確率**：美股冬令時間開盤（22:59）跟盤中（00:29）跨過台北午夜，同一檔、同一個價格基準被記兩筆。現在同一檔同一訊號同一個價格日只記一筆。
- **09:00 前按「立即跑台股開盤分析」**：會用昨收記一筆今天的訊號，還擋掉 09:32 的正確紀錄。現在台股開盤前 / 休市日不記。

### 2026-12-14
- **小數四捨五入**：小於 0.1 的數字保留 2 位有效數字（`0.0000123456` → `0.000012`，以前會變 `0.00`）；`<code>` 裡的內容不再被改動。
- **Gemini 用量統計不再漏算**：每次執行各寫一筆自己的紀錄，存檔時同一天的紀錄取聯集，兩個排程同時結束也不會互蓋；前天以前的明細自動收成一筆合計，state 體積不會變大。舊格式的紀錄照常讀得到。
- 新聞的兩個一模一樣的時間格式函式合併成一個。

### 2026-12-12
- **Gemini 換成現行模型與 SDK**（新 `radar/analysis/gemini_client.py`，全專案 23 個模組統一走這裡）：
  原本寫死的 `gemini-2.5-flash` 已於 2026-12-01 被 Google 停用、請求被自動轉給較小的 `gemini-3.5-flash-lite`；
  原本用的 `google-generativeai` 套件 2025-11-30 已停止維護。現在用 `google-genai`，預設 `gemini-3.8-flash`，
  額度用完（429）或型號不存在（404）自動改用 `gemini-3.5-flash-lite`，5xx 重試一次；每次執行結束在 log 印出
  「[gemini] 本次執行呼叫 N 次（失敗 M）」。想換型號：GitHub → Settings → Secrets and variables → Actions →
  Variables 新增 `GEMINI_MODEL`（例如 `gemini-4-hydrogen`），不用改程式。
- **省下約 4 成 AI 用量**：每個推播 run 開頭都會先問 Gemini「2+3 等於多少」測 key，盤中監控一天約 42 次 → 拿掉，
  改由每日健康日報檢查一次（日報也會顯示實際回應的型號、是否在用備援）。
- **AI 數字和規則式備案分開標示**：盤後「隔日上漲」原本在 Gemini 失敗時用規則分數 ×7 編一個「上漲機率」、
  目標固定 +1.5%，跟 AI 版長得一模一樣；現在備案只標「規則篩選」不給機率，AI 版標「AI 估隔日上漲機率」。
  提示詞拿掉具體數字範例（原本範例寫 72%、82%，模型容易照抄）。
- **AI 準不準開始有紀錄**：隔日上漲紀錄多存「AI 或規則挑的」與 AI 給的機率，推播末的「近 30 天訊號表現」累積滿 5 筆後
  會多一行「AI 隔日上漲機率：平均說 X% · 實際 Y%」；美股時段的 AI 台股潛力股 Top 5 也開始記錄並驗收 5 日漲跌。
- 測試 `test_schedule_guard` 原本週末 / 假日跑會失敗（休市判斷），已固定成開盤日。
- **Gemini 用量控制**：
  - 每分鐘最多 8 次（`GEMINI_RPM` 可調），超過排隊等，不讓 Google 直接拒絕（15:00 盤後原本 1~2 分鐘內連打十幾次）。
  - 每次執行把用量累加到每日紀錄；晨報頁尾顯示「🤖 Gemini 昨日 N 次 · 失敗 M」，前一天有失敗時健康日報會推出來。
- **Gemini 減量**（平日約 50~60 次 → 約 30~40 次）：
  - 台股長線 Gemini 目標價停用：算出來的數字沒有任何推播或網頁顯示，而且用的是美股版 prompt（`TW_GEMINI_TARGETS`）。
  - 持倉分析每 5 檔一次呼叫（原本每檔一次、5 檔並行）。
  - IPO 評估一次問完全部（原本每檔一次）。
  - 催化劑摘要同一次執行內同一檔不重問（盤後原本會問兩次）。
  - 美股中盤：S&amp;P 500 相對昨收 ±0.5% 內不重跑 AI 觀點（跟台股中盤同規則，推播照送）。
- **催化劑不再把猜測寫成事實**：原本提示詞要求「找不到新聞也要寫題材、不要寫無催化劑」，範例還捏造「接獲 Meta 大單」；
  現在只能依新聞寫，沒有新聞時必須以「推測：」開頭、不可寫新聞沒有的客戶 / 訂單 / 數字。
- 持倉建議的規則式備案標記來源，AI 持倉準確率只算 AI 給的（備案的機率是 50±分數×5 湊的）。
- **手機排版第二輪**：
  - AI 文字的 Markdown 自動轉成 Telegram 格式（`**粗體**` → 粗體、`* 項目` → `• 項目`、`## 標題` → 粗體）。
    原本只有 4 個地方有轉，台股開盤 / 盤後、假日、美股收盤、分析師、川普政策等 AI 段落在手機上會看到一堆 `**` 和 `*`。
  - Telegram 機器人的回覆也走同一套手機排版；AI 進出場建議的「結論 / 進場時機 / 目標價 / 停損」欄位加粗、分段。
  - `/chip` 三大法人原本是等寬表格（約 33 字寬，手機會折行、「自營商」欄位對不齊），改成一天一行。
  - 台股的顏色改用台灣習慣（紅 = 買超 / 偏多、綠 = 賣超 / 偏空），美股維持綠漲紅跌。
  - 手機網頁版（`?view=m`）的內容也套用同樣的整理。
- **除錯三項**：
  - 持倉 AI 建議（5 檔一次問）：某一檔回了「信心：高」或「目標價 625~630」這種非數字內容，以前整批 5 檔都會退回規則建議；現在只有那一個欄位取預設值（範圍取第一個數字）。
  - 機器人的格式被 Telegram 拒收、改送純文字時，不會再出現 `&amp;`、`<b>` 這些亂碼。
  - `**` 只在一般文字裡轉成粗體：網址裡的 `**`、`2**10` 這種算式不再被誤轉（以前會讓整則訊息格式失效）。

### 2026-12-10
- **推播改成適合手機閱讀**（新 `radar/notify/mobile_layout.py`，`notifier.send_message` 送出前一律套用，
  所有模板都適用）：超過約 2 行寬的長行在「·」「|」處重新斷行、項目不被拆開；`------ 標題 ------` 改成粗體「▍標題」；
  縮排最多 4 格、去掉對齊用的空白；沒四捨五入的長小數自動改 2 位；文字中的裸 `&`（S&P、F&G）自動跳脫
  ——原本會讓 Telegram 解析失敗、整封退回純文字（粗體 / 連結全部消失）。`<pre>` / `<code>` 內容不動。
- 個別模板：盤中大盤警報拆成「名稱 + 現價」與「漲跌」兩行；美股開盤 / 中盤的財報提示只在 14 天內將公布或
  3 天內剛公布時顯示（開盤推播從約 88 行縮到 58 行）；政策情境族群改成名稱一行、數字一行；
  盤後總結族群 / 日韓產業漲幅、持倉日報現價 / 進場價補上四捨五入。
- **晨報「美股隔夜」指數標錯**：原本抓 SPY / QQQ / DIA（ETF）卻標成 S&amp;P500 / Nasdaq100 / 道瓊
  （顯示「S&amp;P500: 722.95」），改抓真正的指數（S&amp;P 500 7,243）。
- **「昨日推薦驗收」不再顯示過期結果**：結算日超過 7 天就不列（原本推薦紀錄一斷，會一直把舊結果當成昨日）。

### 2026-12-01
- **📱 手機版**（新 `radar/ui/mobile_view.py`，網址加 `?view=m`）：免費、加到主畫面就能像 App 一樣用，見〈手機版〉。
- **個股分析量比改成時間校正**（`entry_evaluator._stock_snapshot`）：盤中原本直接除整日均量，美股開盤 1 小時 NVDA
  顯示 0.12x 並被扣「量縮」分；改用 11/27 的 `intraday_volume` 時間校正（同時間點 1.36x）。網頁個股分析、
  Telegram 查詢、手機版都受影響。收盤後數值不變。
- **Telegram 查詢加速**：資料改成平行抓取、基本面快取 6 小時、啟動時預載名稱表 / 大盤 / 自選股，
  台股卡片從約 15 秒降到約 4 秒；按「更新」時沿用 10 分鐘內算好的族群比較。GitHub log 會印出每一步花的時間。
- **Telegram 新聞去重**：FinMind / Yahoo 與 Google News 一起抓，同一事件不同媒體、不同寫法的標題合併成一則
  （依「少見詞」重疊判斷，門檻用實際新聞人工檢查調整），過濾節目、論壇、盤勢流水帳、排行榜、MarketBeat 基金申報、
  報價頁與價格預測文；美股卡片顯示公司名稱。
- **Telegram 互動查詢**（新 `radar/notify/tg_bot.py`、`.github/workflows/tg_bot.yml`）：輸入代號 / 名稱 / `/q` 查個股，
  附籌碼、新聞、深度、AI 按鈕，詳見〈Telegram 互動查詢〉。`tg_callback_listener.py` 原本沒有任何排程在跑，
  所以推播訊息上的 ⭐ 加自選 / 🛡️ 停損 / 🤖 AI 按鈕按了都沒反應；現在由常駐機器人處理。
  順便修正：舊版會回應任何人的按鈕、把讀取位置寫進 Google Sheets 的監控狀態（可能蓋掉其他排程同時寫入的狀態），
  現在只回應自己的聊天室，讀取位置交給 Telegram 保存。
- **所有推播改成靜音**（`radar/notify/notifier.py`）：訊息照常送達，但手機不響鈴、不震動（包含原本會響的持倉新聞、
  🚨 / 🔴 高優先警報、開盤 / 收盤主推）。想恢復重要警報響鈴：在 workflow 的 `env` 加 `PUSH_SILENT: "0"`，
  或把 `notifier.py` 裡 `PUSH_SILENT` 的預設值 `"1"` 改成 `"0"`。

### 2026-11-27
- **GitHub 內建準時排程器**（`punctual_scheduler.yml`）：不需 cron-job.org 或個人 token，接力常駐、準點觸發全部
  18 個時間點（含盤中監控）。cron-job.org 改為備選。
- 遲到被擋下的推播每天發一則靜音提醒（休市日不提醒）；`tzdata` 加入 requirements（Windows 時區資料）。
- **修正誤報的「推播延遲提醒」**：已停用的 07:32 `morning_recap` cron 遲到 342 分被擋下時，誤報「準時觸發沒在運作」。
  移除該 cron 與其守衛；只有準時排程內的 slot 才提醒；準時 run 有跑但沒內容可推（例如沒有符合條件的股票）也不再誤報。
- **回測改「隔日開盤進場」**（`backtest_upside.py`、`backtest.py`）：原本用訊號當天收盤進場，但籌碼是收盤後才公布，
  勝率高估。現在 T 日收盤後產生訊號 → T+1 開盤進場（沒有開盤價才用 T+1 收盤），最後一天的訊號跳過。
  ⚠️ **歷史勝率會下降，不能和 2026-11-27 以前的數字直接比較。**
- **盤中量比改成「時間校正」**（新 `radar/data/intraday_volume.py`）：原本是「盤中累計量 ÷ 整日均量」，開盤 30 分正常量的
  股票只有 0.2，量能分數整個反向。現在 1.0 = 這個時間點的正常量（有 5 分 K 時用前 5 日同時段累計量，否則用日內量能曲線）。
  影響開盤選股、落後股、強勢 / 弱勢股警報、族群脈動；盤中強弱勢警報會比以前多一些（冷卻與每日上限不變）。
- **訊號紀錄搬到獨立工作表 `signals`**：不再受 Sheets 單格 5 萬字限制而裁掉舊訊號，準確率統計保留 2 年。
  第一次執行時自動把舊資料搬過去；工作表讀寫失敗時自動退回舊做法，不影響推播。
- **進階籌碼三指標從來沒有數值 → 修正**（`chip_advanced.py`）：千張大戶改用 `TaiwanStockHoldingSharesPer`
  並修正級距判斷（原本把 1~5 張散戶也算成大戶）、借券改用 `TaiwanDailyShortSaleBalances` 的借券賣出餘額、
  券商分點補上實際欄位並把「股」換成「張」。千張大戶與券商分點需要 FinMind 付費等級；免費等級時第一次被拒就停用該指標，不再每檔浪費額度。
- **日期改用台北 / 美東時間**（新 `radar/core/clock.py`）：伺服器是 UTC，台北 00:00~08:00 原本會拿到前一天，
  例如 Dashboard 週一早上被當成週末。美股相關（財報、IPO、8-K、美股開盤日）用美東日期。
- 新聞警報：同一則新聞同時命中持倉與主清單時，一定保留持倉版本（會響鈴），不再看哪個執行緒先跑完。
- GitHub Actions 升到 Node 24 版本（checkout v5、setup-python v6、cache v5），消除 Node 20 淘汰警告。
- **修正：盤後總結被「昨天晚到的 cron」擋掉**。11-26 的 15:03 收盤 cron 被 GitHub 延遲到 11-27 01:33 才跑並推播，
  去重用的是 16 小時時間窗 → 11-27 15:00 準時那次被當成「已推過」而跳過，當天盤後總結沒送。
  去重改成以「交易日」為單位（`收盤@2026-11-27`；美股用美東日期），昨天的晚到推播只會擋昨天。

### 2026-11-06
- **架構化**：98 個平鋪模組搬進 `radar/` 套件（core / data / notify / analysis / screeners / alerts / ui）。
- **推播延遲**：實測 GitHub cron 延遲 4~6.5 小時 → 新增 cron-job.org 準時觸發（`scripts/setup_cronjob_org.py`）、
  遲到守衛（不推過時的盤前 / 開盤內容）、去重窗 16 小時、快取 Python 環境、準時觸發獨立並發組。
- **除錯（三輪，約 85 項）**：推播遺失 / 重複（送達才登記、失敗回滾、部分送達、假日用排定日期）、
  state 回滾與 Sheets 單格上限、yfinance 併發拿錯股價、篩選器只掃代號最小的股票、升貼水訊號相反、
  自選股觸發從未送達、盤中合併推播失敗不回滾、Gemini 額度用完時急報永遠延後、
  00981A ETF 監控與股本資料從未成功解析等。完整清單與「仍待決定」項目見 `bug_audit_2026-11-06.md`。
- **政策情境族群**：2027 民主黨國會 / 分裂政府的受惠 / 受壓族群清單 + 相對大盤強弱驗證（每週一推播）。
- **安全**：移除 README / 範例檔中外洩的 Telegram Bot Token（**請到 @BotFather `/revoke` 換新 token**，
  舊 token 仍留在 git 歷史紀錄中）。

## 已知限制

> 稽核紀錄：`bug_audit_2026-11-06.md`（最新一輪，含「未修、待你決定」清單）、
> `隱藏bug稽核與修正_2026-10-22.md`、`bug_audit_2026-09-28.md`。

- FinMind 免費額度有每小時上限；首次全市場掃描約 30 秒，Streamlit cache 15 分鐘。
- yfinance 對上櫃 `.TWO` 回應較慢，強勢族群只取流動性前 200 檔。
- 去重狀態存 Google Sheets；未設定 `GCP_SERVICE_ACCOUNT_JSON` / `GOOGLE_SHEETS_ID` 時去重失效。
- 外部準時觸發沒設定前，GitHub cron 的時效性推播會被遲到守衛擋下（這是刻意的：寧可不推也不推過時內容）。
  不想要這個行為可設 `STALE_GUARD=0`。
