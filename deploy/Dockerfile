# Sentinel all-in-one image: supervisor runs the 5 demo services, chaos, loadgen,
# collector and the Sentinel API (+ built dashboard) on $PORT (Cloud Run default 8080).
# Build from the repo root:  docker build -f deploy/Dockerfile -t sentinel .

FROM node:20-slim AS dashboard
WORKDIR /dash
COPY dashboard/ ./
RUN if [ -f package.json ]; then (npm ci || npm install) && (npm run build || npx vite build); else mkdir -p dist; fi

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    PORT=8080 SENTINEL_API_HOST=0.0.0.0 SENTINEL_EXECUTOR=local SENTINEL_VAR=/app/var
WORKDIR /app
COPY requirements.txt ./
RUN pip install -r requirements.txt
COPY services/ services/
COPY sentinel/ sentinel/
COPY eval/ eval/
COPY CONTRACT.md README.md ./
COPY --from=dashboard /dash/dist dashboard/dist
RUN useradd -m -u 10001 sentinel && mkdir -p /app/var && chown -R sentinel /app
USER sentinel
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8080')+'/api/overview',timeout=2)"
CMD ["python", "-m", "sentinel.supervisor"]
