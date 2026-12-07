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
    avrdude \
    && rm -rf /var/lib/apt/lists/*

# 1. Install rustup, stable, pinned nightly (+ rust-src), and Tier-2 RISC-V targets
RUN curl --proto '=https' --tlsv1.2 -sSf https://rustup.rs | sh -s -- -y \
    --default-toolchain stable \
    --profile minimal 

RUN rustup target add \
        xtensa-esp32-espidf \
        xtensa-esp32s2-espidf \
        xtensa-esp32s3-espidf  
        
        
RUN rustup target add \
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
        aarch64-unknown-linux-musl


RUN rustup toolchain install "${NIGHTLY_VERSION}" \
        --profile minimal \
        --component rust-src

RUN rustup target add --toolchain "${NIGHTLY_VERSION}" \
        avr-none \ 
        msp430-none-elf \
        riscv32ec-unknown-none-elf 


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




# Install PlatformIO in an isolated env (include pip for platform framework scripts)
RUN uv tool install --with pip platformio



# Define representative [env:*] targets for
# every architecture/framework you need
RUN cat <<'EOF' > platformio.ini
[env:esp32_xtensa]
platform = espressif32
board = esp32-s3-devkitc-1
framework = arduino

[env:esp32_riscv]
platform = espressif32
board = esp32-c3-devkitm-1
framework = arduino

[env:nanorp2040connect]
platform = raspberrypi
board = nanorp2040connect
debug_tool = cmsis-dap


[env:stm32]
platform = ststm32
board = blackpill_f411ce
framework = arduino

[env:program_via_AVRISP]
platform = atmelavr
framework = arduino
upload_protocol = custom

[env:nano33ble]
platform = nordicnrf52
board = nano33ble
board_build.mcu = nrf52840

[env:calliope_mini]
platform = nordicnrf51
board = calliope_mini


EOF

# Install core build runner + each target in separate cached layers
RUN pio pkg install -g --tool "platformio/tool-scons"
RUN pio pkg install -e esp32_xtensa && rm -rf /opt/platformio/.cache
RUN pio pkg install -e esp32_riscv && rm -rf /opt/platformio/.cache
RUN pio pkg install -e rp2040 && rm -rf /opt/platformio/.cache
RUN pio pkg install -e stm32 && rm -rf /opt/platformio/.cache

# Clean up seed config and ensure non-root/rootless containers can read toolchains
RUN rm -rf /tmp/pio-seed && chmod -R a+rX /opt/platformio



RUN printf '#!/bin/sh\n. /usr/local/cargo/export-esp.sh\nexec "$@"\n' > /usr/local/bin/entrypoint.sh \
    && chmod +x /usr/local/bin/entrypoint.sh

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["bash"]