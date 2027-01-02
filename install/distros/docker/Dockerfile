# syntax=docker/dockerfile:1
# lpc for headless agents and CI: python slim + the logicpacks wheel built from this tree + the pinned native binaries
# (fetched with `lpc update`, sha256-checked against the release manifest at build time). Runs as a non-root user.
# Build with install/distros/docker/build.sh (it stages a clean context: tracked + unignored files only). See README.md.
#
# The base image is pinned by digest. Bump both ARGs together (build.sh --python-digest overrides the digest):
#   curl -s https://hub.docker.com/v2/repositories/library/python/tags/3.12-slim-bookworm | jq -r .digest
ARG PYTHON_IMAGE=python:3.12-slim-bookworm
ARG PYTHON_DIGEST=sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2

# ---- 1. wheel: build logicpacks from the tree ----------------------------------------------------------------------
FROM ${PYTHON_IMAGE}@${PYTHON_DIGEST} AS wheel
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /src
COPY pyproject.toml PYPI.md MANIFEST.in ./
COPY oss/ oss/
COPY logicpacks/ logicpacks/
COPY lp/ lp/
RUN pip wheel --no-deps -q -w /dist /src && ls /dist/logicpacks-*-py3-none-any.whl

# ---- 2. app: a venv with the wheel + the native binaries ------------------------------------------------------------
FROM ${PYTHON_IMAGE}@${PYTHON_DIGEST} AS app
# LPC_BIN_VERSION: binaries release to pin (build.sh passes BIN_VERSION from lp/lpc/binaries.py).
# LPC_BINARIES: which native parts to bake in ("" = none). Any part not baked in is fetched on first use (needs network).
# LPC_MANIFEST_URL: another manifest (a staging release or a file copied into the context).
ARG LPC_BIN_VERSION=0.1.1
ARG LPC_BINARIES="lpws m70"
ARG LPC_MANIFEST_URL=""
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONDONTWRITEBYTECODE=1
COPY --from=wheel /dist/ /tmp/dist/
RUN python -m venv /opt/lpc \
 && /opt/lpc/bin/pip install -q /tmp/dist/logicpacks-*-py3-none-any.whl \
 && rm -rf /tmp/dist
# binaries.update() is what `lpc update` runs: one manifest read, then each name downloaded + size/sha256-checked.
# The verified files are copied flat to /opt/lpc/native (runtime: LPC_BIN_BAKED), the build's LP_HOME is thrown away.
RUN set -eu; mkdir -p /opt/lpc/native; \
    if [ -n "$LPC_BINARIES" ]; then \
      export LP_HOME=/tmp/lphome LP_NO_UPDATE_CHECK=1; \
      if [ -n "$LPC_MANIFEST_URL" ]; then export LPC_MANIFEST_URL; else unset LPC_MANIFEST_URL; fi; \
      /opt/lpc/bin/python -c "import sys; from lp.lpc import binaries as b; v, done = b.update(names=sys.argv[2:], ver=sys.argv[1], quiet=True); miss = set(sys.argv[2:]) - {n for n, _ in done}; sys.exit('no build of %s for this platform in binaries %s' % (' '.join(sorted(miss)), v) if miss else 0)" "$LPC_BIN_VERSION" $LPC_BINARIES; \
      for n in $LPC_BINARIES; do install -m 0755 "/tmp/lphome/bin/$LPC_BIN_VERSION/$n" "/opt/lpc/native/$n"; done; \
      rm -rf /tmp/lphome; \
    fi; \
    ls -l /opt/lpc/native

# ---- 3. runtime ------------------------------------------------------------------------------------------------------
FROM ${PYTHON_IMAGE}@${PYTHON_DIGEST} AS runtime
ARG LPC_VERSION=dev
ARG LPC_BIN_VERSION=0.1.1
LABEL org.opencontainers.image.title="lpc" \
      org.opencontainers.image.description="LogicPacks lpc CLI for headless agents and CI" \
      org.opencontainers.image.source="https://github.com/Tech-Realm/logicpacks-cli" \
      org.opencontainers.image.url="https://logicpacks.io" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.version="${LPC_VERSION}" \
      io.logicpacks.bin-version="${LPC_BIN_VERSION}"
# git for lpc push / pack init; ca-certificates for HTTPS; nothing else.
RUN apt-get update -qq \
 && apt-get install -y -qq --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --gid 10001 lpc \
 && useradd --uid 10001 --gid 10001 --create-home --home-dir /home/lpc --shell /bin/sh lpc \
 && mkdir -p /home/lpc/.logicpacks /work \
 && chown lpc:lpc /home/lpc/.logicpacks /work \
 && chmod 0700 /home/lpc/.logicpacks
COPY --from=app /opt/lpc /opt/lpc
# Headless: never open a browser, no update nags. LPC_BIN_BAKED is a soft fallback (unlike LPC_BIN_DIR): the baked parts
# run from /opt/lpc/native with no network, any other part (lpmail, cloudflared, or all with --no-binaries) is downloaded
# and sha256-checked into ~/.logicpacks/bin on first use. User data lives in /home/lpc/.logicpacks (mount a volume there
# to keep spaces, notes, the key store and fetched binaries between runs).
ENV PATH=/opt/lpc/bin:$PATH \
    LPC_BIN_BAKED=/opt/lpc/native \
    LPC_BIN_VERSION=${LPC_BIN_VERSION} \
    LP_NO_BROWSER=1 \
    LPC_NO_BROWSER=1 \
    LP_NO_UPDATE_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/home/lpc
USER 10001:10001
WORKDIR /work
# Healthy = lpc starts and every baked binary is present and executable (doctor itself always exits 0; the API being
# down or keys being unset are not health failures in a headless image).
COPY install/distros/docker/healthcheck.py /opt/lpc/healthcheck.py
HEALTHCHECK --interval=60s --timeout=20s --start-period=5s --retries=3 \
  CMD ["/opt/lpc/bin/python", "/opt/lpc/healthcheck.py"]
ENTRYPOINT ["lpc"]
CMD ["--help"]
