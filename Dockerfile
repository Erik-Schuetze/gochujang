# Portable read-only Gochujang Observatory API.
#
# The same code serves live canonical data or a replicated generation.  This
# image is built for replica mode in the cluster: non-root, stdlib only,
# read-only root filesystem, /data mounted read-only, /tmp writable.
FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    GOCHUJANG_ROOT=/app

RUN groupadd --gid 10001 gochujang \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /app gochujang

WORKDIR /app
COPY src/ /app/src/
COPY docs/openapi.json /app/docs/openapi.json
COPY bin/gochujang-api /app/bin/gochujang-api
RUN chmod 0755 /app/bin/gochujang-api

USER gochujang
EXPOSE 8091

ENTRYPOINT ["/app/bin/gochujang-api"]
CMD ["--mode", "replica", "--replica-root", "/data", "--host", "0.0.0.0", "--port", "8091"]
