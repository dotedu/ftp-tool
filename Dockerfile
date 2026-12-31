# Stage 1: Build Web Management Console SPA on the build platform (no QEMU emulation)
FROM --platform=$BUILDPLATFORM node:22-alpine AS ui-builder

WORKDIR /build/frontend
RUN npm install -g pnpm@12.30.1

COPY frontend/package.json frontend/pnpm-lock.yaml frontend/pnpm-workspace.yaml ./
RUN pnpm install --frozen-lockfile

COPY frontend/ ./
RUN pnpm build


# Stage 2: Lightweight Python Runtime
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    FILEFLOW_CONTAINER=1 \
    HOST=0.0.0.0 \
    PORT=8080 \
    TZ=Asia/Shanghai \
    LOG_LEVEL=info \
    DATA_DIR=/data \
    DOWNLOAD_DIR=/download \
    LOG_DIR=/var/log/fileflow

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /app /data /download /var/log/fileflow

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir --prefer-binary -r requirements.txt

COPY backend/ ./backend/
COPY --from=ui-builder /build/frontend/dist ./frontend/dist

# Optional runtime secret boundary: pass FILEFLOW_MASTER_KEY via environment only.
# Never bake keys into the image or persist key files under /data.
VOLUME ["/data", "/download", "/var/log/fileflow"]

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; port = os.environ.get('PORT', '8080'); urllib.request.urlopen(f'http://127.0.0.1:{port}/api/health', timeout=4)" || exit 1

CMD ["python", "-m", "backend.main"]
