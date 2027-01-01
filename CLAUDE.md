# CLAUDE.md：台電 AMI Dashboard

本檔給在這個 repo 工作的 AI 助手（Claude Code）與維護者閱讀。前半是**工作規則**，後半是依 **arc42** 格式撰寫的架構文件。
使用者說明請看 [README.md](README.md)；部署與維運的操作步驟請用 skill [`.claude/skills/ami-ops`](.claude/skills/ami-ops/SKILL.md)。

## 工作規則（給 Claude）

- **語言**：回覆使用者一律用**繁體中文**，簡潔。
- **版本號**：每次改到 `*.py` 或 `templates/`，就把 `version.py` 的 `VERSION` patch 號 +1，並在回覆裡寫出新版本。dashboard 標題會顯示版本和 build 時間。
- **部署**：正式環境在 QNAP NAS 的 Docker 上。改完程式要執行 `./deploy.sh` 部署（連線設定在不進 git 的 `deploy.env`）；Mac 上**不要**再開 keeper（同一時間只能跑一套）。
- **個資不進 repo**：電號、NAS IP／SSH 主機／路徑、帳密、webhook 只能放在 `.env`、`deploy.env` 等被 git 忽略的檔案；文件裡用 `<NAS_IP>` 之類的佔位符。
- **機密**：
  - 不要印出 `.env`、`state.json` 的內容，也不要印出 SESSION cookie 或 Discord webhook 的值。
  - 不要把機密寫進程式碼，或任何會被 commit 的檔案。
- **台電登入**：
  - 不要替使用者輸入台電帳密或身分證號。登入一律由使用者自己做：執行 `login.py`，或在 dashboard 貼上 SESSION。
  - 不要自己去登入台電網站：同一個帳號只能有一個登入，會把 keeper 的 session 踢掉。
- **Git**：只有使用者要求時才 commit 或 push。commit 訊息結尾加上 Co-Authored-By。
- **不要做的事**：在背景輪詢台電、提高同步頻率（使用者選擇維持現狀）；改動 NAS 上其他專案的容器。
- **AUTH 失敗時**：先問使用者是不是在別處登入過台電，再懷疑是 session 到期。

---

# 架構文件（arc42）

## 1. 簡介與目標（Introduction and Goals）

**用途**：把台電 AMI 智慧電表的原始資料（15 分鐘一筆）收回本地，換算電費、和帳單對帳、分析用電，有異常時透過 Discord 示警。這個系統是「家庭數位孿生」中**電力**這一環，另外兩環是水和瓦斯，瓦斯由 gas-meter 專案負責。

**電號**：

電號屬於個資，不寫在 repo 裡；設定在 `.env` 的 `AMI_METERS`（格式 `電號:名稱:電價`，由 `meters.py` 讀取）。

| 名稱 | 電價 | 抄表週期 |
|---|---|---|
| 林口 | 表燈簡易型二段式時間電價 (`tou2`) | 每月 |
| 陽明山 | 累進電價 (`tiered`)，帳單在公司名下、稅另列 | 每兩個月 |

**主要需求**：
1. 無人值守：自動續命、同步、抓帳單，執行期間不需要 AI token。
2. 電費估算要和台電帳單對得上：費率重算誤差在 ±0.1 元以內，跨季節的期別誤差在 ±1.3 元以內。
3. 異常用電（尖峰充電）在事發後約 6 小時內發 Discord 通知。
4. dashboard 在區網內手機、電腦都能看，要比台電原本的介面好讀。

**品質目標**：可靠性（無人值守、自動恢復）> 正確性（電費、假日規則）> 隱私（資料不出家門）> 易用性。

**利害關係人**：屋主（唯一使用者，負責登入和處理通知）、AI 助手（開發與維運）。

## 2. 限制（Constraints）

