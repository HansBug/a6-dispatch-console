FROM node:24-bookworm-slim AS frontend
WORKDIR /src/web
COPY live/dashboard/web/package*.json ./
RUN npm ci --no-audit --no-fund
COPY live/dashboard/web/ ./
RUN npm test && npm run build

FROM python:3.12-slim
ARG PIP_INDEX_URL=https://pypi.org/simple
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1
WORKDIR /app
COPY live/workspace_api/requirements.txt /tmp/workspace-requirements.txt
COPY requirements.txt /tmp/controller-requirements.txt
RUN pip install --disable-pip-version-check --no-cache-dir --require-hashes -r /tmp/workspace-requirements.txt && \
    pip install --disable-pip-version-check --no-cache-dir -r /tmp/controller-requirements.txt && pip check
COPY dispatch_config.py billing_join.py native_pool.py reconcile.py optimize.py policy.json ./
COPY live/workspace_api/ live/workspace_api/
COPY live/workspace_ops/initialize.py live/workspace_ops/initialize.py
COPY live/dashboard/*.py live/dashboard/
COPY --from=frontend /src/site/ live/dashboard/site/
USER 1000:1000
CMD ["python", "-m", "uvicorn", "live.workspace_api.app:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--no-proxy-headers"]
