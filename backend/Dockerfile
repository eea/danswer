####################################################################################################
# Builder stage
#
# Installs the build toolchain and compiles/installs all Python dependencies. Only the resulting
# site-packages + console scripts are copied into the runtime stage; the build toolchain never
# reaches the shipped image.
####################################################################################################
# Registry prefix for base images. Defaults to Docker Hub; CI overrides this to the ECR
# pull-through cache (<account>.dkr.ecr.us-east-2.amazonaws.com/docker-hub) to avoid Docker
# Hub rate limits. Declared before the first FROM so it applies to every base image below.
ARG BASE_IMAGE_REGISTRY=docker.io
FROM ${BASE_IMAGE_REGISTRY}/library/python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f AS builder

COPY --from=ghcr.io/astral-sh/uv:0.11.25@sha256:1e3808aa9023d0980e7c15b1fa7c1ac16ff35925780cf5c459858b2d693f01a9 /uv /uvx /bin/

# System dependencies for compiling the Python wheels.
# cmake/libxmlsec1-dev/pkg-config/gcc needed to compile native wheels (e.g. xmlsec)
# ca-certificates for HTTPS when fetching from PyPI
RUN apt-get update && \
    apt-get install -y \
        cmake \
        curl \
        ca-certificates \
        libgnutls30 \
        libblkid1 \
        libmount1 \
        libsmartcols1 \
        libuuid1 \
        libxmlsec1-dev \
        pkg-config \
        gcc \
        && \
    rm -rf /var/lib/apt/lists/* && \
    apt-get clean

# Install Python dependencies
COPY ./requirements/default.txt /tmp/requirements.txt
COPY ./requirements/ee.txt /tmp/ee-requirements.txt
# requirements/*.txt are a complete, pre-resolved lock export, so --no-deps installs them as-is
# without re-resolving. It is also required, not just an optimization: mitmproxy pins tight
# transitive caps (e.g. hyperframe<=6.0.1) that are only loosened by [tool.uv] override-dependencies
# in pyproject.toml, which is absent from this build context — a resolving install would fail.
RUN --mount=type=secret,id=build_ca_bundle \
    if [ -f /run/secrets/build_ca_bundle ]; then \
        export SSL_CERT_FILE=/run/secrets/build_ca_bundle; \
    fi && \
    uv pip install --system --no-cache-dir --no-deps --require-hashes \
        -r /tmp/requirements.txt \
        -r /tmp/ee-requirements.txt && \
    # https://github.com/tornadoweb/tornado/issues/3107
    rm -f /usr/local/lib/python3.13/site-packages/tornado/test/test.key && \
    rm -rf ~/.cache/uv /tmp/*.txt


####################################################################################################
# Runtime stage
#
# The actual shipped image. Installs only runtime system libraries and copies the already-built
# Python packages from the builder stage.
####################################################################################################
FROM ${BASE_IMAGE_REGISTRY}/library/python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f AS os

# Install runtime system dependencies only (no build toolchain). This stage is
# everything the shipped image holds outside the lockfiles, so the audit gate
# builds and scans it on its own before the full build.
# ca-certificates for HTTPS
# libxmlsec1-openssl is the runtime counterpart to the build-time libxmlsec1-dev
# libatomic1 is needed by the Node.js binary that the playwright driver runs
# Interactive debugging tools (curl, vim, nano, psql, ps) are deliberately absent to keep the
# shipped image minimal; they live in the dev stage below, published with a -dev tag suffix.
# EEA: upgrade base packages (libc6, openssl, zlib, sqlite3, pcre2, etc.) to patch CVEs.
# EEA: tini is PID 1 (see ENTRYPOINT) so zombie playwright/chromium processes get reaped.
RUN apt-get update && \
    apt-get upgrade -y && \
    apt-get install -y \
        ca-certificates \
        tini \
        libgnutls30 \
        libblkid1 \
        libmount1 \
        libsmartcols1 \
        libuuid1 \
        libjemalloc2 \
        libxmlsec1-openssl \
        libatomic1 \
        && \
    rm -rf /var/lib/apt/lists/* && \
    apt-get clean

# Chromium's OS-level runtime libraries come from the locked playwright's own
# list, so the stage installs that exact playwright (the builder's copy lands on
# top of it later) and lets it pick the packages.
#
# perl-base is part of the base Python Debian image but not needed for Onyx functionality; it is
# removed for CVE surface reduction (requires --allow-remove-essential). It must be removed AFTER the
# first `playwright install-deps`, because the font/X11 packages that install-deps pulls in run perl
# scripts in their dpkg configure step. The second `playwright install-deps` then restores any
# chromium runtime libs (libnss3, libnspr4, etc.) that autoremove swept up in the cascade. The
# runtime image stays perl-free from here on.
RUN --mount=type=bind,source=requirements/default.txt,target=/requirements.txt \
    --mount=type=secret,id=build_ca_bundle \
    if [ -f /run/secrets/build_ca_bundle ]; then \
        export PIP_CERT=/run/secrets/build_ca_bundle; \
    fi && \
    pip install --no-cache-dir --no-deps "playwright==$(sed -n 's/^playwright==\([^ \\]*\).*/\1/p' /requirements.txt)" && \
    playwright install-deps chromium && \
    apt-get purge -y --allow-remove-essential perl-base && \
    apt-get autoremove --purge -y && \
    playwright install-deps chromium && \
    apt-get remove -y xvfb libcups2t64 xfonts-scalable && \
    apt-get autoremove -y && \
    rm -f /var/lib/dpkg/info/x11-common.postrm && \
    dpkg -l | awk '/^rc/ {print $2}' | xargs -r dpkg --purge && \
    rm -rf /var/lib/apt/lists/* && \
    apt-get clean

