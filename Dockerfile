FROM python:3.12-slim

# ffmpeg video ke liye, cairo engine ke liye, Hindi font subtitle ke liye
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg libcairo2-dev pkg-config gcc \
    fonts-noto-core fonts-noto-devanagari fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py cutout_engine.py index.html manifest.json sw.js ./
COPY icons ./icons
RUN mkdir -p uploads outputs

ENV PORT=10000
EXPOSE 10000
# 1 worker (render jobs memory me hain), lamba timeout render ke liye
CMD ["sh", "-c", "gunicorn --bind 0.0.0.0:${PORT} --workers 1 --threads 4 --timeout 900 app:app"]
