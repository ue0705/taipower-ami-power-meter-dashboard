# ⚡ 台電 AMI Dashboard：家庭數位孿生・電力篇

> 自架的台電智慧電表 (AMI) 儀表板：自動收集全部用電原始資料，換算電費、對帳、分析，並在異常用電時透過 Discord 示警。
> 執行環境：QNAP NAS 上的 Docker（24 小時不關機），網址 `http://<NAS_IP>:8789/`。

[English version below ↓](#english)

![Dashboard 總覽：本期電費估算、每日用電（尖峰／離峰、週末、國定假日底色）](docs/images/overview.png)

---

## 為什麼要做這個？

台電已經幫有智慧電表的用戶裝好 AMI，每 15 分鐘就記錄一筆用電度數。**但 AMI 提供的只是原始資料 (raw data)**：

- 要先登入台電帳單網站，才看得到一張一張的圖。
- 只有度數，沒有換算成錢；也不會和帳單核對。
- 只能一天一天、一個月一個月地翻，看不出趨勢與異常。
- 不會主動通知你：就算昨天有異常用電，除非你剛好去看，否則永遠不會知道。

本專案把這些原始資料**全部收回自己的資料庫**，再加上電價規則、帳單、假日表與示警規則，變成一個會「自己看電表、自己算帳、有問題主動通知」的儀表板。

### 家庭數位孿生 (Digital Twin)

**數位孿生**指的是：在數位世界裡建立一個和實體家庭同步的模型，讓家裡的能源狀態可以被看見、被分析、被即時反應。家庭能源有三條主線：**水、電、瓦斯**。本專案負責其中的**「電力」**這一環；瓦斯由另一個專案 gas-meter 負責，也跑在同一台 NAS 上。

只有 AMI 原始資料時，你擁有的是「紀錄」；加上 dashboard 的整理、分析與示警之後，才變成可以**管控**的系統。

### 實例：抓出在尖峰時段充電的電動車

林口的電表是**簡易型二段式時間電價**，尖峰電價大約是離峰的 2.5 倍（2025-10 起非夏月：尖峰 4.93、離峰 1.99 元／度）。電動車本來都排在離峰時段充電，但：

- **夏月**（6–9 月）平日尖峰從 **09:00** 開始，充電排程設在清晨、充到 08:00 左右結束，完全沒問題。
- **非夏月**（10–5 月）平日尖峰提早到 **06:00** 開始，充電排程卻沒有跟著改，06:00 之後的充電全部變成尖峰電價。

dashboard 的「尖峰充電警示」用每小時用電量來判斷：在計費尖峰時段裡，只要一小時用電 ≥ 門檻（預設 **2.5 kWh/h**，網頁上可調）就算一次警示。以 2026/11/20（週五）為例：

| 時段 | 用電 (kWh/h) | 計費時段 | 結果 |
|---|---|---|---|
| 03:00–05:00 | 5.8–6.0 | 離峰 | 正常充電，不警示 |
| 06:00 | 5.83 | **尖峰** | ⚠️ 警示 |
| 07:00 | 3.93 | **尖峰** | ⚠️ 警示 |
| 08:00 | 1.63 | 尖峰 | 低於門檻，不警示 |

![2026/11/20 每小時用電：06:00、07:00 兩根紅柱落在尖峰時段（淡紅底），且超過門檻虛線](docs/images/hourly-peak-charging.png)

以門檻 2 kWh/h 來算，近一年共抓到 **36 次、300 度**在尖峰時段用掉的電；如果改在離峰用，大約可以省下 **NT$912**。dashboard 上的「尖峰充電警示」卡片會列出每一次事件，門檻可以直接在網頁上改，點任一列就跳到當天的每小時圖：

![尖峰充電警示卡片：門檻設定、近一年統計、每次事件的時段與可省金額](docs/images/peak-alerts.png)

**通知時效**：台電 AMI 本身有延遲（實測通常 2–3 小時），再加上每小時同步一次，所以不是即時通知。不過**大多在事發後約 6 小時內**，Discord 就會收到類似這樣的訊息：

> ⚠️ 林口尖峰時段用電 ≥ 2.5 kWh/h
> 11/20(五) 06:00–08:00 尖峰用電 9.8 度 (最高 5.8 kWh/h), 若改離峰約可省 NT$29
> → 可能有電動車在尖峰充電, 請確認充電排程

收到後就能回頭對照監視器或充電樁紀錄，找出是哪一台車，盡快修改車子的充電時間設定，避免下一次再發生。**這正是「只有 AMI 資料」和「有 dashboard 管控與整理」的差別。**

---

## 功能

- **自動收集**：每 10 分鐘維持台電登入狀態，每小時同步兩個電號的 15 分鐘、日、月、年資料；歷史資料往回抓到台電保留的極限（約 5 年）。
- **電費換算**：二段式時間電價（夏月／非夏月、國定假日整天算離峰、單月超過 2000 度加價）與累進電價（雙月抄表、跨季節依天數分攤），2025-10-01 調價前後都有對應。
- **本期電費估算**：尚未出帳前就能預估這期大約要繳多少（含基本電費、公設分攤、電子帳單優惠）。
- **帳單核對**：自動到台電網站抓歷史帳單，逐期比對「台電帳單」、「費率重算」、「AMI 估算」三種數字。抓帳單的時機依下次抄表日推算，不必每小時去查。
- **尖峰充電警示**：門檻可調，有新事件就發 Discord。
- **圖表**：
  - 每日用電／電費：尖峰、離峰分色堆疊；每週分隔線；週末、國定假日有底色。
  - 單日每小時或每 15 分鐘：背景標出尖峰、離峰時段。
- **自動／日間／夜色主題**：預設夜色；「自動」依台北的日出、日落切換。每台裝置各自記住自己的選擇。

  <img src="docs/images/daily-dark.png" alt="夜色主題的每日用電圖" width="720">

- **Session 管理**：在任何一台電腦登入台電後，把 SESSION 貼到 dashboard 就能接手，不需要回到伺服器前操作。
- **Discord 通知**：session 失效、新帳單、尖峰警示都會通知。
- **Tapo 智慧插座**（選用，例如 P110M）：每 30 秒記錄功率、電壓、電流和今日／本月度數，dashboard 上可以看曲線和開關插座。只走區網本地協定，不經過雲端。
  - 設定：在 NAS 的 `.env` 加上 `TAPO_HOST`（插座 IP，多顆用逗號分隔；不能斷電的插座另外列在 `TAPO_GUARD`，關掉時要輸入 `yes pls off`）、`TAPO_USERNAME`、`TAPO_PASSWORD`（Tapo 帳密）；沒設定時這張卡片不會出現。
  - 新韌體要先在 Tapo App 打開「第三方相容性」，不然本地協定連不上。
  - dashboard 沒有登入，區網內任何人都能按開關。

## 架構

```
             ┌──────────── QNAP NAS (Docker) ────────────┐
台電 ebpps2 ◀─┤ ami-keeper  續命 / 同步 / 帳單 / 尖峰警示  ├─▶ Discord
(AMI + 帳單)  │      │                                    │
             │      ▼  data/ (ami.db, state.json, settings.json)
             │      ▲                                    │
瀏覽器 ──────▶┤ ami-web     Flask dashboard :8789          │
(手機/電腦)   │ ami-tapo    每 30 秒讀插座 (選用)           ├─▶ Tapo 插座 (區網)
             └────────────────────────────────────────────┘
```

詳細架構（arc42 格式）見 [CLAUDE.md](CLAUDE.md)。

---

## 部署

### 需要的東西

- QNAP NAS（或任何有 Docker 和 Docker Compose 的 Linux 主機），能連上網際網路。
- 一台可以用 SSH 金鑰連進 NAS 的電腦（本專案用 Mac）。
- 台電電子帳單網站帳號（<https://service.taipower.com.tw/ebpps2/>），而且電號已經有 AMI。
- （選用）Discord 頻道的 Webhook URL。

### 第一次部署

1. **設定 NAS 連線**：複製範本，填入 SSH 主機名稱（`~/.ssh/config` 的 Host）、NAS 上的資料夾、docker 執行檔路徑、dashboard 網址。`deploy.env` 不會進 git。
   ```bash
   cp deploy.env.example deploy.env
   ```
2. **建立 NAS 上的 `.env`**：在 NAS 的專案資料夾（`deploy.env` 的 `NAS_DIR`）建立 `.env`，權限設 600，內容參考 `.env.example`，只需要這三行，台電帳密**不必**放到 NAS：
   ```
   AMI_METERS=<電號>:林口:tou2,<電號>:陽明山:tiered
   DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...
   DASHBOARD_URL=http://<NAS_IP>:8789/
   ```
3. **部署**：在 Mac 的專案資料夾執行，會複製程式到 NAS、建立映像檔並啟動兩個容器。
   ```bash
   ./deploy.sh
   ```
4. **登入台電**：打開 `http://<NAS_IP>:8789/`，照下方「Session 過期時」的步驟貼上 SESSION。之後 keeper 會自動同步。
5. **（選用）補齊歷史資料**：歷史資料要在 Mac 上用 `backfill.py` 抓，再把 `ami.db` 複製到 NAS 的 `data/` 資料夾。

### 更新程式

改完程式後，把 `version.py` 的版本號加 1，再執行：

```bash
./deploy.sh
```

`deploy.sh` 只會更新程式，**不會動到** NAS 上的 `data/` 和 `.env`。

### 在 Mac 上直接跑（開發用）

```bash
cp .env.example .env                  # 填入台電帳密、AMI_METERS、Discord webhook
python3 -m pip install --user -r requirements.txt
python3 login.py                      # 開 Chrome 登入台電, session 存到 state.json
python3 -W ignore keeper.py           # 常駐同步
python3 -W ignore app.py --no-sync    # dashboard: http://127.0.0.1:8789/
```

> ⚠️ 同一時間只能有一套 keeper 在跑。正式環境在 NAS 上時，Mac 上不要再開 keeper。

---

## 使用方式

打開 `http://<NAS_IP>:8789/`，手機和電腦都可以。

| 區塊 | 內容 |
|---|---|
| 本期電費估算 | 兩個電號目前這期已用度數、流動電費，以及整期預估應繳金額 |
| 每日用電／電費 | 可切換 30–365 天，單位可選度數或元；林口分尖峰／離峰；週末、假日有底色 |
| 單日用電 | 選日期看每小時或每 15 分鐘的用電；背景標出計費尖峰／離峰時段 |
| ⚠️ 尖峰充電警示 | 調整門檻、看歷史事件；點一列會跳到那一天的每小時圖 |
| 帳單資訊 | 台電帳單、費率重算、AMI 估算三者逐期對照 |
| 🔑 台電 session | 顯示登入狀態；session 過期時在這裡貼新的 SESSION |
| 同步歷史／資料範圍 | 最近幾次同步的結果，以及資料庫裡每個電號的資料起訖日 |

### Session 過期時（Discord 會通知）

台電**同一個帳號只能有一個登入**：只要你在別的地方登入台電網站或 App，原本的 session 就會被踢掉。

1. 在任一台電腦用 Chrome 或 Edge 登入 [台電帳單網站](https://service.taipower.com.tw/ebpps2/login)。
2. 按 F12 → **Application** → **Cookies** → `https://service.taipower.com.tw`，複製 **SESSION** 那一列的 Value。
3. 貼到 dashboard 的「🔑 台電 session」欄，按「驗證並更新」。系統會先向台電驗證，**有效才儲存**。
4. 那台電腦**不要按登出**，直接關掉分頁就好。

### 看 log

在 Mac 的專案資料夾執行（會讀 `deploy.env` 的設定）：

```bash
source deploy.env && ssh "$NAS_SSH" "$NAS_DOCKER logs --tail 50 ami-keeper"
```

```bash
source deploy.env && ssh "$NAS_SSH" "$NAS_DOCKER logs --tail 50 ami-web"
```

```bash
source deploy.env && ssh "$NAS_SSH" "cd $NAS_DIR && $NAS_DOCKER compose ps"
```

也可以在 QNAP 的 Container Station → 容器 → `ami-keeper` → 日誌 裡看。

### 常見問題

| 狀況 | 處理方式 |
|---|---|
| Discord 通知「需要重新登入」 | 照上面「Session 過期時」的步驟貼新的 SESSION |
| dashboard 打不開 | 用上面的 `compose ps` 指令看容器狀態，再執行 `./deploy.sh` 重新部署 |
| 圖表少了今天的資料 | 正常現象，AMI 本身有數小時延遲 |
| 尖峰警示太多或太少 | 在警示區調整門檻後按「儲存門檻」，Discord 通知也會跟著改用新門檻 |

---

## 資料與隱私

- 所有資料都存在自己的 NAS：`data/ami.db`、`state.json`、`settings.json`，權限是 600 或 700。
- 台電帳號密碼只存在 Mac 的 `.env`，只有 `login.py` 會用到；NAS 上**沒有**台電帳密。
- 電號、NAS 連線資訊也不寫在程式裡，分別放在 `.env`（`AMI_METERS`）和 `deploy.env`。
- `.env`、`deploy.env`、`state.json`、資料庫、帳單 PDF 都在 `.gitignore` 裡，**不會**進 git。
- 儲存量：兩個電號每年約 12 MB；同步流量每天約 16 MB。

## 專案結構

| 檔案 | 用途 |
|---|---|
| `app.py`, `templates/index.html` | dashboard 網頁與 API |
| `keeper.py` | 常駐程式：續命、同步、帳單、尖峰警示、Discord 通知 |
| `fetch_ami.py` | 連線台電、管理 session、呼叫 AMI API |
| `storage.py` | SQLite 資料庫 |
| `tariff.py`, `costs.py` | 電價規則、國定假日、電費計算 |
| `ebill.py`, `bills.py` | 抓取與解析台電帳單 |
| `alerts.py` | 尖峰充電警示 |
| `tapo.py`, `tapo_logger.py` | Tapo 插座讀取、開關與每 30 秒紀錄（容器 `ami-tapo`） |
| `version.py` | 版本號與建置時間 |
| `login.py`, `backfill.py`, `verify_bills.py` | Mac 上的工具：登入、補歷史資料、帳單核對 |
| `meters.py` | 從 `.env` 讀電號設定（`AMI_METERS`） |
| `Dockerfile`, `compose.yaml`, `deploy.sh`, `deploy.env.example` | NAS 部署 |
| `CLAUDE.md`, `.claude/skills/` | 架構文件（arc42）與 AI 協作規則、維運 skill |

---
---

<a id="english"></a>

# ⚡ Taipower AMI Dashboard: Home Digital Twin, Electricity Edition

> A self-hosted dashboard for Taiwan Power Company (Taipower) AMI smart meters. It collects all raw readings, converts them to money, reconciles them with bills, analyses usage, and sends Discord alerts when consumption looks wrong.
> Runs in Docker on a QNAP NAS (always on) at `http://<NAS_IP>:8789/`.

![Dashboard overview: current-period estimate and daily usage with peak/off-peak, weekend and holiday shading](docs/images/overview.png)

## Why?

Taipower's AMI records consumption every 15 minutes, but **what it offers is raw data only**:

- You must log in to the billing website and click through one chart at a time.
- It shows kWh, not money, and never checks itself against your bill.
- You browse day by day or month by month, so trends and anomalies stay hidden.
- It never tells you anything: an anomaly yesterday stays unnoticed unless you happen to look.

This project **pulls every reading into a local database** and adds tariffs, bills, the holiday calendar and alert rules. The result is a system that watches the meter, does the accounting, and speaks up when something is wrong.

### Home digital twin

A **digital twin** is a digital model kept in sync with the physical home, so its energy state can be seen, analysed and acted upon. A home has three energy/utility lines: **water, electricity and gas**. This project covers **electricity**. Gas is handled by a sibling project, gas-meter, on the same NAS.

AMI alone gives you a *record*. A dashboard that organises, analyses and alerts turns it into something you can *control*.

### Real example: catching EV charging during peak hours

One meter (Linkou) is on a **two-period time-of-use tariff**. Peak energy costs about 2.5× off-peak (non-summer rates from Oct 2025: NT$4.93 vs NT$1.99 per kWh). The EVs were scheduled to charge off-peak, but:

- In **summer** (Jun–Sep), weekday peak starts at **09:00**. A charging window ending around 08:00 is fine.
- In **non-summer** months (Oct–May), weekday peak starts at **06:00**. The schedule was never changed, so everything charged after 06:00 was billed at the peak rate.

The *peak-charging alert* looks at hourly consumption. Any hour inside the billed peak period with usage ≥ a threshold (default **2.5 kWh/h**, adjustable in the UI) counts as an alert. On Fri 2026-11-20:

| Time | kWh/h | Billing period | Result |
|---|---|---|---|
| 03:00–05:00 | 5.8–6.0 | off-peak | normal charging, no alert |
| 06:00 | 5.83 | **peak** | ⚠️ alert |
| 07:00 | 3.93 | **peak** | ⚠️ alert |
| 08:00 | 1.63 | peak | below threshold |

![Hourly usage on 2026-11-20: the 06:00 and 07:00 bars are red (peak, pale-red background) and above the dashed threshold](docs/images/hourly-peak-charging.png)

With a threshold of 2 kWh/h, the past year had **36 events and 300 kWh** used at peak. Shifting that to off-peak would have saved about **NT$912**. The *peak-charging alert* card lists every event; the threshold can be changed in the page, and clicking a row opens that day's hourly chart:

![Peak-charging alert card: threshold, yearly totals, and each event with its savings](docs/images/peak-alerts.png)

**Latency**: Taipower's AMI data lags (typically 2–3 hours in practice), and the keeper syncs hourly, so alerts are not real-time. They **usually arrive within about 6 hours** of the event. That is enough to check the cameras or charger logs, identify the car, and fix its charging schedule before it happens again. **This is the difference between having AMI data and having a dashboard that organises and acts on it.**

## Features

- **Collection**: keeps the Taipower session alive every 10 minutes and syncs 15-minute, daily, monthly and yearly data for both meters every hour. History goes back as far as Taipower keeps it (about 5 years).
- **Cost conversion**:
  - Time-of-use tariff: summer/non-summer rates, national holidays billed fully off-peak, and a surcharge above 2000 kWh per month.
  - Tiered tariff: bi-monthly billing, pro-rated by days when a period spans seasons.
  - Both rate tables before and after the 2025-10-01 price change.
- **Current-period estimate**: projected amount due before the bill is issued, including basic fee, shared common-area fee and e-bill discount.
- **Bill reconciliation**: fetches bills from the Taipower website and compares, per period, the bill, a tariff recomputation and the AMI-based estimate. Bill checks are scheduled from the next meter-reading date, not polled hourly.
- **Peak-charging alerts**: adjustable threshold, with new events sent to Discord.
- **Charts**:
  - Daily: peak and off-peak stacked, week separators, and shading for weekends and holidays.
  - Single day, hourly or 15-minute: background shows the billed peak and off-peak periods.
- **Light/dark theme**: dark by default, remembered per device.

  <img src="docs/images/daily-dark.png" alt="Daily chart in the dark (night) theme" width="720">

- **Session handover**: log in to Taipower on any computer, then paste the SESSION cookie into the dashboard. No need to touch the server.
- **Discord notifications**: session expiry, new bills and peak alerts.
- **Tapo smart plug** (optional, e.g. P110M): logs power, voltage, current and today/month kWh every 30 seconds; the dashboard shows a chart and an on/off button. LAN-only local protocol, no cloud. Set `TAPO_HOST` (comma-separated for several plugs; list must-stay-on plugs in `TAPO_GUARD`, which then need the phrase `yes pls off` to switch off), `TAPO_USERNAME` and `TAPO_PASSWORD` in the NAS `.env`, and enable "Third-Party Compatibility" in the Tapo app on newer firmware.

## Deployment

Prerequisites:

- A QNAP NAS (or any Linux host with Docker and Docker Compose) with internet access.
- A computer with SSH key access to it.
- A Taipower e-bill account whose meters have AMI.
- Optionally, a Discord webhook.

1. Copy `deploy.env.example` to `deploy.env` and fill in the SSH host alias, NAS folder, docker path and dashboard URL. It is git-ignored.
2. Create `.env` (mode 600) in the NAS folder with `AMI_METERS=<meter no>:<name>:tou2|tiered,...`, `DISCORD_WEBHOOK_URL=...` and `DASHBOARD_URL=...`. Taipower credentials are not needed on the NAS.
3. Run `./deploy.sh`. It copies the code, builds the image and starts `ami-web` and `ami-keeper` with `restart: unless-stopped`, so they come back after a NAS reboot.
4. Open `http://<NAS_IP>:8789/` and paste a SESSION cookie (see below).
5. Optional: run `backfill.py` on the Mac for full history, then copy `ami.db` into the NAS `data/` folder.

To update: bump `VERSION` in `version.py`, then run `./deploy.sh`. The NAS `data/` folder and `.env` are never overwritten.

For local development on the Mac, see the Chinese section above (`login.py`, `keeper.py`, `app.py --no-sync`). Run only one keeper at a time.

## Usage

- **Dashboard sections**:
  - current-period estimate;
  - daily usage/cost;
  - single-day hourly view;
  - peak-charging alerts (click a row to open that day);
  - bill reconciliation;
  - Taipower session status;
  - sync history.
- **Session expired** (Discord tells you):
  - Taipower allows **one login per account**: logging in elsewhere invalidates the keeper's session.
  - To recover, log in to <https://service.taipower.com.tw/ebpps2/login> in Chrome or Edge.
  - Press F12, open Application → Cookies → `https://service.taipower.com.tw`, and copy the **SESSION** value.
  - Paste it into the "🔑 台電 session" card and press 驗證並更新 (Validate and update). It is saved only if Taipower accepts it.
  - Do **not** click log out on that computer; just close the tab.
- **Logs**:
  - `source deploy.env && ssh "$NAS_SSH" "$NAS_DOCKER logs --tail 50 ami-keeper"` (or `ami-web`).
  - Or Container Station → Containers → Logs.

## Data & privacy

- All data stays on your NAS (`data/`, mode 600/700).
- Taipower credentials live only in the Mac's `.env`, for `login.py`.
- Meter numbers and NAS connection details are not in the code: they live in `.env` (`AMI_METERS`) and `deploy.env`.
- `.env`, `deploy.env`, `state.json`, the database and bill PDFs are git-ignored.
- Storage grows about 12 MB per year for two meters; sync traffic is about 16 MB per day.

## Architecture

See [CLAUDE.md](CLAUDE.md) for the full arc42 architecture documentation and the rules for AI-assisted work on this repo.
