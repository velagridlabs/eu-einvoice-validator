FROM python:3.14-slim

LABEL org.opencontainers.image.title="eu-einvoice-validator" \
      org.opencontainers.image.description="EuroInvoice Shield by VelaGrid — EU e-invoice validator" \
      org.opencontainers.image.url="https://einvoice.velagridlabs.com"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DATABASE_PATH=/app/data/einvoice.sqlite \
    PDF_EXTRACT_ISOLATION=process \
    PUBLIC_BASE_URL=https://einvoice.velagridlabs.com

WORKDIR /app

RUN groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid 10001 --shell /usr/sbin/nologin --create-home appuser

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt \
    && python -c "import pypdf, defusedxml; print('pypdf', pypdf.__version__)"

COPY app /app/app

RUN mkdir -p /app/data && chown -R appuser:appuser /app/data

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)" || exit 1

# Port is pinned to 8000 inside the container; publish/route it from compose and Caddy.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "127.0.0.1", "--timeout-graceful-shutdown", "10"]
