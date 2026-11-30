FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 A6_HIGHS_THREADS=1
ARG PIP_INDEX_URL=https://pypi.org/simple
WORKDIR /app
COPY requirements.txt ./
RUN python -m pip install --disable-pip-version-check --no-cache-dir -r requirements.txt && python -m pip check
COPY dispatch_config.py a6_bind.py a6_provision.py adaptive_allocation.py billing_join.py health_feed.py market.py native_ops.py native_pool.py optimize.py pool.py reconcile.py policy.json ./
COPY live/monitor/*.py live/monitor/*.json live/monitor/
COPY live/console/*.py live/console/
COPY live/portfolio/*.py live/portfolio/*.json live/portfolio/
COPY live/procurement/*.py live/procurement/
COPY live/stack/read_broker.py live/stack/
USER 1000:1000
CMD ["python", "-m", "live.monitor.runner", "--help"]
