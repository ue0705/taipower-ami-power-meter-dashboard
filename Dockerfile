# 台電 AMI Dashboard: 網頁 (app.py) + 常駐同步 (keeper.py) 共用同一個映像檔
FROM python:3.12-slim

ENV TZ=Asia/Taipei \
    PYTHONUNBUFFERED=1 \
    PYTHONWARNINGS=ignore \
    AMI_DATA_DIR=/app/data

# tzdata: 抄表 08:00、尖離峰時段都要用台灣時間
RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements-docker.txt .
RUN pip install --no-cache-dir -r requirements-docker.txt

# 只放執行需要的程式 (login.py / backfill 等工具留在 Mac)
COPY version.py meters.py storage.py tariff.py fetch_ami.py bills.py ebill.py costs.py alerts.py keeper.py app.py tapo.py tapo_logger.py grid.py env.py outdoor.py health.py ./
COPY templates ./templates

# 建置時間 (deploy.sh 帶入), 網頁標題旁顯示
ARG BUILD_TIME=""
ENV AMI_BUILD_TIME=$BUILD_TIME

EXPOSE 8789
CMD ["python", "app.py", "--no-sync"]
