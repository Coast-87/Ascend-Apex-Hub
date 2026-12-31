FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

FROM python:3.15-slim-bookworm AS dependencies
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never
WORKDIR /opt/hub
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev

FROM python:3.15-slim-bookworm
ENV PATH="/opt/hub/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /opt/hub
COPY --from=dependencies /opt/hub/.venv ./.venv
COPY app ./app
COPY migrations ./migrations
COPY skills ./skills
COPY clients ./clients
COPY tools/cannjudge-cookie-ext ./tools/cannjudge-cookie-ext
COPY alembic.ini ./
RUN mkdir -p /var/lib/apex/snapshots && chown -R 10001:10001 /var/lib/apex/snapshots
USER 10001:10001
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-keep-alive", "120"]