| 限制 | 說明 |
|---|---|
| 台電沒有公開 API | 只能用 ebpps2 網站背後的 JSON API，必須帶登入 cookie（`SESSION`） |
| 登入有 Cloudflare 機器人驗證 | 只能由真人在真瀏覽器登入；**不能**繞過驗證 |
| 同一帳號只能一個登入 | 使用者在別處登入，keeper 的 session 就會失效 |
| AMI 資料延遲 | 15 分鐘資料通常延遲 2–3 小時 |
| AMI 資料保留期限 | 約 5 年（最早到 2021-12-31） |
| 執行環境 | QNAP NAS（x86_64，QTS 5.2，Container Station，Docker 27、Compose v2）；預設 DNS 查不到外部網址，所以要指定 dns |
| 無人值守 | 執行期間不能依賴 AI；只用 Python 與 Discord webhook |

## 3. 系統範圍與脈絡（Context and Scope）

```
[使用者瀏覽器] ──HTTP :8789──▶ [ami-web]
                                 │ SQLite (共用 data/)
[台電 ebpps2] ◀──HTTPS + SESSION── [ami-keeper] ──HTTPS──▶ [Discord webhook]
```

**外部介面**（base：`https://service.taipower.com.tw`）：

| 用途 | 路徑 |
|---|---|
| 登入（只有人用） | `/ebpps2/login` |
| 續命，並取得各電號的 token | `/ebpps2/bill/myebill-overview`（HTML，約 75 KB） |
| AMI 資料 | `/ebpps2/amichart/api/{fifteenlist,daylist,monthlist,yearlist}?enkey=<token>&day=|yyymm=|year=`（JSON；該日沒有資料時回 200、body 是空的） |
| 帳單 | `/ebpps2/bill/myebill-history/<token>/1` → `/ebpps2/bill/myebill-detail/...`（HTML） |
| Discord | `DISCORD_WEBHOOK_URL`（POST JSON） |
| 戶外溫濕度（中央氣象署，公開，免金鑰） | `https://cwaopendata.s3.ap-northeast-1.amazonaws.com/Observation/O-A0001-001.json` |
| 全台供電資訊（公開，免登入） | `/data/opendata/apply/file/d006020/001.json`（官網 `www.taipower.com.tw` 的資料檔會擋程式抓取，不要用） |

## 4. 解決方案策略（Solution Strategy）

- **登入與資料抓取分開**：人用瀏覽器登入（`login.py`，或在 dashboard 貼 SESSION），程式只拿 cookie，用 `requests` 呼叫 JSON API。
- **用續命維持 session**：每 10 分鐘打一次總覽頁，每 60 分鐘完整同步一次（15 分鐘資料抓 3 天、日資料 7 天、月資料 2 個月、年資料 1 年，重複抓到的資料直接覆寫）。
- **本地 SQLite** 是唯一的資料來源，dashboard 只讀資料庫，不直接打台電。
- **電價規則由帳單反推並驗證**：AMI 標的尖峰／離峰顏色不處理國定假日，帳單則把國定假日整天算離峰，所以另外維護一份假日表。
- **帳單抓取依抄表日排程**，不每小時去查。
- **單一映像檔、兩個容器**：web 和 keeper 分開，各自重啟互不影響。

## 5. 元件組成（Building Block View）

