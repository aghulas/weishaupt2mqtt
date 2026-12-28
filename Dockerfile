ARG BUILD_FROM=python:3.11-slim-bookworm
FROM ${BUILD_FROM}
# The add-on's version, which the Supervisor passes to the build: named in the installation report's experimental reads
ARG BUILD_VERSION=""

ENV LANG=C.UTF-8 \
    WEISHAUPT_ADDON_VERSION=${BUILD_VERSION} \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates \
      curl \
      jq \
      netcat-openbsd \
 && rm -rf /var/lib/apt/lists/*

# Pinned ebusd binary (aghulas/ebusd) verified by SHA-256
ARG TARGETARCH
ARG EBUSD_RELEASE=v26.1-weishaupt.2
ARG EBUSD_SHA256_aarch64=c7854b8aa5852451522b34ac253986c8ebbd74b23b27258d4d492f36e5aeec1d
ARG EBUSD_SHA256_amd64=587ef8962e89f6a894b8e8c4c4962589ff3e2cc257b09df15d2cb5c01ce165c3
RUN set -e; \
    case "${TARGETARCH:-$(dpkg --print-architecture)}" in \
      arm64|aarch64) arch="aarch64"; sha="${EBUSD_SHA256_aarch64}" ;; \
      amd64|x86_64)  arch="amd64";   sha="${EBUSD_SHA256_amd64}" ;; \
      *) echo "Unsupported architecture: ${TARGETARCH}"; exit 1 ;; \
    esac; \
    curl -fsSL -o /usr/bin/ebusd \
      "https://github.com/aghulas/ebusd/releases/download/${EBUSD_RELEASE}/ebusd-${arch}"; \
    echo "${sha}  /usr/bin/ebusd" | sha256sum -c -; \
    chmod 755 /usr/bin/ebusd

# Pinned Weishaupt CSV definitions verified by SHA-256
ARG DEFS_VERSION=4.10.0
ARG DEFS_SHA256=ce8988560d207185c171ef2a512e5de7042e6eea7a223911cb3821ca8bf7ba99
RUN set -e; \
    mkdir -p /etc/weishaupt/config; \
    curl -fsSL -o /tmp/defs.tar.gz \
      "https://github.com/aghulas/ebusd-configuration/releases/download/weishaupt-${DEFS_VERSION}/weishaupt-ebusd-config-${DEFS_VERSION}.tar.gz"; \
    echo "${DEFS_SHA256}  /tmp/defs.tar.gz" | sha256sum -c -; \
    tar xzf /tmp/defs.tar.gz -C /etc/weishaupt/config --strip-components=1; \
    rm -f /tmp/defs.tar.gz

WORKDIR /app
COPY pyproject.toml README.md /app/
COPY src /app/src
COPY data /app/data
# The metadata file must be the one of the definitions release (weishaupt-metadata-<version>.json, checked by SHA-256);
# a mismatch of versions stops the build rather than the bridge.
ARG DEFS_METADATA_SHA256=57f176e75fac97bc67394531942ddcfd2282bbbcebfbe1d33bc97f504fa5834d
RUN set -e; \
    mkdir -p /etc/weishaupt; \
    curl -fsSL -o /tmp/metadata.json \
      "https://github.com/aghulas/ebusd-configuration/releases/download/weishaupt-${DEFS_VERSION}/weishaupt-metadata-${DEFS_VERSION}.json"; \
    echo "${DEFS_METADATA_SHA256}  /tmp/metadata.json" | sha256sum -c -; \
    mv /tmp/metadata.json /etc/weishaupt/metadata.json; \
    have="$(jq -r '.definitions.version' /etc/weishaupt/metadata.json)"; \
    if [ "${have}" != "${DEFS_VERSION}" ]; then \
      echo "ERROR: metadata is for definitions ${have}, DEFS_VERSION is ${DEFS_VERSION}" >&2; exit 1; \
    fi
# Optional: a pre-release of the definitions (a GitHub pre-release, version like 4.0.0-rc.1), bundled beside the
# stable set in /etc/weishaupt/preview and run only with the option definitions_preview. Empty: none bundled (the
# option then does nothing and says so). Updating the bundled pre-release is these three ARGs and a rebuild, as
# for the stable set; the same checks apply (SHA-256 of both files, the metadata's version).
ARG DEFS_PREVIEW_VERSION=4.0.0-rc.2
ARG DEFS_PREVIEW_SHA256=1b642f36da864b8f708a7f2f8058fb138f99af5cc752baea7ee2f071e2dc8861
ARG DEFS_PREVIEW_METADATA_SHA256=76a720e5bf6c279a7c3956da7a80a00d9552606fb7a1f0c7b85ac07835cae0ec
RUN set -e; \
    if [ -z "${DEFS_PREVIEW_VERSION}" ]; then exit 0; fi; \
    case "${DEFS_PREVIEW_VERSION}" in *-rc.*) ;; *) echo "ERROR: DEFS_PREVIEW_VERSION ${DEFS_PREVIEW_VERSION} is not a pre-release (-rc.N)" >&2; exit 1;; esac; \
    mkdir -p /etc/weishaupt/preview/config; \
    base="https://github.com/aghulas/ebusd-configuration/releases/download/weishaupt-${DEFS_PREVIEW_VERSION}"; \
    curl -fsSL -o /tmp/defs.tar.gz "${base}/weishaupt-ebusd-config-${DEFS_PREVIEW_VERSION}.tar.gz"; \
    echo "${DEFS_PREVIEW_SHA256}  /tmp/defs.tar.gz" | sha256sum -c -; \
    tar xzf /tmp/defs.tar.gz -C /etc/weishaupt/preview/config --strip-components=1; \
    rm -f /tmp/defs.tar.gz; \
    curl -fsSL -o /tmp/metadata.json "${base}/weishaupt-metadata-${DEFS_PREVIEW_VERSION}.json"; \
    echo "${DEFS_PREVIEW_METADATA_SHA256}  /tmp/metadata.json" | sha256sum -c -; \
    mv /tmp/metadata.json /etc/weishaupt/preview/metadata.json; \
    have="$(jq -r '.definitions.version' /etc/weishaupt/preview/metadata.json)"; \
    if [ "${have}" != "${DEFS_PREVIEW_VERSION}" ]; then \
      echo "ERROR: preview metadata is for definitions ${have}, DEFS_PREVIEW_VERSION is ${DEFS_PREVIEW_VERSION}" >&2; exit 1; \
    fi
RUN pip install --no-cache-dir .

COPY docker/run.sh /run.sh
COPY docker/healthcheck.sh /healthcheck.sh
RUN chmod +x /run.sh /healthcheck.sh

# Healthy while starting (up to about two minutes: ebusd's port, its first scan, the scan of scan_addresses) and
# while the bundled ebusd answers on its loopback port; never tied to the bus signal. See docker/healthcheck.sh.
HEALTHCHECK --interval=60s --timeout=15s --start-period=180s --retries=3 CMD ["/healthcheck.sh"]

ENTRYPOINT ["/run.sh"]
