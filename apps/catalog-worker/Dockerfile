# syntax=docker/dockerfile:1@sha256:4edf897a3ffa55b89f906fc8cc78afdb3f1834cc9c7083565e611a8a7d5fe99e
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
WORKDIR /build/apps/catalog-worker
ENV UV_PROJECT_ENVIRONMENT=/app/.venv
COPY apps/catalog-worker/pyproject.toml apps/catalog-worker/uv.lock ./
COPY apps/catalog-worker/src ./src
RUN uv sync --frozen --no-dev --no-editable --no-install-package anibridge-catalog-core \
    && uv pip install --python /app/.venv/bin/python --no-deps /wheels/anibridge_catalog_core-*.whl \
    && sha256sum /wheels/*.whl > /app/catalog-core-wheel.sha256

FROM build AS test-dependencies
# Keep the frozen test tools separate from the installed production packages.
RUN UV_PROJECT_ENVIRONMENT=/test-deps uv sync --frozen --only-dev --no-install-project

FROM python:3.14.8-slim@sha256:fbecd461fc72d21b2143c6eaba25143738079154a6d0ea3da3aec724f50eed4a AS runtime
WORKDIR /app
COPY --from=sqlite /libsqlite3.so.0 /opt/sqlite/
# Register the library ahead of the distro's multiarch directory so even
# a publisher with a minimal environment loads the patched version.
RUN echo /opt/sqlite > /etc/ld.so.conf.d/00-sqlite.conf && ldconfig \
    && python -c 'import sqlite3; assert sqlite3.sqlite_version_info >= (3, 51, 3)'
ARG PILOT_COMMIT=unknown
LABEL org.opencontainers.image.revision=$PILOT_COMMIT
ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONPATH=/opt
COPY --from=build /app/.venv /app/.venv
COPY --from=build /app/catalog-core-wheel.sha256 /app/catalog-core-wheel.sha256
COPY docker/household /opt/household
RUN useradd --uid 1000 --create-home worker \
    && install -d -o worker -g worker /state /read
USER worker
EXPOSE 8080
ENTRYPOINT ["anibridge-catalog-worker"]
CMD ["--config", "/config/worker.json"]

FROM runtime AS test
COPY --from=test-dependencies /test-deps/lib/python3.14/site-packages /opt/test-deps
ENV PYTHONPATH=/opt/test-deps:/opt

# The default/published target always excludes the test overlay.
FROM runtime AS final