# The Chromium build used by Playwright ships outside the lockfiles and apt, so
# it lives in this audited stage with a CycloneDX inventory next to it, in the
# sandbox browser's format, for .github/scripts/audit-browser-sbom.sh.
#
# `--only-shell` installs the headless shell and skips the full headed Chromium build (~364 MB). Every
# launch site in the backend passes headless=True with no channel, so Playwright picks the shell.
# Remove the flag if a call site ever needs a headed browser or a branded channel.
ENV PLAYWRIGHT_BROWSERS_PATH="/app/.cache/ms-playwright"
# EEA: install Playwright browsers from vendored archives in playwright_cache/ so CI
# builds work behind NeuVector / restricted egress without downloading from cdn.playwright.dev.
RUN --mount=type=bind,source=playwright_cache,target=/tmp/playwright_cache \
    --mount=type=secret,id=build_ca_bundle \
    if [ -f /run/secrets/build_ca_bundle ]; then \
        export NODE_EXTRA_CA_CERTS=/run/secrets/build_ca_bundle; \
    fi && \
    python -c "import glob, io, os, pathlib, stat, zipfile; \
base = pathlib.Path(os.environ['PLAYWRIGHT_BROWSERS_PATH']); \
extract = lambda data, dest: [ \
    (zf.extract(info, dest), (mode := info.external_attr >> 16) and not stat.S_ISDIR(mode) and os.chmod(dest / info.filename, mode & 0o777)) \
    for zf in [zipfile.ZipFile(io.BytesIO(data))] for info in zf.infolist() \
]; \
chrome_dir = base / 'chromium_headless_shell-1260'; chrome_dir.mkdir(parents=True, exist_ok=True); \
extract(b''.join(open(p, 'rb').read() for p in sorted(glob.glob('/tmp/playwright_cache/chrome-headless-shell-1260-linux64.zip.part.*'))), chrome_dir); \
(chrome_dir / 'INSTALLATION_COMPLETE').touch(); \
ffmpeg_dir = base / 'ffmpeg-1013'; ffmpeg_dir.mkdir(parents=True, exist_ok=True); \
extract(open('/tmp/playwright_cache/ffmpeg-1013-linux.zip', 'rb').read(), ffmpeg_dir); \
(ffmpeg_dir / 'INSTALLATION_COMPLETE').touch()" && \
    playwright install --only-shell chromium && \
    version="$("${PLAYWRIGHT_BROWSERS_PATH}"/chromium_headless_shell-*/chrome-*/chrome-headless-shell --version | grep -oE '[0-9]+(\.[0-9]+){3}')" && \
    printf '{\n  "bomFormat": "CycloneDX",\n  "specVersion": "1.5",\n  "version": 1,\n  "components": [{\n    "type": "application",\n    "name": "chrome",\n    "version": "%s",\n    "cpe": "cpe:2.3:a:google:chrome:%s:*:*:*:*:*:*:*"\n  }]\n}\n' \
        "${version}" "${version}" > "${PLAYWRIGHT_BROWSERS_PATH}/browser.cdx.json"

