---
name: ami-ops
description: Deploy, operate and troubleshoot the 台電 AMI Dashboard on the QNAP NAS — use when asked to deploy/redeploy, check status or logs, handle a Taipower session expiry (AUTH failure), bump the version after a code change, back up the data, or verify that keeper/dashboard are healthy.
---

# 台電 AMI Dashboard 維運

架構與規則請看專案根目錄的 `CLAUDE.md`（arc42）。這份 skill 是可以直接照做的操作步驟。回覆使用者一律用繁體中文。

## 設定

NAS 連線資訊放在專案根目錄的 `deploy.env`（不進 git，範本是 `deploy.env.example`）：`NAS_SSH`（`~/.ssh/config` 的 Host）、`NAS_DIR`、`NAS_DOCKER`（QNAP 的 docker 完整路徑）、`NAS_URL`。下面的指令都先 `source deploy.env`。**不要**把這些值寫進任何會被 commit 的檔案。

如果 `deploy.env` 不存在（例如在新電腦上重建）：問使用者 NAS 的 SSH 主機名稱和資料夾，再照範本建立。

## 1. 改完程式後部署

1. 把 `version.py` 的 `VERSION` patch 號 +1。
2. 先在本機確認程式能載入：
   ```bash
   python3 -c "import app, keeper"
   ```
3. 在專案根目錄執行部署：
   ```bash
   ./deploy.sh
   ```
   它會把程式複製到 NAS，然後 `docker compose up -d --build`，**不會**動到 `data/` 和 `.env`。
4. 驗證：
   ```bash
   source deploy.env && curl -s "${NAS_URL}api/version"
   ```
   版本號要等於新的 `VERSION`；再用第 2 節的 `logs` 指令看 keeper 有沒有正常續命或同步。
5. 回覆使用者時寫出新的版本號。只有使用者要求時才 commit 或 push。

## 2. 狀態與 log

```bash
source deploy.env && ssh "$NAS_SSH" "cd $NAS_DIR && $NAS_DOCKER compose ps"
```

```bash
source deploy.env && ssh "$NAS_SSH" "$NAS_DOCKER logs --tail 50 ami-keeper"
```

```bash
source deploy.env && ssh "$NAS_SSH" "$NAS_DOCKER logs --tail 50 ami-web"
```

```bash
source deploy.env && curl -s "${NAS_URL}api/session"
```

正常情況下：

- keeper 每 10 分鐘出現一行 `keepalive ✓`，每 60 分鐘出現一行 `sync ✓ tokens=2 ...`。
- 台電逾時時會出現 `網路錯誤: ... → 60 秒後重試`，接著是 `重試 N:` 開頭的行；之後出現 `重試 N: keepalive ✓` 就表示接回來了，不必處理。
- `/api/session` 回傳的 `saved_at` 距離現在不超過 15 分鐘。

要在容器裡查資料庫：

```bash
source deploy.env && ssh "$NAS_SSH" "$NAS_DOCKER exec ami-keeper python -c 'import storage; ...'"
```

## 3. Session 失效（log 出現 `session 失效`，或 Discord 通知「需要重新登入」）

1. **先問使用者**：最近有沒有在別處登入台電網站或 App？同一帳號只能有一個登入，這是最常見的原因。
2. 請使用者自己處理（**不要**替他登入，也不要碰帳密）：
   - 在任一台電腦登入 <https://service.taipower.com.tw/ebpps2/login>。
   - 按 F12 → Application → Cookies，複製 `SESSION` 的值。
   - 貼到 dashboard 的「🔑 台電 session」欄，按「驗證並更新」。
3. 確認恢復：`/api/session` 的 `saved_at` 會更新，keeper 下一次 tick 出現 `✓`。
4. keeper 的 log 有 `session 壽命:` 這一行，記下 session 撐了多久，可以用來判斷 session 是否有固定壽命。

## 4. 備份資料

用 SQLite 線上備份，不必停機：

```bash
source deploy.env && ssh "$NAS_SSH" "$NAS_DOCKER exec ami-keeper python -c \"import sqlite3; s=sqlite3.connect('/app/data/ami.db'); d=sqlite3.connect('/app/data/ami-backup.db'); s.backup(d); d.close(); print('ok')\""
```

需要的話再用 `scp` 或 `ssh ... cat` 把 `data/ami-backup.db` 拉回 Mac。**不要**把 `state.json` 或 `.env` 的內容印出來。

## 5. 常見問題

| 症狀 | 原因與處理 |
|---|---|
| `compose ps` 沒有容器，或容器一直重啟 | 看 `docker logs`；通常是程式錯誤，修好後重跑 `./deploy.sh` |
| 同步出現 `✗ ... HTTP 5xx` 或網路錯誤 | 台電暫時有問題，keeper 下一輪會自己重試，不必處理 |
| 容器裡查不到外部網址 | compose 的 `dns:` 被拿掉了，要補回 1.1.1.1 / 8.8.8.8 |
| 時間或日期差 8 小時 | 檢查 `TZ=Asia/Taipei` 和映像檔裡的 tzdata |
| 尖峰警示誤報舊資料 | `settings.json` 的 `peak_alert_since` 不能早於 2024-10-29 |
| 想在 Mac 上跑 keeper | 先停掉 NAS 上的 `ami-keeper`（`docker compose stop ami-keeper`），兩邊不能同時跑 |

## 禁止事項

- 不要在 NAS 上動其他專案的容器（`docker ps` 看得到的其他容器都不是這個專案的）。
- 不要自己去登入台電，也不要提高同步頻率。
- 不要印出 cookie、webhook 或帳密。
