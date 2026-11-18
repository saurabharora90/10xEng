ARG BASE_IMAGE=mobile-dev-google-auth:local
FROM ${BASE_IMAGE} AS production
FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim
WORKDIR /app
# Keep test tooling cached when only production source changes. Source and lock
# files still come from the production image being accepted.
COPY --from=production /app/pyproject.toml /app/uv.lock ./
RUN uv sync --frozen && apt-get update \
    && apt-get install -y --no-install-recommends git procps \
    && rm -rf /var/lib/apt/lists/*
COPY --from=production /app/mobile_dev ./mobile_dev
COPY --from=production /app/repository-config.json ./repository-config.json
RUN useradd --uid 10001 --create-home app && mkdir /data && chown app /data
USER app
ENV PYTHONPATH=/app:/tests
