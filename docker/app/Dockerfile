# The platform-build step already compiled everything into a native venv for
# this exact platform. Just copy it in.
FROM kaithem-platform-build AS platform

FROM debian:trixie-slim

LABEL org.opencontainers.image.title="KaithemAutomation"
LABEL org.opencontainers.image.description="Home/Commercial Automation server"
LABEL org.opencontainers.image.documentation="https://github.com/EternityForest/KaithemAutomation"
LABEL org.opencontainers.image.source="https://github.com/EternityForest/KaithemAutomation"
LABEL org.opencontainers.image.licenses="GPL-3.0"

ARG KAITHEM_VERSION
ARG TARGETARCH

RUN rm -f /etc/apt/apt.conf.d/docker-clean; \
    echo 'Binary::apt::APT::Keep-Downloaded-Packages "true";' > /etc/apt/apt.conf.d/keep-cache


# Prevent interactive prompts during package installation
ENV DEBIAN_FRONTEND=noninteractive


COPY ./KaithemAutomation/kaithem/data/debian_core_utils.sh \
    /workspace/debian_core_utils.sh
   
RUN --mount=type=cache,id=apt-cache-${TARGETARCH},target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=apt-lists-${TARGETARCH},target=/var/lib/apt/lists,sharing=locked \
        apt-get update && bash /workspace/debian_core_utils.sh

# Central management of the debian deps list
COPY ./KaithemAutomation/kaithem/data/debian_runtime_dependencies.sh \
    /workspace/debian_runtime_dependencies.sh

RUN --mount=type=cache,id=apt-cache-${TARGETARCH},target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=apt-lists-${TARGETARCH},target=/var/lib/apt/lists,sharing=locked \
    apt-get update && bash /workspace/debian_runtime_dependencies.sh

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/
ENV UV_TOOL_DIR=/opt/uv-tools
ENV UV_TOOL_BIN_DIR=/usr/local/bin

# Bring in the platform-specific venv built by the platform-build step.
COPY --from=platform /opt/kaithem-venv /opt/kaithem-venv
ENV PATH="/opt/kaithem-venv/bin:${PATH}"

RUN --mount=type=cache,id=uv-cache-${TARGETARCH},sharing=locked,target=/root/.cache/uv \
    UV_LINK_MODE=copy uv tool install debugpy

RUN mkdir -p /app-home ; \
    chown -R 1000:1000 /app-home ; 

ENV HOME=/app-home
ENV JACK_NO_START_SERVER=1

# gi lives in the system packages, so expose it inside the venv.
RUN ln -s /usr/lib/python3/dist-packages/gi /opt/kaithem-venv/lib/python3.13/site-packages/gi

ENTRYPOINT ["pw-jack", "kaithem"]
