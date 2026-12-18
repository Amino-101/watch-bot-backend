# WatchBot API (and worker: same image, `python -m app.worker`).
FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY alembic.ini .
COPY alembic ./alembic
COPY app ./app
COPY examples ./examples

# Never run as root.
RUN useradd --create-home --uid 10001 watchbot && mkdir -p /data && chown watchbot /data
USER watchbot

ENV ENVIRONMENT=prod \
    LOG_FORMAT=json \
    DATABASE_URL=sqlite+aiosqlite:////data/watchbot.db

EXPOSE 8010
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8010/ready', timeout=4).status == 200 else 1)"

# Migrations first, then one API process (the run worker lives in it unless RUN_WORKER_IN_API=false).
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn app.main:app --host 0.0.0.0 --port 8010 --proxy-headers --forwarded-allow-ips='*'"]
