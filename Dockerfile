FROM python:3.11-slim

WORKDIR /app

# Нужен только curl (для HEALTHCHECK). Blender внутри образа не нужен: рендер идёт в GitHub Actions.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

COPY pollinations_proxy/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY pollinations_proxy/ ./pollinations_proxy/
COPY config/ ./config/

RUN useradd --create-home --uid 10001 proxy \
    && mkdir -p /app/cache \
    && chown -R proxy:proxy /app
USER proxy

ENV PYTHONPATH=/app
ENV PYTHONUNBUFFERED=1
ENV PROXY_HOST=0.0.0.0
ENV PROXY_PORT=7860
ENV CACHE_DIR=/app/cache
# Ровно 1 worker: общий rate limit. Значение можно переопределить переменной WORKERS.
ENV WORKERS=1

EXPOSE 7860

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${PROXY_PORT}/health" || exit 1

# Shell-форма через sh -c, чтобы WORKERS/PROXY_PORT реально учитывались (exec-форма переменные не раскрывает).
CMD ["sh", "-c", "exec gunicorn -w \"${WORKERS}\" --threads 4 --timeout 300 -b \"${PROXY_HOST}:${PROXY_PORT}\" pollinations_proxy.server:app"]
