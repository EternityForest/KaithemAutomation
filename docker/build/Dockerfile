# Docker multi stage build that gets Rust and npm to compile the images.

# This expects its build context to be set to a workspace folder which
# contains KaithemAutomation and Dashbeard.


FROM debian:trixie AS builder
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

ARG TARGETARCH



RUN rm -f /etc/apt/apt.conf.d/docker-clean; \
    echo 'Binary::apt::APT::Keep-Downloaded-Packages "true";' > /etc/apt/apt.conf.d/keep-cache
   
RUN --mount=type=cache,id=apt-cache-${TARGETARCH},target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=apt-lists-${TARGETARCH},target=/var/lib/apt/lists,sharing=locked \
    apt-get update

# Prevent interactive prompts during package installation
ENV DEBIAN_FRONTEND=noninteractive

RUN --mount=type=cache,id=apt-cache-${TARGETARCH},target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=apt-lists-${TARGETARCH},target=/var/lib/apt/lists,sharing=locked \
    apt-get install -y \
    curl \
    build-essential \
    make sudo git unzip rsync python3-venv

# Install Node
RUN curl -fsSL https://fnm.vercel.app/install | bash

RUN /root/.local/share/fnm/fnm install --lts

RUN echo 'eval "$(fnm env --use-on-cd)"' >> /root/.bashrc
ENV PATH="/root/.local/share/fnm/aliases/default/bin:$PATH"

RUN node -v && npx -v


# Install Rust and wasm32-unknown-unknown

RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y

# Configure the environment path manually
ENV PATH="/root/.cargo/bin:${PATH}"

RUN rustup target add wasm32-unknown-unknown



RUN mkdir -p /workspace

# Central management of the debian deps list
COPY ./KaithemAutomation/kaithem/data/debian_setup_dependencies.sh \
    /workspace/debian_setup_dependencies.sh

RUN --mount=type=cache,id=apt-cache-${TARGETARCH},target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=apt-lists-${TARGETARCH},target=/var/lib/apt/lists,sharing=locked \
    apt-get update && bash /workspace/debian_setup_dependencies.sh



# Actually build!

RUN --mount=type=cache,id=root-npm-${TARGETARCH},target=/root/.npm \
    --mount=type=cache,id=cache-uv-${TARGETARCH},target=/root/.cache/uv \ 
    --mount=type=cache,id=cache-local-uv-${TARGETARCH},target=/root/.local/share/uv \
    --mount=type=bind,source=KaithemAutomation,target=/workspace/KaithemAutomation,rw  \
    --mount=type=bind,source=Dashbeard,target=/workspace/Dashbeard,rw  \
    --mount=type=cache,target=/workspace/KaithemAutomation/.venv \
    --mount=type=cache,target=/workspace/KaithemAutomation/__pycache__ \
    cd /workspace/KaithemAutomation && UV_LINK_MODE=copy uv sync


RUN mkdir -p /workspace/build  
RUN --mount=type=cache,id=root-npm-${TARGETARCH},target=/root/.npm \
    --mount=type=cache,id=cache-uv-${TARGETARCH},target=/root/.cache/uv \ 
    --mount=type=cache,id=cache-local-uv-${TARGETARCH},target=/root/.local/share/uv \
    --mount=type=bind,source=KaithemAutomation,target=/workspace/KaithemAutomation,rw  \
    --mount=type=bind,source=Dashbeard,target=/workspace/Dashbeard,rw \
    --mount=type=cache,target=/workspace/KaithemAutomation/.venv \
    --mount=type=cache,target=/workspace/KaithemAutomation/__pycache__ \
    --mount=type=cache,target=/workspace/KaithemAutomation/target \
    --mount=type=cache,target=/workspace/KaithemAutomation/wasm_kegs/__pycache__ \
    --mount=type=cache,target=/workspace/Dashbeard/.npm \
    --mount=type=cache,target=/workspace/Dashbeard/dist \
    rm -rf /workspace/build/* && \
    cd /workspace/Dashbeard && npm install && npm run build ; \
    cd /workspace/KaithemAutomation && npm install && \
    UV_LINK_MODE=copy uv run sphinx-build -M markdown doc_source doc_build_md && \
    rm -rf kaithem/src/docs/api && \
    cp -r doc_build_md/markdown/autoapi/kaithem/api/ kaithem/src/docs/ && \
    rm -rf doc_build_md && \
    UV_LINK_MODE=copy bash scripts/build-builtin-kegs.sh && \
    npm run build && \
    rm -f .venv/lib/python3.12/site-packages/pandas/pyproject.toml && \
    UV_LINK_MODE=copy bash scripts/uv_pinned_build.sh && \
    cp /workspace/KaithemAutomation/dist/*.whl /workspace/KaithemAutomation/pinned_requirements.txt /workspace/build/ && \
    tar --exclude=KaithemAutomation/.venv \
        --exclude=KaithemAutomation/target \
        --exclude=KaithemAutomation/node_modules \
        --exclude=KaithemAutomation/.test_venvs \
        --exclude=KaithemAutomation/.kaithem-podman-storage \
        --exclude=KaithemAutomation/.kaithem-podman-storage-in-container \
        --exclude=KaithemAutomation/docker \
        --exclude=KaithemAutomation/docker-build \
        --exclude=KaithemAutomation/dist \
        --exclude=KaithemAutomation/htmlcov \
        --exclude='*/__pycache__' --exclude='*/target' --exclude='*/node_modules' \
        -czf /workspace/build/src.tar.gz KaithemAutomation Dashbeard


ENV UV_TOOL_DIR=/opt/uv-tools
ENV UV_TOOL_BIN_DIR=/usr/local/bin