| 模組 | 職責 |
|---|---|
| `app.py` | Flask dashboard 與 API：`/api/daily`、`/api/compare`、`/api/cycle`、`/api/bills`、`/api/peak_alerts`、`/api/settings`、`/api/session`、`/api/status`、`/api/version` |
| `templates/index.html` | 單頁 UI（Chart.js 4）；週分隔與尖離峰背景用自訂 Chart.js plugin（`weekBands`、`periodBands`）畫；日間／夜色主題用 CSS 變數加 `THEMES` 物件 |
| `keeper.py` | 常駐主迴圈：`tick()` 負責續命或同步 → `check_bills()` → `check_peak_alerts()`；`notify()` 發 Discord（只有在 Mac 上才另外發系統通知） |
| `fetch_ami.py` | session 存取（`state.json`）、`check_login`、`discover_tokens`、`get_json`、`_harvest`、`adopt_session_value`（驗證貼上的 SESSION） |
| `storage.py` | SQLite schema 與寫入；資料表 `readings_15min`、`readings_day`、`readings_month`、`readings_year`、`sync_log`；開啟 WAL |
| `tariff.py` | 費率表（`TOU_RATES`、`TIERED_RATES`）、`holidays()`、`billing_color()`、`tou_period()`、`tiered_energy_fee()` |
| `costs.py` | `daily()`、`cycles()`、`current_cycle()`（本期估算）、`bill_check()` |
| `ebill.py` / `bills.py` | 帳單明細頁解析、`bills` 資料表、`due()` 判斷何時該抓帳單；`bills.py` 也能解析 PDF（`bill_text.py` 需要 pypdf，只在 Mac 上用） |
| `alerts.py` | 尖峰充電事件（`events()`）、`settings.json`（門檻）、`alerts_sent` 資料表（避免重複通知） |
| `grid.py` | 台電全台即時供電與供電燈號（`/api/grid`，頁首顯示）；讀台電開放資料，不需登入。頁首是有人開網頁才抓、快取 10 分鐘；`keeper.py` 的獨立執行緒另外每 10 分鐘（第 8、18…分；台電的更新頻率，檔案只有最新一筆）抓一筆存進 `grid_readings`，給「全台供電」圖表（`/api/grid/history`）。連續 144 次（24 小時）沒有新資料（連不上、改格式、發布時間沒變）發一次 Discord，計數存在 `data/grid_state.json`。此刻備轉率低於 10%（`LOW_RESERVE`，由「目前使用率」換算：100 ÷ 使用率 − 1，約等於使用率 91% 以上）時發 Discord，每小時最多一則，不限時段；不用 `reserve_rate`，那是當日尖峰的預估值、整天幾乎不變。圖表右軸畫此刻備轉率和 10% 門檻線（「一年／全部」沒有即時資料，畫當日尖峰的實績備轉容量率）。「一年／全部」用每日尖峰 `grid_daily`（2023-01-01 起）：每天 9 點後抓台電開放資料 `d006005`（完整但晚約一個月）和 `d006004`／`d006002`（只有備轉容量，負載由備轉容量 ÷ 備轉容量率反推，誤差 < 0.1%，之後會被實際值取代） |
| `health.py` | 首頁太陽（夜色是月亮）的笑臉／哭臉（`/api/health`）：看每種資料的最後一筆時間，超過門檻就列為有問題；門檻都比正常間隔寬，偶爾逾時一次不會變哭臉。新增同步資料時要在 `check()` 加一項 |
| `outdoor.py` | 戶外溫濕度：中央氣象署開放資料，測站列在 `STATIONS`（林口、天母、內湖；天母是暫代缺測的文化大學站，資料庫名稱仍是「陽明山」，恢復後改回 `A0A460`），每站每小時一筆，免金鑰；由 `keeper.py` 的獨立執行緒抓，存進 `env_readings`（home=`戶外`） |
| `env.py` / `env_push.py` | 溫濕度紀錄（HomePod）：HomeKit 只有 Apple 裝置讀得到，所以 `env_push.py` 在家裡的 Mac 上用 launchd 每 10 分鐘（切齊 00、10、20…分）跑「捷徑」讀值，POST 到 `/api/env`，NAS 存進 `env_readings`。捷徑 UUID 放在不進 git 的 `env_sensors.json`。這是唯一在 Mac 上常駐的部分，跟台電無關 |
| `meters.py` | 從 `.env` 的 `AMI_METERS` 讀電號、名稱、電價種類 |
| `tapo.py` / `tapo_logger.py` | Tapo 智慧插座（P110M，可多顆，`TAPO_HOST` 用逗號分隔）：python-kasa 本地協定（KLAP）讀功率／電壓／電流、開關；`tapo_logger.py` 每 30 秒寫入 `plug_readings`。`/api/plug` GET 每顆插座的最新讀數與功率曲線，POST `{host, on, confirm}` 開關；`TAPO_GUARD` 列的「常開」插座（冰箱、冷凍、NAS、深循環電池）關掉要 `confirm` = `yes pls off`。HS103 這類沒有計量的只顯示開關。原始讀數只留 48 小時（即時功率／電壓／電流）；用電長條讀插座自己記的歷史（`get_energy_data`，與 Tapo App 同一份），logger 每 15 分鐘存進 `plug_energy`（每小時留 3 天、每日與每月永久）。dashboard 範圍是天／月／年＝最近 24 小時／30 天／12 個月（往回推，不是日曆期間） |
| `version.py` | `VERSION`、`build_time()`（容器裡由 `AMI_BUILD_TIME` 帶入） |
| Mac 工具 | `login.py`（Playwright 加真的 Chrome）、`backfill.py`（`--meter`、`--gaps`）、`verify_bills.py`；`debug_login.py`、`explore.py`、`show_session.py` 是早期探索網站時用的 |