FROM os AS runtime

LABEL com.danswer.maintainer="founders@onyx.app"
LABEL com.danswer.description="This image is the web/frontend container of Onyx which \
contains code for both the Community and Enterprise editions of Onyx. If you do not \
have a contract or agreement with DanswerAI, you are not permitted to use the Enterprise \
Edition features outside of personal development or testing purposes. Please reach out to \
founders@onyx.app for more information. Please visit https://github.com/onyx-dot-app/onyx"

# DO_NOT_TRACK is used to disable telemetry for Unstructured
ENV ONYX_RUNNING_IN_DOCKER="true" \
    DO_NOT_TRACK="true"

# Create non-root user for security best practices
RUN groupadd -g 1001 onyx && \
    useradd -u 1001 -g onyx -m -s /bin/bash onyx && \
    mkdir -p /var/log/onyx /app/.cache/huggingface /usr/share/tiktoken_cache /home/onyx && \
    chmod 755 /var/log/onyx && \
    chown -R onyx:onyx /var/log/onyx /app/.cache/huggingface /usr/share/tiktoken_cache /home/onyx

# Copy the compiled Python packages and only the console scripts our services launch (api server,
# celery workers/beat, alembic migrations, supervisord, Playwright). Both stages share the same base
# image digest, so paths and ABI match. Listing the scripts explicitly keeps the base interpreter
# binaries and any build-stage executables out of the shipped /usr/local/bin.
COPY --from=builder /usr/local/lib/python3.13/site-packages /usr/local/lib/python3.13/site-packages
COPY --from=builder \
    /usr/local/bin/alembic \
    /usr/local/bin/celery \
    /usr/local/bin/uvicorn \
    /usr/local/bin/supervisord \
    /usr/local/bin/supervisorctl \
    /usr/local/bin/playwright \
    /usr/local/bin/

RUN ln -s /usr/local/bin/supervisord /usr/bin/supervisord && \
    rm -rf /usr/local/lib/python3.13/site-packages/pip \
           /usr/local/lib/python3.13/site-packages/pip-*.dist-info \
           /usr/local/lib/python3.13/ensurepip \
           /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.13

ENV HOME="/home/onyx" \
    TMPDIR="/tmp" \
    XDG_CACHE_HOME="/tmp/.cache" \
    HF_HOME="/app/.cache/huggingface" \
    TIKTOKEN_CACHE_DIR="/usr/share/tiktoken_cache"

# Pre-downloading models for setups with limited egress
RUN --mount=type=secret,id=build_ca_bundle \
    if [ -f /run/secrets/build_ca_bundle ]; then \
        export SSL_CERT_FILE=/run/secrets/build_ca_bundle HF_HUB_DISABLE_XET=1; \
    fi && \
    python -c "from tokenizers import Tokenizer; \
Tokenizer.from_pretrained('nomic-ai/nomic-embed-text-v1')"

# Tokenizer of the default self-hosted embedding model (nomic above stays the
# default tokenizer). The API server loads it at hf_revision from
# shared_configs/embedding_models.py, so the revision must match.
RUN --mount=type=secret,id=build_ca_bundle \
    if [ -f /run/secrets/build_ca_bundle ]; then \
        export SSL_CERT_FILE=/run/secrets/build_ca_bundle HF_HUB_DISABLE_XET=1; \
    fi && \
    python -c "from tokenizers import Tokenizer; \
Tokenizer.from_pretrained('ibm-granite/granite-embedding-97m-multilingual-r2', revision='835ad14087e140460703cf0fae09f97d469d65c2')"

# EEA: pre-populate tiktoken cl100k_base cache so restricted-egress builds avoid openaipublic.blob.core.windows.net
COPY --chown=onyx:onyx ./tiktoken_cache/9b5ad71b2ce5302211f9c61530b329a4922fc6a4 /usr/share/tiktoken_cache/9b5ad71b2ce5302211f9c61530b329a4922fc6a4

