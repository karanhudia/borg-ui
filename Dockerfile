# syntax=docker/dockerfile:1

ARG BASE_IMAGE=docker.io/ainullcode/borg-ui-runtime-base:runtime-borg1-1.4.5-borg2-2.0.0b25-r5
# The Python the builder stages use — kept in step with runtime-base.env by a
# guard test; the site-packages COPY paths derive from it.
ARG PYTHON_VERSION=3.12

# --- frontend (Vite): built in-image, once on the builder arch for multi-arch ---
# Building the bundle here (instead of copying one prepared out-of-band in CI)
# makes `docker build` alone fully reproducible. Pinned to the build host's
# native arch: the JS bundle is architecture-independent, so this avoids
# emulating a full npm build per target platform (DL3029).
# hadolint ignore=DL3029
FROM --platform=$BUILDPLATFORM node:22-slim AS frontend-builder
WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
# Vite embeds the same canonical version used by the backend.
COPY VERSION /VERSION
# Source maps ship as a release asset, never in the image (deleted here so no
# layer of the final image ever holds them).
RUN npm run build && find build -name '*.map' -delete

# --- managed agent wheelhouse: built in-image, served to enrolling nodes ---
# A node installs the agent belonging to the server it enrols against instead of
# whatever the upstream default branch holds, which matters whenever a deployment
# runs ahead of it. The agent and its whole dependency closure are staged as
# wheels and served together, so a node installs everything from this one server
# with no PyPI and no compiler. Forced to py3-none-any (--platform any) so a
# single wheelhouse serves nodes of any architecture, not just the build host's --
# which also means it need not be built per target arch, so it is pinned to the
# build platform like frontend-builder to avoid an emulated (QEMU) second pass.
# The closure is version-pinned via agent/constraints.txt so the same commit
# always stages the same wheels (no hashes -- see that file for why).
# hadolint ignore=DL3029
FROM --platform=$BUILDPLATFORM python:${PYTHON_VERSION}-slim AS agent-builder
WORKDIR /agent-src
COPY pyproject.toml ./
COPY agent/ ./agent/
# hadolint ignore=DL3013
RUN pip install --no-cache-dir build && \
    python -m build --wheel --outdir /agent-dist && \
    pip download --no-cache-dir --only-binary=:all: \
        --implementation py --abi none --platform any \
        --constraint agent/constraints.txt \
        --dest /agent-dist /agent-dist/borg_ui_agent-*.whl

# Build stage for backend
FROM python:${PYTHON_VERSION}-slim AS backend-builder
WORKDIR /app

# Install build dependencies for psutil and other packages.
# OS build deps track the base image's Debian release rather than pinned
# versions (DL3008); they never leave this discarded builder stage.
# hadolint ignore=DL3008
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    g++ \
    make \
    python3-dev \
    libffi-dev \
    libssl-dev \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .

# Bootstrap the latest pip/setuptools/wheel for wheel support, then install the
# pinned application dependencies. The bootstrap trio is intentionally unpinned
# (DL3013); the app deps are pinned in requirements.txt. setuptools and wheel
# are only needed to build, so they are removed before site-packages is copied
# into the image; pip stays for packages installed from the Packages page.
# hadolint ignore=DL3013
RUN pip install --no-cache-dir --upgrade pip setuptools wheel && \
    pip install --no-cache-dir -r requirements.txt && \
    pip uninstall -y setuptools wheel

# Development stage
FROM ${BASE_IMAGE} AS development

# Build arguments
ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}
ARG PYTHON_VERSION

WORKDIR /app

# Copy Python dependencies
COPY --from=backend-builder /usr/local/lib/python${PYTHON_VERSION}/site-packages /usr/local/lib/python${PYTHON_VERSION}/site-packages
COPY --from=backend-builder /usr/local/bin /usr/local/bin

# Copy application code. Frontend assets are not required in dev because
# the Vite dev server runs locally and proxies API requests to this backend.
COPY app/ ./app/
COPY VERSION ./VERSION

