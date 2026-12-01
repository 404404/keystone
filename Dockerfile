FROM python:3.12-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        ca-certificates \
        postgresql-client \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml LICENSE NOTICE README.md ./
COPY src/ ./src/

RUN pip install --no-cache-dir .

VOLUME ["/state"]
ENV KEYSTONE_STATE_DIR=/state

EXPOSE 443 8080 8088 10001/udp

ENTRYPOINT ["keystone"]
CMD ["run"]
