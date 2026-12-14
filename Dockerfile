# syntax=docker/dockerfile:1
#
# Local development image for titiler-multidim (API served by uvicorn).
# The AWS Lambda image lives in infrastructure/aws/lambda/Dockerfile.
#
#   docker compose up --build     # API + RustFS (fake S3), see docker-compose.yml
#   docker build -t titiler-multidim . && docker run -p 8000:8000 titiler-multidim

ARG PYTHON_VERSION=3.12
ARG UV_VERSION=0.11

FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

FROM python:${PYTHON_VERSION}-slim-bookworm

COPY --from=uv /uv /uvx /bin/

# The rasterio wheel loads libexpat from the system instead of bundling it,
# and the slim image doesn't ship it.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libexpat1 \
    && rm -rf /var/lib/apt/lists/*

# The venv lives outside /app so docker-compose can bind-mount ./src over
# /app/src for hot reload without hiding the installed packages.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Third-party dependencies first, so this layer is only rebuilt when the
# lockfile changes. --frozen installs exactly what uv.lock pins, without
# re-resolving (pyproject's relative `exclude-newer` makes --locked fail as
# the lockfile ages).
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=.python-version,target=.python-version \
    uv sync --frozen --no-dev --extra server --no-install-project

# The project itself, installed editable so a bind-mounted ./src is picked up.
COPY pyproject.toml uv.lock .python-version README.md ./
COPY src/ ./src/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --extra server

RUN useradd --create-home --uid 1000 titiler
USER titiler

EXPOSE 8000

CMD ["uvicorn", "titiler.multidim.main:app", "--host", "0.0.0.0", "--port", "8000"]
