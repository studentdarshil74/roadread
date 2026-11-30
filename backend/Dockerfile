FROM python:3.11-slim

WORKDIR /app

# System dependencies required by OpenCV
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Ensure uploads directory is writable for non-root containers (e.g. Hugging Face Spaces UID 1000)
RUN mkdir -p /app/uploads && chmod -R 777 /app/uploads

ENV PYTHONUNBUFFERED=1 \
    CORS_ORIGINS="*" \
    DB_NAME="roadread" \
    ROADREAD_DEFAULT_ROAD_WIDTH_M="7.0" \
    ROADREAD_SURVEY_SPEED_KMH="25"

EXPOSE 7860

CMD ["sh", "-c", "uvicorn server:app --host 0.0.0.0 --port ${PORT:-7860}"]
