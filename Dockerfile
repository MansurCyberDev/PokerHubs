# syntax=docker/dockerfile:1
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    POKER_DB_PATH=/app/data/pokerhubs.db \
    POKER_BACKUP_DIR=/app/backups \
    POKER_HEALTH_PORT=8080

RUN apt-get update \
 && apt-get install -y --no-install-recommends fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --system --gid 10001 poker \
 && useradd --system --uid 10001 --gid poker --home-dir /app --shell /usr/sbin/nologin poker

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY --chown=poker:poker pokerhubs ./pokerhubs
COPY --chown=poker:poker ["Cards Design", "./Cards Design"]
RUN mkdir -p /app/data /app/backups && chown poker:poker /app/data /app/backups

USER poker
VOLUME ["/app/data", "/app/backups"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=4).status == 200 else 1)"

STOPSIGNAL SIGINT
CMD ["python", "-m", "pokerhubs"]
