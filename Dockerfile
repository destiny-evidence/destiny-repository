FROM python:3.14-slim-bookworm
COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /uvx /bin/

# Slim doesn't come with gcc but it's needed for uncached package installs
RUN apt-get update && apt-get install -y \
    gcc \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Enable bytecode compilation
ENV UV_COMPILE_BYTECODE=1

# Copy from the cache instead of linking since it's a mounted volume
ENV UV_LINK_MODE=copy

COPY libs/sdk ./libs/sdk

# Install the project's dependencies using the lockfile and settings
ARG UV_INSTALL_DEV=false
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    if [ "$UV_INSTALL_DEV" = "true" ]; then \
        uv sync --locked --no-install-project --dev; \
        else \
        uv sync --locked --no-install-project --no-dev; \
        fi

# Then, add the rest of the project source code and install it
# Installing separately from its dependencies allows optimal layer caching
COPY app/ ./app
COPY alembic.ini uv.lock pyproject.toml ./

RUN --mount=type=cache,target=/root/.cache/uv \
    if [ "$UV_INSTALL_DEV" = "true" ]; then \
        uv sync --locked --dev; \
        else \
        uv sync --locked --no-dev; \
        fi


# The deployed git SHA, reported to Honeycomb and Sentry
ARG APP_VERSION
ENV APP_VERSION=$APP_VERSION

# Place executables in the environment at the front of the path
ENV PATH="/app/.venv/bin:$PATH"

# Reset the entrypoint, don't invoke `uv`
ENTRYPOINT []

EXPOSE 8001
CMD ["fastapi",  "run", "app/main.py", "--port", "8000"]
