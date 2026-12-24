# syntax=docker/dockerfile:1
#
# Canonical ITAMbox verification and development image.
#
# Mirrors the toolchain the blocking CI workflows assume on ubuntu-latest:
#   * Ubuntu 24.04 (the hosted-runner base)
#   * Python 3.12 (pyproject.toml: requires-python = ">=3.12,<3.13")
#   * uv 0.14.0 (pyproject.toml: [tool.uv] required-version = "==0.14.0")
#   * Node.js 26 (frontend, stylelint and E2E workflows)
#   * the native build dependencies CI installs for python-ldap,
#     psycopg[c], libmagic and xmlsec1
#   * Docker CLI + Compose plugin for the Docker-dependent checks (the daemon
#     is the host's, reached through a mounted /var/run/docker.sock)
#
# Base image and every downloaded tool are pinned (tag + digest or exact
# version + SHA-256). PostgreSQL is not baked in: docker-compose.verify.yml
# starts the same pinned postgres:18 image CI uses, plus the documented
# PostgreSQL 16 compatibility lane.

FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09

ARG DEBIAN_FRONTEND=noninteractive
ARG UV_VERSION=0.14.0
ARG NODE_VERSION=26.15.1
ARG NODE_SHA256=382e7f8a496c242fcfa2063d23d7904cb5b0629a6cb059e26548f047511e41ae
ARG DOCKER_CLI_VERSION=29.10.2
ARG DOCKER_CLI_SHA256=6813af07af22b513006ef8c5a06ce9de8e19342274fdd300999ebd11ef5501d9
ARG DOCKER_COMPOSE_VERSION=5.8.1
ARG DOCKER_COMPOSE_SHA256=cf2713394ca63900da5d00e0be12045634cea93a504e1ab2f2ae24eed7f2d359

# System packages: the same build/runtime surface CI installs for python-ldap
# (gcc, libldap2-dev, libpq-dev, libsasl2-dev, libssl-dev, libmagic1, xmlsec1)
# plus Python 3.12 with headers and venv support, git, curl, xz-utils and the
# GitHub CLI used by the architecture issue-state refresh check.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      build-essential \
      ca-certificates \
      curl \
      gh \
      git \
      libldap2-dev \
      libmagic1 \
      libpq-dev \
      libsasl2-dev \
      libssl-dev \
      python3 \
      python3.12 \
      python3.12-dev \
      python3.12-venv \
      xmlsec1 \
      xz-utils \
 && ln -sf /usr/bin/python3.12 /usr/local/bin/python \
 && rm -rf /var/lib/apt/lists/*

# Node.js 26, verified against the published SHA-256.
RUN set -eux; \
    curl -fsSL "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz" -o /tmp/node.tar.xz; \
    echo "${NODE_SHA256}  /tmp/node.tar.xz" | sha256sum --check --status; \
    tar -xJf /tmp/node.tar.xz -C /usr/local --strip-components=1 --no-same-owner; \
    rm /tmp/node.tar.xz; \
    node --version | grep -qx "v${NODE_VERSION}"; \
    npm --version

# uv 0.14.0 from the pinned release installer.
RUN set -eux; \
    curl -fsSL "https://astral.sh/uv/${UV_VERSION}/install.sh" -o /tmp/uv-install.sh; \
    env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh /tmp/uv-install.sh; \
    rm /tmp/uv-install.sh; \
    uv --version | grep -q "^uv ${UV_VERSION}"

# Docker CLI and Compose plugin (client only). Both downloads are verified
# against their published SHA-256 checksums.
RUN set -eux; \
    curl -fsSL "https://download.docker.com/linux/static/stable/x86_64/docker-${DOCKER_CLI_VERSION}.tgz" -o /tmp/docker.tgz; \
    echo "${DOCKER_CLI_SHA256}  /tmp/docker.tgz" | sha256sum --check --status; \
    tar -xzf /tmp/docker.tgz -C /tmp; \
    install -m 0755 /tmp/docker/docker /usr/local/bin/docker; \
    mkdir -p /usr/local/lib/docker/cli-plugins; \
    curl -fsSL "https://github.com/docker/compose/releases/download/v${DOCKER_COMPOSE_VERSION}/docker-compose-linux-x86_64" -o /usr/local/lib/docker/cli-plugins/docker-compose; \
    echo "${DOCKER_COMPOSE_SHA256}  /usr/local/lib/docker/cli-plugins/docker-compose" | sha256sum --check --status; \
    chmod 0755 /usr/local/lib/docker/cli-plugins/docker-compose; \
    rm -rf /tmp/docker /tmp/docker.tgz; \
    docker --version; \
    docker compose version

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /workspace
CMD ["bash"]
