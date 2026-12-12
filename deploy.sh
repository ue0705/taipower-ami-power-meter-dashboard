#!/bin/bash
# 把程式部署到 NAS 的 Docker (NAS 上的 data/ 與 .env 不會被覆蓋)
#   ./deploy.sh            更新程式並重建、重啟兩個容器
# 連線設定放在 deploy.env (不進 git), 範本見 deploy.env.example
set -euo pipefail
cd "$(dirname "$0")"
[ -f deploy.env ] || { echo "✗ 找不到 deploy.env, 請先 cp deploy.env.example deploy.env 並填入"; exit 1; }
source deploy.env

FILES="Dockerfile compose.yaml requirements-docker.txt version.py meters.py storage.py tariff.py fetch_ami.py bills.py ebill.py costs.py alerts.py keeper.py app.py templates"
BUILD_TIME=$(date '+%Y-%m-%dT%H:%M:%S')

echo "→ 複製程式到 $NAS_SSH:$NAS_DIR"
ssh "$NAS_SSH" "mkdir -p $NAS_DIR/data && chmod 700 $NAS_DIR/data"
COPYFILE_DISABLE=1 tar --no-xattrs -czf - $FILES | ssh "$NAS_SSH" "cd $NAS_DIR && tar xzf - --no-same-owner"

echo "→ 重建映像檔並重啟 (build $BUILD_TIME)"
ssh "$NAS_SSH" "cd $NAS_DIR && BUILD_TIME=$BUILD_TIME $NAS_DOCKER compose up -d --build --remove-orphans && $NAS_DOCKER compose ps"
echo "✓ 完成: $NAS_URL"
