# syntax=docker/dockerfile:1
# --- Stage 1: Build dependencies ---
FROM python:3.14-slim AS base

WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    curl \
    gosu \
    && rm -rf /var/lib/apt/lists/*

# --- Stage 2: Install Python dependencies ---
FROM base AS deps
COPY --from=ghcr.io/astral-sh/uv:0.10.0 /uv /usr/local/bin/uv
COPY apps/api/pyproject.toml ./pyproject.toml
COPY apps/api/uv.lock ./uv.lock
RUN uv sync --frozen --no-install-project
COPY apps/api/app/ ./app/
COPY VERSION ./
COPY apps/api/alembic.ini ./alembic.ini
RUN uv sync --frozen --no-editable

# --- Stage 3: Copy source and create non-root user ---
FROM base AS final
WORKDIR /app

# Create default non-root user/group (IDs will be adjusted at runtime via entrypoint)
RUN addgroup --system appgroup && adduser --system --group appuser

ENV PATH="/app/.venv/bin:${PATH}"
COPY --from=deps /app/.venv /app/.venv

# Optional browser for BROWSER_CHALLENGE_SOLVING (off unless built with
# --build-arg ANIBRIDGE_BROWSER=true): Patchright's Chromium plus only its
# runtime libraries, Xvfb (aniworld runs Chromium headed) and one font.
# Browsers live in a root-owned, world-readable path used by appuser.
# Chromium also needs a writable $HOME (crashpad database, profile caches);
# system users default to /nonexistent, so appuser gets a real home here.
ARG ANIBRIDGE_BROWSER=false
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
RUN if [ "${ANIBRIDGE_BROWSER}" = "true" ]; then \
      apt-get update \
      && apt-get install -y --no-install-recommends \
        xvfb fonts-liberation \
        libasound2t64 libatk-bridge2.0-0t64 libatk1.0-0t64 libatspi2.0-0t64 \
        libcairo2 libcups2t64 libdbus-1-3 libdrm2 libgbm1 libglib2.0-0t64 \
        libnspr4 libnss3 libpango-1.0-0 libx11-6 libxcb1 libxcomposite1 \
        libxdamage1 libxext6 libxfixes3 libxkbcommon0 libxrandr2 \
      && python -m patchright install --no-shell chromium \
      && install -d -m 0700 -o appuser -g appgroup /home/appuser \
      && usermod -d /home/appuser appuser \
      && rm -rf /var/lib/apt/lists/* /root/.cache; \
    fi

COPY apps/api/app/ ./app/
COPY VERSION ./
COPY apps/api/alembic.ini ./alembic.ini

# Prepare writable data directory for runtime mounts (ownership finalized at runtime)
RUN mkdir -p /data

COPY docker/entrypoint.sh /entrypoint.sh
RUN sed -i 's/\r$//' /entrypoint.sh && chmod +x /entrypoint.sh

USER root

EXPOSE 8000

# Healthcheck for FastAPI
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD curl --fail --silent http://localhost:8000/health || exit 1

ENTRYPOINT ["/entrypoint.sh"]
CMD ["python", "-m", "app.main"]
