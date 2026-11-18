FROM node:24.14.0-bookworm-slim@sha256:d8e448a56fc63242f70026718378bd4b00f8c82e78d20eefb199224a4d8e33d8 AS provider_sdk
WORKDIR /sdk
COPY provider-sdk/package.json provider-sdk/package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY provider-sdk/tsconfig.json ./
COPY provider-sdk/src ./src
RUN npm run build
RUN npm prune --omit=dev --ignore-scripts --no-audit --no-fund

FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim@sha256:531f855bda2c73cd6ef67d56b733b357cea384185b3022bd09f05e002cd144ca
WORKDIR /app
COPY --from=provider_sdk /usr/local/bin/node /usr/local/bin/node
RUN node --version
COPY --from=provider_sdk /sdk/package.json ./provider-sdk/package.json
COPY --from=provider_sdk /sdk/node_modules ./provider-sdk/node_modules
COPY --from=provider_sdk /sdk/dist ./provider-sdk/dist
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-cache
COPY mobile_dev ./mobile_dev
COPY repository-config.json ./repository-config.json
RUN useradd --uid 10001 --create-home app
USER app
EXPOSE 8765
CMD ["uv", "run", "--no-sync", "uvicorn", "mobile_dev.server:create_app", "--factory", "--host", "0.0.0.0", "--port", "8765", "--workers", "1", "--no-access-log"]
