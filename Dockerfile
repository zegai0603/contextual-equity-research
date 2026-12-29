ARG SOURCE_REVISION=unknown
FROM python:3.12-slim@sha256:2c941e860699f878900b0edc2403613c234d4b32eda3cc9fa7036991a2a63c4a AS python-base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_CONCURRENT_DOWNLOADS=1 \
    UV_HTTP_TIMEOUT=300

WORKDIR /app
RUN apt-get update \
    && apt-get install -y --no-install-recommends poppler-utils=25.03.0-5+deb13u4 \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir uv==0.11.16
COPY pyproject.toml uv.lock* README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project
# simhash 2.1.2 ships a docstring containing an invalid ``\w`` escape. Make that
# one docstring raw so Python 3.12 does not emit a SyntaxWarning; runtime code is unchanged.
RUN python -c 'from pathlib import Path; p=Path(".venv/lib/python3.12/site-packages/simhash/__init__.py"); s=p.read_text(); marker="class Simhash(object):"; head, tail=s.split(marker, 1); old="        \"\"\""; assert old in tail; p.write_text(head + marker + tail.replace(old, "        r\"\"\"", 1))'
COPY src ./src
COPY config ./config
COPY alembic.ini ./alembic.ini
COPY migrations ./migrations
COPY dagster ./dagster
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev
ENV PATH="/app/.venv/bin:${PATH}"

# Runtime processes never need root. Pre-creating the named-volume mount points
# with the runtime identity gives fresh volumes the correct ownership; the
# Compose volume-permissions job handles volumes created by older images.
RUN groupadd --gid 10001 contextual \
    && useradd --uid 10001 --gid contextual --no-create-home --shell /usr/sbin/nologin contextual \
    && mkdir -p /app/data /app/dagster/storage \
    && chown contextual:contextual /app/data /app/dagster/storage
ARG SOURCE_REVISION
ENV SOURCE_REVISION=${SOURCE_REVISION}
LABEL com.contextual.project="contextual" \
    org.opencontainers.image.revision="${SOURCE_REVISION}"
USER 10001:10001

FROM python-base AS api
CMD ["uvicorn", "quant_research.api.main:app", "--host", "0.0.0.0", "--port", "8000"]

FROM python-base AS dagster-runtime

FROM dagster-runtime AS dagster-code
# This is a standalone long-running deployment, not a Dagster-managed code
# server.  The managed proxy uses a short heartbeat for its child process;
# host suspend/resume can expire that child while leaving the proxy alive.
# Running the API server directly makes repository-server death terminate PID 1
# so the container restart policy can recover it.
CMD ["dagster", "api", "grpc", "-h", "0.0.0.0", "-p", "4000", "-m", "quant_research.orchestration.definitions"]

FROM dagster-runtime AS dagster-daemon
CMD ["dagster-daemon", "run", "-w", "/app/dagster/workspace.yaml"]

FROM dagster-runtime AS dagster-webserver
CMD ["dagster-webserver", "-h", "0.0.0.0", "-p", "3000", "-w", "/app/dagster/workspace.yaml"]
