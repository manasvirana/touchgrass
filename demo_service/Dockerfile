# ---- Stage 1: install the libraries ----
FROM python:3.13-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13.10 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Only the dependency files, so this slow step is reused until they change.
COPY pyproject.toml uv.lock ./
# --locked fails the build if uv.lock no longer matches pyproject.toml.
RUN uv sync --locked --no-dev --no-cache


# ---- Stage 2: the image that actually runs ----
FROM python:3.13-slim

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# An ordinary user: a break-in through the app does not get root.
RUN useradd --system --uid 10001 --no-create-home app

COPY --from=builder /app/.venv ./.venv
COPY app ./app
# The same image also runs the stand-in payment provider and the load generator,
# each with a different command.
COPY payment_provider ./payment_provider
COPY load_generator ./load_generator

# Set at build time, so every image knows which version it is.
ARG APP_VERSION=dev
ENV APP_VERSION=$APP_VERSION

USER app
EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)"]

# The list form makes uvicorn the main process, so it receives stop signals directly.
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