# Copy entrypoint script
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENV PYTHONPATH=/app
# No code from ~/.local: a restore must not be able to add any (Borg, the app)
ENV PYTHONNOUSERSITE=1
ENV DATA_DIR=/data
# No DATABASE_URL default: the app derives sqlite:///$DATA_DIR/borg.db itself
# when none is set. A default here would always win over DB_HOST (DATABASE_URL
# takes precedence), so the Postgres switch could never take effect.
ENV BORG_BACKUP_PATH=/backups
ENV BORG_CACHE_DIR=/home/borg/.cache/borg
ENV ENABLE_CRON_BACKUPS=false
ENV PORT=8081
ENV ACTIVATION_SERVICE_URL=https://license.borgui.com
ENV ENABLE_STARTUP_LICENSE_SYNC=true
# Some ARM64 Docker runtimes report OpenSSL CPU capabilities that cryptography's
# bundled OpenSSL path cannot execute, causing SIGILL during import.
ENV OPENSSL_armcap=0

RUN python3 -c "from cryptography.fernet import Fernet"

EXPOSE 8081

ENTRYPOINT ["/entrypoint.sh"]

# Production stage
FROM ${BASE_IMAGE} AS production

# Build arguments
ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}
ARG PYTHON_VERSION

# Docker image metadata
LABEL org.opencontainers.image.title="Borg UI"
LABEL org.opencontainers.image.description="A lightweight web interface for Borg backup management"
LABEL org.opencontainers.image.version="${APP_VERSION}"
LABEL org.opencontainers.image.vendor="Borg UI"
LABEL org.opencontainers.image.url="https://github.com/karanhudia/borg-ui"
LABEL org.opencontainers.image.documentation="https://github.com/karanhudia/borg-ui/blob/main/README.md"
LABEL org.opencontainers.image.source="https://github.com/karanhudia/borg-ui"
LABEL org.opencontainers.image.licenses="MIT"
LABEL com.borg-ui.icon.color="#059669"

WORKDIR /app

# Copy Python dependencies
COPY --from=backend-builder /usr/local/lib/python${PYTHON_VERSION}/site-packages /usr/local/lib/python${PYTHON_VERSION}/site-packages
COPY --from=backend-builder /usr/local/bin /usr/local/bin

# Frontend assets built hermetically in the frontend-builder stage above (once
# on the builder arch), so `docker build` alone is fully reproducible.
COPY --from=frontend-builder /frontend/build ./app/static/

# Agent wheelhouse served at /agent/dist/<filename> to enrolling nodes.
COPY --from=agent-builder /agent-dist/ /opt/borg-ui/agent-dist/

# Copy application code
COPY app/ ./app/

# Copy VERSION file
COPY VERSION ./VERSION

# Set proper ownership and permissions
RUN chown -R borg:borg /app /data /backups /var/log/borg /etc/borg && \
    chmod -R 755 /app && \
    chmod -R 755 /data && \
    chmod -R 755 /backups && \
    chmod -R 755 /var/log/borg && \
    chmod -R 755 /etc/borg

# Copy entrypoint script
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# Stay as root - entrypoint will handle UID/GID changes and switch to borg user

# Set environment variables
ENV PYTHONPATH=/app
# No code from ~/.local: a restore must not be able to add any (Borg, the app)
ENV PYTHONNOUSERSITE=1
ENV DATA_DIR=/data
# No DATABASE_URL default: the app derives sqlite:///$DATA_DIR/borg.db itself
# when none is set. A default here would always win over DB_HOST (DATABASE_URL
# takes precedence), so the Postgres switch could never take effect.
ENV BORG_BACKUP_PATH=/backups
ENV BORG_CACHE_DIR=/home/borg/.cache/borg
ENV ENABLE_CRON_BACKUPS=false
ENV PORT=8081
ENV ACTIVATION_SERVICE_URL=https://license.borgui.com
ENV ENABLE_STARTUP_LICENSE_SYNC=true
# Some ARM64 Docker runtimes report OpenSSL CPU capabilities that cryptography's
# bundled OpenSSL path cannot execute, causing SIGILL during import.
ENV OPENSSL_armcap=0

RUN python3 -c "from cryptography.fernet import Fernet"

# Expose port
EXPOSE 8081

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:${PORT:-8081}/ || exit 1

# Use entrypoint that handles UID/GID changes
ENTRYPOINT ["/entrypoint.sh"]
