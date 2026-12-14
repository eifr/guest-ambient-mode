# syntax=docker/dockerfile:1
# Guest Ambient Mode — small ARM-friendly image (Raspberry Pi 3B, arm/v7 or arm64).
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# iproute2 = `ip neigh` (ARP table), iputils-ping = ICMP presence probes, curl = healthcheck
RUN apt-get update \
    && apt-get install -y --no-install-recommends iproute2 iputils-ping curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY backend/requirements.txt /app/backend/requirements.txt
RUN pip install --no-cache-dir -r /app/backend/requirements.txt

COPY backend /app/backend
COPY frontend /app/frontend
RUN mkdir -p /data/fallback_media

ENV PYTHONPATH=/app/backend \
    FRONTEND_DIR=/app/frontend \
    FALLBACK_MEDIA_DIR=/data/fallback_media \
    HOST=0.0.0.0 \
    PORT=8000

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/healthz || exit 1

# Single worker keeps the footprint predictable (~90 MB RSS). The app itself
# runs the presence monitor and picker maintenance as in-process asyncio tasks.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-access-log"]