## 6. 執行流程（Runtime View）

**keeper 主迴圈**（每 10 分鐘一次 tick）：
1. 從 `state.json` 讀 session。
2. 每第 6 次 tick 做完整同步：`_harvest` → `check_bills` → `check_peak_alerts`；其他次只打總覽頁續命。
3. 成功時，如果檔案裡的 SESSION 沒有被別人換掉，才把 cookie 寫回 `state.json`，同時更新 `saved_at`。
4. 逾時或網路錯誤（含 sync 失敗）時不等下一輪：60、90、120 秒後重試續命（之後每 120 秒），一成功就回到每 10 分鐘；距上次成功超過 40 分鐘就不再密集重試。重試的 log 開頭是「重試 N:」。總覽頁逾時是連線 30 秒、讀取 60 秒（`fetch_ami.OVERVIEW_TIMEOUT`；TLS 握手算在連線逾時裡）。完整同步失敗時，下一個正常 tick（約 10 分鐘後）補做。
5. 失敗（AUTH）時發 Discord「需要重新登入」，最多 3 小時發一次，訊息會附上 session 撐了多久（log 另外印出最後一次成功請求距今幾分鐘）；之後持續重試，一偵測到新的 session 就恢復。

**重新登入（從 dashboard）**：`POST /api/session` → `adopt_session_value()` 用這個值打總覽頁，找得到電號才寫入 `state.json` → keeper 下一次 tick 自動接手。

**帳單**：`due()` 判斷到了「下次抄表日 + 3 天」才去抓，抓不到就每 12 小時重試，直到出現新帳單，然後發 Discord「台電新帳單」。

**尖峰警示**：同步後檢查最近 3 天、完整的計費尖峰小時（4 筆 15 分鐘讀數都有值）；用電 ≥ 門檻的連續小時合併成一筆事件。還沒通知過的就發 Discord，並記到 `alerts_sent`。第一次執行時把歷史事件全部標成「已通知」，不會補發。

## 7. 部署（Deployment View）

| 環境 | 內容 |
|---|---|
| **正式（NAS）** | QNAP NAS，SSH 金鑰登入。主機、資料夾、docker 路徑都在 `deploy.env`（`NAS_SSH`、`NAS_DIR`、`NAS_DOCKER`、`NAS_URL`）；QNAP 的 docker 不在 PATH 裡，要用完整路徑 |
| 容器 | `ami-web`（`app.py --no-sync`，port 8789，有 healthcheck）、`ami-keeper`（`keeper.py`）、`ami-tapo`（`tapo_logger.py`，沒設 `TAPO_*` 就待命）；都是 `restart: unless-stopped`、`TZ=Asia/Taipei`、`dns: 1.1.1.1 / 8.8.8.8`，log 用 json-file，5 MB × 3 |
| Volume | `./data` → `/app/data`（`ami.db`、`state.json`、`settings.json`）；NAS 的 `.env` 放 `AMI_METERS`、`DISCORD_WEBHOOK_URL`、`DASHBOARD_URL`、`TAPO_HOST`（逗號分隔）／`TAPO_GUARD`（常開插座）／`TAPO_USERNAME`／`TAPO_PASSWORD`（Tapo 帳密由使用者自己寫入；沒有台電帳密） |
| 部署 | 在 Mac 執行 `./deploy.sh`：讀 `deploy.env`，用 tar 經 ssh 複製程式（不含 data），再 `docker compose up -d --build`；映像檔只由 `ami-web` build 一次，部署完會刪掉被取代的舊映像檔，NAS 上不會累積 `<none>` 映像檔。**不要**用 `docker image prune`，會連其他專案的映像檔一起刪掉 |
| **開發（Mac）** | `/usr/bin/python3` 3.9；`requirements.txt`（含 playwright、browser-cookie3、pypdf）；Mac 上的 `ami.db` 停在 2026-12-12 切換時的狀態 |
| 同一台 NAS 上的其他專案 | 例如 gas-meter（瓦斯）：**不要動**其他專案的容器 |