# Pre-downloading tiktoken for setups with limited egress
RUN --mount=type=secret,id=build_ca_bundle \
    if [ -f /run/secrets/build_ca_bundle ]; then \
        export REQUESTS_CA_BUNDLE=/run/secrets/build_ca_bundle; \
    fi && \
    python -c "import tiktoken; \
tiktoken.get_encoding('cl100k_base')" && \
    chown -R onyx:onyx /app/.cache/huggingface /usr/share/tiktoken_cache /home/onyx

# Set up application files
WORKDIR /app

# Enterprise Version Files
COPY --chown=onyx:onyx ./ee /app/ee
COPY supervisord.conf /etc/supervisor/conf.d/supervisord.conf

# Set up application files
COPY --chown=onyx:onyx ./onyx /app/onyx
COPY --chown=onyx:onyx ./shared_configs /app/shared_configs
COPY --chown=onyx:onyx ./alembic /app/alembic
COPY --chown=onyx:onyx ./alembic_tenants /app/alembic_tenants
COPY --chown=onyx:onyx ./alembic.ini /app/alembic.ini
COPY supervisord.conf /usr/etc/supervisord.conf
COPY --chown=onyx:onyx ./static /app/static
COPY --chown=onyx:onyx ./keys /app/keys

# Escape hatch scripts
COPY --chown=onyx:onyx ./scripts/debugging /app/scripts/debugging
COPY --chown=onyx:onyx ./scripts/force_delete_connector_by_id.py /app/scripts/force_delete_connector_by_id.py
COPY --chown=onyx:onyx ./scripts/supervisord_entrypoint.sh /app/scripts/supervisord_entrypoint.sh
COPY --chown=onyx:onyx ./scripts/reencrypt_secrets.py /app/scripts/reencrypt_secrets.py
COPY --chown=onyx:onyx ./scripts/rotate_llm_provider_keys.py /app/scripts/rotate_llm_provider_keys.py
COPY --chown=onyx:onyx ./scripts/seed_dev_license.py /app/scripts/seed_dev_license.py
RUN chmod +x /app/scripts/supervisord_entrypoint.sh

# Put logo in assets
COPY --chown=onyx:onyx ./assets /app/assets

ENV PYTHONPATH=/app

# Default ONYX_VERSION, typically overriden during builds by GitHub Actions.
ARG ONYX_VERSION=0.0.0-dev
ENV ONYX_VERSION=${ONYX_VERSION}
# Git details of the build, set by GitHub Actions. Empty for local builds.
ARG ONYX_COMMIT_SHA=
ARG ONYX_COMMIT_DATE=
ARG ONYX_GIT_REF=
ENV ONYX_COMMIT_SHA=${ONYX_COMMIT_SHA} \
    ONYX_COMMIT_DATE=${ONYX_COMMIT_DATE} \
    ONYX_GIT_REF=${ONYX_GIT_REF}

# Use jemalloc instead of glibc malloc to reduce memory fragmentation
# in long-running Python processes (API server, Celery workers).
# The soname is architecture-independent; the dynamic linker resolves
# the correct path from standard library directories.
# Placed after all RUN steps so build-time processes are unaffected.
ENV LD_PRELOAD=libjemalloc.so.2

USER onyx

# Default command which does nothing
# This container is used by api server and background which specify their own CMD
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["tail", "-f", "/dev/null"]


####################################################################################################
# Dev stage
#
# Superset of the runtime image, published with a -dev tag suffix (e.g. v1.2.3-dev, latest-dev).
# Adds interactive debugging conveniences that are deliberately excluded from the shipped image:
# curl for poking APIs, postgresql-client for manual DB inspection (pulls perl-base back in,
# acceptable here), procps so `ps aux` works in exec sessions, and the nano/vim editors.
#
# NOTE: as the last stage this is the default build target; builds of the shipped image must pin
# --target runtime (release and CI workflows and the docker-compose build blocks all do).
####################################################################################################
FROM runtime AS dev

USER root

RUN apt-get update && \
    apt-get install -y \
        curl \
        nano \
        postgresql-client \
        procps \
        vim \
        && \
    rm -rf /var/lib/apt/lists/* && \
    apt-get clean
