# syntax=docker/dockerfile:1
# One image for every product service; each Deployment picks its command. Sharing an image
# keeps local builds, kind loads and disk use to one copy instead of six.

# --- UI: static Next.js export -------------------------------------------------------------
FROM node:22.24.0-alpine3.24 AS ui
WORKDIR /ui
ENV NEXT_TELEMETRY_DISABLED=1
COPY ui/package.json ui/package-lock.json ui/.npmrc ./
RUN --mount=type=cache,target=/root/.npm npm ci
COPY ui/ ./
RUN npm run build

# --- Python: locked dependencies, then the workspace packages --------------------------------
FROM python:3.12-slim AS python-build
COPY --from=ghcr.io/astral-sh/uv:0.13.12 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /src
COPY pyproject.toml uv.lock ./
COPY packages/common/pyproject.toml packages/common/
COPY services/actions/pyproject.toml services/actions/
COPY services/agent/pyproject.toml services/agent/
COPY services/control_api/pyproject.toml services/control_api/
COPY services/correlator/pyproject.toml services/correlator/
COPY services/dispatcher/pyproject.toml services/dispatcher/
COPY services/gateway/pyproject.toml services/gateway/
COPY services/ingest/pyproject.toml services/ingest/
COPY services/tools/pyproject.toml services/tools/
COPY chaos/pyproject.toml chaos/
# Present so uv sees the whole workspace; evaluation code and its dependencies stay out of the image.
COPY evals/pyproject.toml evals/
ARG PRODUCT_PACKAGES="--package oncall-actions --package oncall-agent-service --package oncall-chaos --package oncall-common --package oncall-control-api --package oncall-correlator --package oncall-dispatcher --package oncall-gateway --package oncall-ingest --package oncall-tools"
# Third-party dependencies only: this layer is cached until uv.lock changes.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev $PRODUCT_PACKAGES --no-install-workspace
COPY packages packages
COPY services services
COPY chaos chaos
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev $PRODUCT_PACKAGES --no-editable
# The embedding model for semantic search ships in the image: no download at runtime.
ARG EMBEDDING_MODEL=BAAI/bge-small-en-v1.5
RUN /app/.venv/bin/python -c "from fastembed import TextEmbedding; \
TextEmbedding('${EMBEDDING_MODEL}', cache_dir='/app/models')" \
    && chmod -R a+rX /app/models

# --- Runtime ---------------------------------------------------------------------------------
FROM python:3.12-slim
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin app
COPY --from=python-build /app/.venv /app/.venv
COPY --from=python-build /app/models /app/models
COPY --from=ui /ui/out /app/ui
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    ONCALL_UI_DIR=/app/ui \
    ONCALL_EMBEDDING_CACHE_DIR=/app/models \
    HF_HUB_OFFLINE=1
WORKDIR /app
USER 10001
EXPOSE 8080