## 8. 跨領域概念（Crosscutting Concepts）

- **時間**：所有日期都用台灣時間。計費期間的分界是抄表日早上 **08:00**（`tou_period(read_hour=8)`）。
- **尖峰／離峰**：以 AMI 的 `line_color` 為準：`#FF3333` 是尖峰、`#63D5B2` 是離峰、`#ffffff` 是缺資料。再用 `billing_color()` 把國定假日改成離峰。現行時段：夏月平日 09–24 點尖峰；非夏月平日 06–11、14–24 點尖峰；週末整天離峰。
- **國定假日**：只算「當天」，補假日帳單仍算尖峰。2025 年起加上 9/28、10/25、12/25。2026 年端午（11507 期）還有約 13 度對不上，尚未確定。
- **費率（含稅，2025-10-01 調價前 → 後）**：
  - 二段式：夏月尖峰／離峰 5.01／1.96 → 5.16／2.06；非夏月 4.78／1.89 → 4.93／1.99；當月超過 2000 度的部分 +1.02 → +1.04；基本電費每月 75 元。
  - 累進：每月 120 度以內 1.68 → 1.78；121–330 度夏月 2.45 → 2.55、非夏月 2.16 → 2.26。雙月計費時級距加倍，跨季節依天數分攤。更高級距尚未驗證。
- **公設分攤**：林口只出現在偶數月的帳單；陽明山每期都有。
- **SQLite**：開 WAL，`busy_timeout` 30 秒；web 和 keeper 兩個容器共用同一個 bind mount。
- **機密**：`state.json`、`.env` 權限 600；dashboard 的 SESSION 欄只能寫入、不會回顯；log 不印出 cookie。
- **資料夾**：環境變數 `AMI_DATA_DIR`（容器裡是 `/app/data`；沒設時就用程式所在的資料夾）。
- **電號設定**：`AMI_METERS`（`meters.py`）；`storage.METERS`、`tariff.METER_TARIFF`、`alerts.CUST` 都從這裡來。
- **CSRF 防護**：所有 POST API 都會檢查 `Origin`／`Sec-Fetch-Site`，跨站請求一律拒絕；有 body 的 API 只接受 `application/json`。

## 9. 架構決策（Architecture Decisions）

| # | 決策 | 理由 |
|---|---|---|
| AD-1 | 登入交給人、資料抓取用 cookie | Cloudflare 驗證不能也不應繞過；登入一次可以撐很久（實測超過 12 小時） |
| AD-2 | 費率從使用者自己的帳單反推 | 台電費率網頁抓不到；用帳單驗證最準 |
| AD-3 | 從網站抓帳單，不從 Gmail 抓 | 使用者指定；網站有完整欄位和抄表日 |
| AD-4 | 帳單依抄表日排程抓 | 避免無謂的請求 |
| AD-5 | 通知只用 Discord webhook | 執行期間不耗 AI token；手機會收到推播 |
| AD-6 | 同步頻率維持現狀（每天約 770 個請求、約 16 MB） | 使用者兩次選擇維持現狀，不要再提議降頻 |
| AD-7 | 在 dashboard 貼 SESSION | 不必在伺服器前跑 `login.py`，NAS 上也不用放台電帳密 |
| AD-8 | 部署到 NAS 的 Docker | Mac 會重開機，NAS 24 小時不關機，容器也會自動重啟 |
| AD-9 | 尖峰警示從 2024-10-29 開始算 | 更早的資料 AMI 是用現行時段規則著色的，但當時 23:00 還算離峰，會誤報 |

