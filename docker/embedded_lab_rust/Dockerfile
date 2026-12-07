FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    RUSTUP_HOME=/usr/local/rustup \
    CARGO_HOME=/usr/local/cargo \
    PATH=/usr/local/cargo/bin:$PATH \
    NIGHTLY_VERSION=nightly-2026-11-01

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    clang \
    curl \
    git \
    libclang-dev \
    libssl-dev \
    libudev-dev \
    llvm-dev \
    pkg-config \
    python3 \
    libudev1 \
    libusb-1.0-0 \
    avrdude \
    esptool \
    && rm -rf /var/lib/apt/lists/*

# 1. Install rustup, stable, pinned nightly (+ rust-src), and Tier-2 RISC-V targets
RUN curl --proto '=https' --tlsv1.2 -sSf https://rustup.rs | sh -s -- -y \
    --default-toolchain stable \
    --profile minimal 

RUN rustup target add \
        xtensa-esp32-espidf \
        xtensa-esp32s2-espidf \
        xtensa-esp32s3-espidf  \
        riscv32imc-unknown-none-elf \
        riscv32imac-unknown-none-elf \ 
        riscv32imafc-unknown-none-elf \
        wasm32-unknown-unknown \
        thumbv6m-none-eabi \
        thumbv7m-none-eabi \
        thumbv7em-none-eabi \
        thumbv7em-none-eabihf \
        thumbv8m.base-none-eabi \
        thumbv8m.main-none-eabihf \
        riscv32imc-esp-espidf \
        riscv32imac-esp-espidf \
        aarch64-unknown-linux-gnu \
        arm-unknown-linux-gnueabi \
        arm-unknown-linux-gnueabihf \
        aarch64-unknown-linux-musl \
        x86_64-pc-windows-msvc \
        aarch64-pc-windows-msvc



RUN rustup toolchain install "${NIGHTLY_VERSION}" \
        --profile minimal \
        --component rust-src

RUN rustup target add --toolchain "${NIGHTLY_VERSION}" \
        avr-none \ 
        msp430-none-elf \
        riscv32ec-unknown-none-elf 

RUN rustup component remove rust-docs


# 2. Install Espressif Xtensa toolchain via espup (pass GITHUB_TOKEN secret in CI to avoid rate limits)
RUN --mount=type=secret,id=github_token \
    GITHUB_TOKEN=$(cat /run/secrets/github_token 2>/dev/null || true) \
    cargo install espup --locked \
    && espup install \
        --targets esp32,esp32s2,esp32s3 \
        --export-file /usr/local/cargo/export-esp.sh \
    && rm -rf /usr/local/cargo/registry /usr/local/cargo/git

# 3. Optional: pre-install flashing and debug tools
RUN cargo install --locked espflash probe-rs-tools wlink \
    && rm -rf /usr/local/cargo/registry /usr/local/cargo/git

# 4. Ensure non-root users can read toolchains and write to cargo cache subdirs
RUN chmod -R a+rX "${RUSTUP_HOME}" "${CARGO_HOME}"


##### PIO


# Copy the standalone uv binary from Astral's official image
COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv

# Store isolated tool venvs and binaries in global paths instead of /root/.local
ENV UV_TOOL_DIR=/opt/uv/tools \
    UV_TOOL_BIN_DIR=/usr/local/bin \
    UV_NO_CACHE=1 \
    PLATFORMIO_CORE_DIR=/opt/platformio




RUN printf '#!/bin/sh\n. /usr/local/cargo/export-esp.sh\nexec "$@"\n' > /usr/local/bin/entrypoint.sh \
    && chmod +x /usr/local/bin/entrypoint.sh

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["bash"]