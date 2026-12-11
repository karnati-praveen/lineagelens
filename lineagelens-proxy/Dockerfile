FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
# Bind all interfaces inside the container so published ports (8788/8789) are
# reachable from the host/compose network. Native runs keep config.py's
# loopback default (127.0.0.1). Note: _assert_not_open_relay() requires
# PROXY_CONNECT_TOKEN whenever PROXY_HOST is non-loopback.
ENV PROXY_HOST=0.0.0.0

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

RUN addgroup --system app && adduser --system --ingroup app app

COPY --chown=app:app proxy.py classifier.py pricing.py routing_cache.py \
     config.py ingest.py connect_tunnel.py ./
COPY --chown=app:app adapters/ ./adapters/

EXPOSE 8788 8789

USER app

CMD ["python", "proxy.py"]
