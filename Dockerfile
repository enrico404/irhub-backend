# syntax=docker/dockerfile:1

FROM node:22-bookworm-slim AS frontend-build

WORKDIR /src
COPY --from=frontend-src package.json package-lock.json ./
RUN npm ci
COPY --from=frontend-src . .
RUN npm run build

FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS runtime

ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /opt/irhub/irhub-backend

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-cache \
    && .venv/bin/python -c "import fastapi, broadlink; from tapo import ApiClient"

COPY app ./app
COPY --from=frontend-build /src/dist /opt/irhub/frontend/dist
RUN mkdir -p /data

ENV PATH="/opt/irhub/irhub-backend/.venv/bin:${PATH}"

EXPOSE 8000
CMD ["python", "-m", "app"]
