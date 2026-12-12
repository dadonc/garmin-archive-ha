FROM ghcr.io/astral-sh/uv:0.6.17 AS uv
FROM grafana/grafana:13.2.5-ubuntu AS grafana
FROM python:3.13-slim-bookworm AS collector
ARG GARMIN_REV=2de3dc1915678ac0fcaf50e4b621bbcbc5fb2151
WORKDIR /opt/garmin
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates build-essential
RUN curl -fsSL --retry 3 "https://codeload.github.com/arpanghosh8453/garmin-grafana/tar.gz/${GARMIN_REV}" | tar xz --strip-components=1
COPY --from=uv /uv /usr/local/bin/uv
RUN uv export --frozen --no-dev --no-hashes --no-emit-project -o /tmp/pins.txt && uv venv && uv pip install --constraint /tmp/pins.txt garminconnect garmin-fit-sdk==21.223.0 "psycopg[binary]"

FROM python:3.13-slim-bookworm
WORKDIR /opt/archive
RUN apt-get update && apt-get install -y --no-install-recommends postgresql-15 nginx-light ca-certificates && rm -rf /var/lib/apt/lists/* && useradd --system --create-home garmin && useradd --system --create-home grafana
COPY --from=collector /opt/garmin/.venv /opt/garmin/.venv
COPY --from=collector /opt/garmin/LICENSE /opt/garmin/LICENSE
COPY --from=grafana /usr/share/grafana /opt/grafana
ENV PATH=/opt/garmin/.venv/bin:/usr/lib/postgresql/15/bin:$PATH PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY . /opt/archive/
RUN python -m compileall -q /opt/archive && python -c "import collector, server"
ENTRYPOINT ["python", "boot.py"]

ARG APP_VERSION=0.7.1
LABEL io.hass.type="app" io.hass.arch="aarch64" io.hass.version="${APP_VERSION}" org.opencontainers.image.source="https://github.com/dadonc/garmin-archive-ha"
