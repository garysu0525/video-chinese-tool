FROM python:3.11-slim

# 安裝 ffmpeg 和 yt-dlp 系統依賴
RUN apt-get update && apt-get install -y \
    ffmpeg \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 安裝 Python 套件
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 複製程式碼
COPY app.py .
COPY templates/ templates/

# 建立輸出目錄（Railway Volume 掛載點）
RUN mkdir -p /data/output

# 環境變數
ENV OUTPUT_DIR=/data/output
ENV PORT=8080

EXPOSE 8080

CMD ["python", "app.py"]
