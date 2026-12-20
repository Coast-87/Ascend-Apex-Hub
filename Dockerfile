FROM ghcr.io/astral-sh/uv:0.12.23@sha256:61d393e44e249f2e4b526b6c7ddcecce245946826e608e11c93ad4f5bba55b21 AS uv

FROM python:3.12-slim-bookworm AS dependencies
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never
WORKDIR /opt/hub
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev

FROM python:3.12-slim-bookworm
ENV PATH="/opt/hub/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /opt/hub
COPY --from=dependencies /opt/hub/.venv ./.venv
COPY app ./app
COPY migrations ./migrations
COPY skills ./skills
COPY clients ./clients
COPY alembic.ini ./
RUN mkdir -p /var/lib/apex/snapshots && chown -R 10001:10001 /var/lib/apex/snapshots
USER 10001:10001
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
