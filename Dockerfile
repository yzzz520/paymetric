# syntax=docker/dockerfile:1
FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PAYMETRIC_SQLITE_PATH=/app/data/paymetric.db

WORKDIR /app

# dependency layer first: source edits must not invalidate the wheel cache
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

COPY warehouse ./warehouse
COPY metrics ./metrics
COPY evals ./evals
COPY spark_jobs ./spark_jobs
COPY scripts ./scripts

RUN useradd --create-home --uid 10001 paymetric \
    && mkdir -p /app/data \
    && chown -R paymetric:paymetric /app
USER paymetric

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"

CMD ["uvicorn", "--factory", "paymetric.api.app:app_factory", "--host", "0.0.0.0", "--port", "8000"]
