# Sentinel all-in-one image: supervisor runs the 5 demo services, chaos, loadgen,
# collector and the Sentinel API (+ built dashboard) on $PORT (Cloud Run default 8080).
# Build from the repo root:  docker build -f deploy/Dockerfile -t sentinel .

FROM node:20-slim AS dashboard
WORKDIR /dash
COPY dashboard/ ./
RUN if [ -f package.json ]; then (npm ci || npm install) && (npm run build || npx vite build); else mkdir -p dist; fi

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    PORT=8080 SENTINEL_API_HOST=0.0.0.0 SENTINEL_EXECUTOR=local SENTINEL_VAR=/app/var \
    SENTINEL_ARC_BIN=/opt/arc/arc-rc1 ARCNAVE_ROOT=/opt/arc
# bubblewrap = ArcMate's command sandbox
RUN apt-get update && apt-get install -y --no-install-recommends bubblewrap ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt ./
RUN pip install -r requirements.txt
# repo (see .dockerignore); vendor/arc (ArcMate binary bundle, fetched by deploy/cloudrun.sh via
# scripts/fetch_arc.sh) is moved to /opt/arc when present
COPY . .
COPY --from=dashboard /dash/dist dashboard/dist
RUN if [ -x vendor/arc/arc-rc1 ]; then mkdir -p /opt && mv vendor/arc /opt/arc; else mkdir -p /opt/arc; fi \
    && rm -rf vendor tests/__pycache__ \
    && useradd -m -u 10001 sentinel && mkdir -p /app/var && chown -R sentinel /app /opt/arc
USER sentinel
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8080')+'/api/overview',timeout=2)"
CMD ["python", "-m", "sentinel.supervisor"]
