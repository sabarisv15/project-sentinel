# Sentinel all-in-one image: supervisor runs the 5 demo services, chaos, loadgen, collector, the Sentinel API
# (+ built dashboard) and the ArcMate (arc-harness) agents on $PORT (Cloud Run default 8080).
# Build from the repo root:  docker build -f deploy/Dockerfile -t sentinel .
#
# The runtime stage carries the ArcNave sandbox stack ("Arcnave Sandbox Full Stack Specification", sections 1 + 3):
# bubblewrap, PDF/OCR/Office/media CLIs, Node 20 + Playwright Chromium (SwiftShader WebGL) and the Python document /
# data stack, installed system-wide under /usr, /usr/local and /opt so every bwrap sandbox ArcMate starts sees them
# read-only. No Rust toolchain: arc-harness ships prebuilt (scripts/fetch_arc.sh -> vendor/arc -> /opt/arc).
# deploy/verify_sandbox.sh checks the stack inside bwrap (section 4); GET /api/arcmate/status reports it.

# ---- 1. dashboard (static build) ------------------------------------------------------------------------------------
FROM node:20-bookworm-slim AS dashboard
WORKDIR /dash
COPY dashboard/ ./
RUN if [ -f package.json ]; then (npm ci || npm install) && (npm run build || npx vite build); else mkdir -p dist; fi

# ---- 2. Node tools: Node 20 runtime, global playwright/sharp/docx/pptxgenjs, Playwright Chromium ---------------------
FROM node:20-bookworm-slim AS nodetools
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/arcnave/ms-playwright NPM_CONFIG_UPDATE_NOTIFIER=false NPM_CONFIG_FUND=false
RUN npm install -g --omit=dev playwright sharp docx pptxgenjs \
    && mkdir -p /opt/arcnave/ms-playwright \
    && playwright install chromium \
    && chmod -R a+rX /opt/arcnave/ms-playwright /usr/local/lib/node_modules \
    && npm cache clean --force && rm -rf /root/.npm /tmp/*

# ---- 3. runtime -----------------------------------------------------------------------------------------------------
FROM ubuntu:24.04
ARG DEBIAN_FRONTEND=noninteractive
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_BREAK_SYSTEM_PACKAGES=1 LANG=C.UTF-8 LC_ALL=C.UTF-8 \
    PORT=8080 SENTINEL_API_HOST=0.0.0.0 SENTINEL_EXECUTOR=local SENTINEL_VAR=/app/var \
    SENTINEL_ARC_BIN=/opt/arc/arc-rc1 ARCNAVE_ROOT=/opt/arc \
    PLAYWRIGHT_BROWSERS_PATH=/opt/arcnave/ms-playwright NODE_PATH=/usr/local/lib/node_modules \
    SAL_USE_VCLPLUGIN=svp MPLBACKEND=Agg

# 3a. system packages (spec section 3 step 1) + fonts for rendered PDFs/charts; `file` and python-is-python3 for agents
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates bubblewrap socat curl wget git jq ripgrep sqlite3 zip unzip file xz-utils \
      build-essential pkg-config \
      poppler-utils tesseract-ocr tesseract-ocr-eng \
      libreoffice-core libreoffice-writer libreoffice-calc libreoffice-impress \
      ghostscript imagemagick ffmpeg pandoc \
      python3 python3-pip python3-venv python3-dev python-is-python3 \
      fonts-dejavu-core fonts-liberation fontconfig \
    && rm -rf /var/lib/apt/lists/*

# 3b. Node 20 + global modules + Chromium from stage 2 (spec steps 2-4, shared /opt/arcnave/ms-playwright cache);
#     `playwright install-deps` adds Chromium's OS libraries (the --with-deps part) for this Ubuntu release.
COPY --from=nodetools /usr/local/bin/node /usr/local/bin/node
COPY --from=nodetools /usr/local/lib/node_modules /usr/local/lib/node_modules
COPY --from=nodetools /opt/arcnave/ms-playwright /opt/arcnave/ms-playwright
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && ln -s ../lib/node_modules/playwright/cli.js /usr/local/bin/playwright \
    && apt-get update && playwright install-deps chromium && rm -rf /var/lib/apt/lists/* \
    && chmod -R a+rX /opt/arcnave /usr/local/lib/node_modules \
    && node --version && npm --version

# 3c. Python: Sentinel's requirements + the document/OCR/office/data stack (spec step 5), system-wide
#     (/usr/local/lib/python3.12/dist-packages) so the bwrap sandbox sees it; no --user installs.
WORKDIR /app
COPY requirements.txt ./
RUN python3 -m pip install --ignore-installed -r requirements.txt \
      pymupdf pdfplumber pypdf pypdfium2 pdf2image pytesseract reportlab \
      openpyxl xlrd python-docx python-pptx \
      numpy pandas scipy matplotlib pillow pillow-heif opencv-python-headless \
      beautifulsoup4 lxml requests pyyaml markdown-it-py markdownify pytest \
    && python3 -c "import matplotlib.font_manager" \
    && rm -rf /root/.cache /tmp/*

# repo (see .dockerignore); vendor/arc (ArcMate binary bundle, fetched by deploy/cloudrun.sh via
# scripts/fetch_arc.sh) is moved to /opt/arc when present (whole bundle, including apps/web). sentinelctl goes to
# /usr/local/bin so every ArcMate's shell has it (the sandbox PATH is fixed; before, only a mate that had loaded the
# sentinel-oncall skill could reach it, so a mail-only mate could not even check whether Gmail was connected)
COPY . .
COPY --from=dashboard /dash/dist dashboard/dist
RUN if [ -x vendor/arc/arc-rc1 ]; then mkdir -p /opt && mv vendor/arc /opt/arc; else mkdir -p /opt/arc; fi \
    && rm -rf vendor tests/__pycache__ \
    && chmod +x deploy/verify_sandbox.sh \
    && install -m 0755 arcmate/skills/sentinel-oncall/sentinelctl /usr/local/bin/sentinelctl \
    && (userdel -r ubuntu 2>/dev/null || true) \
    && useradd -m -u 10001 sentinel && mkdir -p /app/var && chown -R sentinel /app /opt/arc
USER sentinel
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s CMD python3 -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8080')+'/api/overview',timeout=2)"
CMD ["python3", "-m", "sentinel.supervisor"]
