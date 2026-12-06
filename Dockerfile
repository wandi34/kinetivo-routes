# syntax=docker/dockerfile:1
FROM python:3.13-slim-trixie AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    KR_DATA_DIR=/data

# ffmpeg from Debian: libtheora (encode) and libdav1d (AV1 decode) included.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tini \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --system --uid 10001 --user-group --home-dir /nonexistent --shell /usr/sbin/nologin app \
    && mkdir -p /data /import \
    && chown app:app /data

WORKDIR /app
COPY requirements.lock ./
RUN pip install --require-hashes -r requirements.lock
COPY pyproject.toml ./
COPY kinetivo_routes ./kinetivo_routes
RUN pip install --no-deps . && rm -rf /app/kinetivo_routes /app/build

USER app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"]
ENTRYPOINT ["tini", "--", "kinetivo-routes"]
CMD ["serve"]

# Test image: docker build --target test -t kinetivo-routes:test . && docker run --rm kinetivo-routes:test
FROM base AS test
USER root
COPY requirements-test.lock ./
RUN pip install --require-hashes -r requirements-test.lock
COPY tests ./tests
COPY docs ./docs
COPY pyproject.toml ./
USER app
ENV HOME=/tmp
HEALTHCHECK NONE
ENTRYPOINT []
CMD ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]
