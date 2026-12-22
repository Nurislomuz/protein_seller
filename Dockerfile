FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TMP_DATA_DIR=/tmp/universal_shop_bot

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Docker build paytida CSV dagi barcha mahsulotlarning real rasmlarini data/images/ ga yuklab qo'yadi
RUN python download_photos.py || true

CMD ["python", "-u", "bot.py"]
