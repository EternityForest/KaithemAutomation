# Platform-build step: turns the platform-independent wheel from the build
# step into a platform-specific .venv with all compiled dependencies.

# The wheel is platform-independent, so take it from the amd64 build image
# regardless of the platform we are building for.
ARG BUILDPLATFORM
FROM --platform=${BUILDPLATFORM} kaithem-build AS wheel

# Build natively for the target platform: this compiles the C extensions.
FROM debian:trixie-slim

ARG TARGETARCH

RUN rm -f /etc/apt/apt.conf.d/docker-clean; \
    echo 'Binary::apt::APT::Keep-Downloaded-Packages "true";' > /etc/apt/apt.conf.d/keep-cache

# Prevent interactive prompts during package installation
ENV DEBIAN_FRONTEND=noninteractive

RUN --mount=type=cache,id=apt-cache-${TARGETARCH},target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=apt-lists-${TARGETARCH},target=/var/lib/apt/lists,sharing=locked \
    apt-get update

# Central management of the debian deps list. Only the build and platform-build
# steps need the compile toolchain.
COPY ./KaithemAutomation/kaithem/data/debian_setup_dependencies.sh \
    /workspace/debian_setup_dependencies.sh

RUN --mount=type=cache,id=apt-cache-${TARGETARCH},target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=apt-lists-${TARGETARCH},target=/var/lib/apt/lists,sharing=locked \
    apt-get update && bash /workspace/debian_setup_dependencies.sh

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

COPY --from=wheel /workspace/build/*.whl /workspace/build/

# UV_LINK_MODE=copy ensures real files land in the venv instead of hardlinks
# into the temporary cache mount.
RUN --mount=type=cache,id=uv-cache-${TARGETARCH},sharing=locked,target=/root/.cache/uv \
    UV_LINK_MODE=copy uv venv --python /usr/bin/python3 /opt/kaithem-venv && \
    UV_LINK_MODE=copy uv pip install --python /opt/kaithem-venv /workspace/build/*.whl
