# syntax=docker/dockerfile:1@sha256:4edf897a3ffa55b89f906fc8cc78afdb3f1834cc9c7083565e611a8a7d5fe99e
# All-in-one household image: API, metadata reader and collector in one
# container, with separate Python environments and a patched SQLite.

FROM python:3.14.8-slim@sha256:fbecd461fc72d21b2143c6eaba25143738079154a6d0ea3da3aec724f50eed4a AS sqlite
# The collector and publisher can both write the ledger. Debian trixie's
# 3.46.1-7+deb13u2 lacks the WAL-reset fix (sqlite.org/wal.html#walreset).
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev
ADD --checksum=sha256:c3408626159420e3096ff78825648787eb92e3e1250ecbae1ea096cfeb1fd782 \
    https://sqlite.org/2026/sqlite-amalgamation-3550000.zip /tmp/sqlite.zip
RUN python -m zipfile -e /tmp/sqlite.zip /tmp && \
    gcc -O2 -fPIC -shared -Wl,-soname,libsqlite3.so.0 -DSQLITE_THREADSAFE=1 -DSQLITE_USE_URI=1 \
        /tmp/sqlite-amalgamation-3550000/sqlite3.c -o /libsqlite3.so.0 -lm -ldl -pthread

FROM python:3.14.8-slim@sha256:fbecd461fc72d21b2143c6eaba25143738079154a6d0ea3da3aec724f50eed4a AS build
COPY --from=ghcr.io/astral-sh/uv:0.12.23@sha256:61d393e44e249f2e4b526b6c7ddcecce245946826e608e11c93ad4f5bba55b21 /uv /usr/local/bin/uv
ENV SOURCE_DATE_EPOCH=0
COPY packages/catalog-core /build/packages/catalog-core
RUN uv build --wheel /build/packages/catalog-core --out-dir /wheels

# API environment: /app/.venv (matches the split API image layout).
WORKDIR /build/apps/api
ENV UV_PROJECT_ENVIRONMENT=/app/.venv
COPY apps/api/pyproject.toml apps/api/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --no-install-package anibridge-catalog-core
COPY apps/api/app/ ./app/
COPY VERSION ./
COPY apps/api/alembic.ini ./alembic.ini
COPY apps/api/README.md apps/api/LICENSE ./
RUN uv sync --frozen --no-dev --no-editable --no-install-package anibridge-catalog-core \
    && uv pip install --python /app/.venv/bin/python --no-deps /wheels/anibridge_catalog_core-*.whl \
    && sha256sum /wheels/*.whl > /app/catalog-core-wheel.sha256

# Worker environment: /opt/worker (separate from the API environment).
WORKDIR /build/apps/catalog-worker
ENV UV_PROJECT_ENVIRONMENT=/opt/worker
COPY apps/catalog-worker/pyproject.toml apps/catalog-worker/uv.lock ./
COPY apps/catalog-worker/src ./src
RUN uv sync --frozen --no-dev --no-editable --no-install-package anibridge-catalog-core \
    && uv pip install --python /opt/worker/bin/python --no-deps /wheels/anibridge_catalog_core-*.whl \
    && sha256sum /wheels/*.whl > /opt/worker/catalog-core-wheel.sha256

FROM python:3.14.8-slim@sha256:fbecd461fc72d21b2143c6eaba25143738079154a6d0ea3da3aec724f50eed4a AS runtime
WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    gosu \
    supervisor \
    tini \
    && rm -rf /var/lib/apt/lists/*

COPY --from=sqlite /libsqlite3.so.0 /opt/sqlite/
# Register the library ahead of the distro's multiarch directory so every
# service and child process loads the patched version.
RUN echo /opt/sqlite > /etc/ld.so.conf.d/00-sqlite.conf && ldconfig \
    && python -c 'import sqlite3; assert sqlite3.sqlite_version_info >= (3, 51, 3)'

ARG PILOT_COMMIT=unknown
LABEL org.opencontainers.image.revision=$PILOT_COMMIT

ENV PATH="/app/.venv/bin:/opt/worker/bin:${PATH}" \
    PYTHONPATH=/opt \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

COPY --from=build /app/.venv /app/.venv
COPY --from=build /app/catalog-core-wheel.sha256 /app/catalog-core-wheel.sha256
COPY --from=build /build/apps/api/app /app/app
COPY --from=build /build/apps/api/VERSION /app/VERSION
COPY --from=build /build/apps/api/alembic.ini /app/alembic.ini
COPY --from=build /opt/worker /opt/worker
COPY docker/household /opt/household

COPY docker/aio/supervisord.conf /etc/supervisor/supervisord.conf
RUN ln -sf /etc/supervisor/supervisord.conf /etc/supervisord.conf \
    && install -d /config /data /downloads /state /read /demand /run/anibridge
COPY docker/aio/entrypoint.sh /usr/local/bin/anibridge-entrypoint
RUN chmod 0755 /usr/local/bin/anibridge-entrypoint

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-m", "household.status", "--health"]

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/anibridge-entrypoint"]
