FROM python:3.14-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 INDEXER_HOST=0.0.0.0 INDEXER_DATA_DIR=/data
COPY requirements.txt .
# djvulibre-bin provides ddjvu, which renders DjVu pages to PDF for MinerU.
RUN apt-get update \
    && apt-get install -y --no-install-recommends chromium chromium-sandbox djvulibre-bin poppler-utils \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -r requirements.txt \
    && mkdir /data \
    && chown 10001:10001 /data
COPY *.py config.example.yaml ./
COPY compose*.yaml ./
COPY sources ./sources
COPY static ./static

ARG SCISEARCHER_VERSION=dev
ENV SCISEARCHER_VERSION=$SCISEARCHER_VERSION
USER 10001:10001
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import http.client\nconnection = http.client.HTTPConnection('127.0.0.1', 8080, timeout=3)\nconnection.request('GET', '/healthz')\nraise SystemExit(connection.getresponse().status != 200)"]
CMD ["python", "app.py"]
