# Multi-arch (amd64 + arm64) image for the Strava webhook service.
#
# The image runs as a non-root user. The processed-activity state file lives
# at /data/processed.json by default — mount a volume there to keep state
# across container restarts.

FROM python:3.12-slim AS base

# Don't write .pyc files; flush stdout/stderr immediately. Standard hygiene
# for containerized Python.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Install deps first to maximize Docker layer cache hits on code-only changes.
COPY requirements.txt .
RUN pip install -r requirements.txt

# Copy the application source.
COPY app ./app
COPY scripts ./scripts

# Create the state directory and a non-root user that owns it.
RUN mkdir -p /data \
 && useradd --system --uid 10001 --home /app strava \
 && chown -R strava:strava /app /data

USER strava

EXPOSE 8000

# Simple liveness probe so `docker ps` reflects health.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; \
sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).status == 200 else 1)"

CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
