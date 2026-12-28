# syntax=docker/dockerfile:1
FROM ghcr.io/astral-sh/uv:0.14.0 AS uv

FROM python:3.13.18-slim-trixie AS base
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    PATH="/opt/engine/.venv/bin:${PATH}" PYTHONUNBUFFERED=1
WORKDIR /opt/engine
RUN useradd --system --uid 10001 --no-create-home engine; \
    mkdir -p /var/lib/engine/files; chown -R engine /var/lib/engine
COPY pyproject.toml uv.lock ./

FROM base AS prod
RUN uv sync --locked --no-dev --no-install-project
COPY . .
RUN uv sync --locked --no-dev
USER engine
EXPOSE 8000
CMD ["uvicorn", "nuruiq_engine.api:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]

# Adds pytest, mypy and ruff. Never deploy this target.
FROM base AS dev
RUN uv sync --locked --no-install-project
COPY . .
RUN uv sync --locked
USER engine
EXPOSE 8000
CMD ["uvicorn", "nuruiq_engine.api:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
