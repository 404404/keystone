FROM python:3.12-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        ca-certificates \
        libcap2-bin \
        postgresql-client \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 keystone \
    && useradd --system --uid 10001 --gid keystone --home-dir /state --no-create-home --shell /usr/sbin/nologin keystone \
    && setcap 'cap_net_bind_service=+ep' "$(readlink -f "$(command -v python3)")"

WORKDIR /app
COPY pyproject.toml LICENSE NOTICE README.md ./
COPY src/ ./src/

RUN pip install --no-cache-dir ".[mqtt]" \
    && mkdir -p /state \
    && chown -R keystone:keystone /state

VOLUME ["/state"]
ENV KEYSTONE_STATE_DIR=/state

EXPOSE 443 8080 8088 10001/udp

USER keystone

ENTRYPOINT ["keystone"]
CMD ["run"]
