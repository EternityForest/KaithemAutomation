# Platform-build step: creates the copyable native venv directly from
# the source tree + pinned requirements handed over by the build step.
# There is no runtime wheel: the maturin crates compile here, once per
# target platform, and link their platform libraries natively.

# The source tarball + pinned requirements are platform-independent,
# so take them from the amd64 build image regardless of the target.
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

# Rust toolchain, to compile the maturin crates (audio-graph, moonshine-stt).
RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y
ENV PATH="/root/.cargo/bin:${PATH}"

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

COPY --from=wheel /workspace/build/src.tar.gz /workspace/build/pinned_requirements.txt /workspace/build/

# UV_LINK_MODE=copy ensures real files land in the venv instead of hardlinks
# into the temporary cache mount. The pinned requirements install the
# registry deps plus both crates (./crates/... paths, relative to the
# extracted source tree); the root project then installs non-editable
# from the same tree, its bare audio-graph/moonshine-stt requirements
# already satisfied by the crate installs.
RUN --mount=type=cache,id=uv-cache-${TARGETARCH},sharing=locked,target=/root/.cache/uv \
    mkdir -p /workspace/src && \
    tar -xzf /workspace/build/src.tar.gz -C /workspace/src && \
    cd /workspace/src/KaithemAutomation && \
    UV_LINK_MODE=copy uv venv --python /usr/bin/python3 /opt/kaithem-venv && \
    UV_LINK_MODE=copy uv pip install --python /opt/kaithem-venv -r /workspace/build/pinned_requirements.txt && \
    UV_LINK_MODE=copy uv pip install --python /opt/kaithem-venv . && \
    /opt/kaithem-venv/bin/python -c "import kaithem, audio_graph, moonshine_stt" && \
    test -x /opt/kaithem-venv/bin/kaithem