## 10. 品質需求（Quality Requirements）

| 情境 | 預期結果 |
|---|---|
| NAS 重開機 | 兩個容器自動起來；session 還有效的話就繼續同步 |
| 使用者在別處登入台電 | 10 分鐘內 keeper 偵測到失效 → Discord 通知 → 使用者貼上 SESSION → 下一次 tick 恢復 |
| 電動車在尖峰時段充電 | 約 6 小時內收到 Discord 警示，內容有時段、度數、可省多少錢 |
| 台電出了新帳單 | 抄表日 + 3 天起，每 12 小時查一次，抓到就通知 |
| 費率重算和帳單比對 | 全部 37 期誤差在 ±0.1 元以內，跨季節的期別在 ±1.3 元以內 |

## 11. 風險與技術債（Risks and Technical Debt）

- 台電改版網站或 API 格式 → 同步會失敗（sync_log 會出現 FAIL），需要改 `fetch_ami.py`、`ebill.py`。
- session 有沒有絕對壽命還不知道；keeper 失效時會記錄 session 撐了多久，可以用來判斷。從 2026-12 的 log 看，最後一次成功請求後約 30 分鐘沒打到台電就會 401（推測是閒置逾時，未證實），所以逾時後要快速重試。
- 國定假日表要每年維護：`tariff._TAIPOWER_OFF` 照台電公告的時間電價日曆表（目前到 2027 年），之後的年份只是推算；到期前（當年 10 月起）dashboard 顯示警告、keeper 每 30 天發一次 Discord；2026 年端午還有疑問。
- 累進電價的高級距費率還沒驗證。
- dashboard 沒有登入驗證（只在區網用）；SESSION 欄任何人都能寫入，但讀不到內容，無效的值也會被拒絕。Tapo 插座的開關按鈕也是區網內任何人都能按。
- Tapo 插座要開「第三方相容性」才能用 KLAP（新韌體預設的 TPAP 加密 python-kasa 0.13 不支援）；KLAP 走 HTTP、握手可被側錄後離線猜密碼，所以 Tapo 密碼要夠強。插座回傳資料含 Matter 配對碼，不可寫進 log 或資料庫。
- `plug_readings` 每 30 秒一筆、只留 48 小時；長期只存 `plug_energy` 的每日／每月用電（一年幾千筆）。插座本身每日歷史約只保留 90 天，所以 logger 要持續跑才不會漏。
- **常開插座（冰箱、冷凍、NAS、深循環電池）絕對不要拿來測試開關**；`tapo_logger.py` 只讀取，不送開關指令。
- Flask 用的是開發用伺服器；只在家用區網、使用量很小，目前可以接受。
- NAS 的 SSH 只能在區網使用，不可以轉發到外網；SSH 私鑰建議設定密語。
- 部分缺漏日台電本身就沒有資料：林口 2022-01-07、01-08、2026-05-04；陽明山 7 天。

## 12. 名詞表（Glossary）

| 名詞 | 說明 |
|---|---|
| AMI | Advanced Metering Infrastructure，智慧電表系統，每 15 分鐘一筆讀數 |
| ebpps2 | 台電電子帳單／帳務網站，AMI 圖表也掛在這個網站底下 |
| SESSION | ebpps2 的登入 cookie（Spring Session），keeper 唯一需要的認證 |
| token / enkey | 各電號在 AMI API 用的加密代碼，跟 session 綁在一起 |
| 二段式 (tou2) | 表燈簡易型二段式時間電價：尖峰／離峰兩種價格 |
| 累進 (tiered) | 依用電量分級距計價 |
| 夏月 | 6/1–9/30 |
| 期別 (period) | 帳單的民國年月，例如 `11512` |
| 公設 | 公共設施電費分攤 |
| 數位孿生 | 在數位世界建立一個和實體家庭同步的模型；本系統負責其中的電力 |
