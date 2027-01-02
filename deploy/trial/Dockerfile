FROM ghcr.io/astral-sh/uv:0.11.7 AS uv
FROM python:3.14-slim AS base
WORKDIR /srv/backend
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH="/srv/backend/.venv/bin:$PATH"
RUN apt-get update && apt-get install -y --no-install-recommends fontconfig fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/* && useradd -u 10001 -m lumen \
    && install -d -m 700 -o lumen /state /media/lumen
COPY backend/pyproject.toml backend/uv.lock ./
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv \
    uv sync --locked --no-dev --no-cache --no-install-project

FROM base AS backend
COPY backend/alembic.ini ./
COPY backend/alembic/ alembic/
COPY backend/scripts/ scripts/
COPY backend/app/ app/
ARG REVISION
ENV GIT_COMMIT_SHA=$REVISION
USER lumen
ENTRYPOINT ["python","-m","scripts.lumen_trial"]

FROM --platform=$BUILDPLATFORM node:24-bookworm-slim AS ui
WORKDIR /src
COPY frontend/package*.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
ARG REVISION
RUN GIT_COMMIT_SHA="$REVISION" npm run build

FROM nginx:alpine AS web
COPY deploy/trial/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=ui /src/dist/ /usr/share/nginx/html/
