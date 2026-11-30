FROM ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f AS uv

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS python
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 A6_HIGHS_THREADS=1 \
    PATH="/opt/venv/bin:${PATH}"
WORKDIR /app/backend

FROM python AS dependencies
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --locked --no-dev --no-install-project --no-cache

FROM python AS controller
COPY --from=dependencies /opt/venv /opt/venv
COPY backend/app/ app/
COPY backend/dispatch/ dispatch/
COPY backend/alembic/ alembic/
COPY backend/alembic.ini ./
COPY LICENSE /app/LICENSE
USER 1000:1000
CMD ["python", "-m", "dispatch.monitor.runner", "--help"]

FROM node:24-bookworm-slim@sha256:873f586f3794f52281bd039bf02c048a0be08fde619338f9941bad1eb6b34530 AS frontend
WORKDIR /src/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM controller AS workspace
COPY --from=frontend /src/frontend/dist/ /app/frontend/dist/
COPY deploy/initialize.py /app/backend/initialize_workspace.py
ENV WORKSPACE_STATIC_DIR=/app/frontend/dist
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--no-proxy-headers"]
