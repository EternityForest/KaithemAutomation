# Embedded Rust lab image: pre-caches toolchains + build-std artifacts for
# AVR, Cortex-M (STM32/nRF/etc), RISC-V, Espressif (bare-metal + esp-idf),
# WASM, and Linux gnu targets.
#
# Deliberately excluded: MSP430 (no non-brittle FOSS toolchain in Debian),
# Windows MSVC targets, musl targets. Project-local crates/libraries are
# intentionally NOT precached.
#
# Caveats:
# - The ESP-IDF C SDK is NOT baked in; esp-idf-sys/embuild download and build
#   it per-project. Because CARGO_TARGET_DIR is shared, esp-idf projects must
#   set CARGO_WORKSPACE_DIR in their .cargo/config.toml (see embuild docs).
# - build-std artifacts are sensitive to rustflags/profile/toolchain. The
#   precache below uses the standard esp-idf rustflags (--cfg espidf_time64)
#   and the release profile; dev-profile artifacts build on first use.
# - riscv32*-esp-espidf std is pinned to nightly-2026-10-19 because newer
#   nightlies cannot build std for ESP-IDF yet (rust-lang/rust#164555).

FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    RUSTUP_HOME=/usr/local/rustup \
    CARGO_HOME=/usr/local/cargo \
    PATH=/usr/local/cargo/bin:$PATH \
    NIGHTLY_VERSION=nightly-2026-10-19

# ---------------------------------------------------------------------------
# 1. System packages: flashers, debug probes, AVR/ARM cross toolchains
# ---------------------------------------------------------------------------
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    git \
    unzip \
    xz-utils \
    nano \
    python3 \
    pkg-config \
    libudev1 \
    libusb-1.0-0 \
    avrdude \
    gcc-avr \
    avr-libc \
    gcc-arm-none-eabi \
    binutils-arm-none-eabi \
    openocd \
    stlink-tools \
    dfu-util \
    simavr \
    && rm -rf /var/lib/apt/lists/*

# ---------------------------------------------------------------------------
# 2. Rust toolchains: stable (default) + pinned nightly for esp-idf RISC-V
# ---------------------------------------------------------------------------
RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y \
    --default-toolchain stable \
    --profile minimal

# Pinned nightly: rust-src for build-std, rustfmt for esp-idf-sys bindings
RUN rustup toolchain install "${NIGHTLY_VERSION}" \
    --profile minimal \
    --component rust-src,rustfmt

# Bare-metal / host targets on stable (tier 1-2, prebuilt std available)
RUN rustup target add \
    thumbv6m-none-eabi \
    thumbv7m-none-eabi \
    thumbv7em-none-eabi \
    thumbv7em-none-eabihf \
    thumbv8m.base-none-eabi \
    thumbv8m.main-none-eabi \
    thumbv8m.main-none-eabihf \
    riscv32imc-unknown-none-elf \
    riscv32imac-unknown-none-elf \
    riscv32imafc-unknown-none-elf \
    riscv32em-unknown-none-elf \
    riscv32emc-unknown-none-elf \
    wasm32-unknown-unknown \
    aarch64-unknown-linux-gnu \
    arm-unknown-linux-gnueabi \
    arm-unknown-linux-gnueabihf

# NOTE: avr-none, xtensa-*, and *-esp-espidf targets are NOT in rustup
# dists; they are provided by the esp toolchain (espup) and built on demand
# via build-std (precached in section 6).

# ---------------------------------------------------------------------------
# 3. Espressif Xtensa toolchain via espup (single install, all ESP targets)
#    Pass GITHUB_TOKEN secret in CI to avoid GitHub API rate limits.
# ---------------------------------------------------------------------------
RUN --mount=type=secret,id=github_token \
    GITHUB_TOKEN=$(cat /run/secrets/github_token 2>/dev/null || true) \
    cargo install espup --locked \
    && espup install \
        --targets all \
        --esp-riscv-gcc \
        --export-file /usr/local/cargo/export-esp.sh \
    && rm -rf /usr/local/cargo/registry /usr/local/cargo/git

# ---------------------------------------------------------------------------
# 4. Flash / debug tools (prebuilt release binaries where available)
# ---------------------------------------------------------------------------
ARG ESPFLASH_VERSION=4.7.0
ARG PROBE_RS_VERSION=0.32.0
ARG WLINK_VERSION=0.1.3

RUN set -eux; \
    # espflash + cargo-espflash
    curl -fsSL -o /tmp/espflash.zip \
        "https://github.com/esp-rs/espflash/releases/download/v${ESPFLASH_VERSION}/espflash-x86_64-unknown-linux-gnu.zip"; \
    curl -fsSL -o /tmp/cargo-espflash.zip \
        "https://github.com/esp-rs/espflash/releases/download/v${ESPFLASH_VERSION}/cargo-espflash-x86_64-unknown-linux-gnu.zip"; \
    unzip -o /tmp/espflash.zip -d /tmp/espflash; \
    unzip -o /tmp/cargo-espflash.zip -d /tmp/cargo-espflash; \
    install -m 755 /tmp/espflash/espflash /usr/local/bin/espflash; \
    install -m 755 /tmp/cargo-espflash/cargo-espflash /usr/local/bin/cargo-espflash; \
    # probe-rs (probe-rs, cargo-embed, cargo-flash, ...)
    curl -fsSL -o /tmp/probe-rs.tar.xz \
        "https://github.com/probe-rs/probe-rs/releases/download/v${PROBE_RS_VERSION}/probe-rs-tools-x86_64-unknown-linux-gnu.tar.xz"; \
    tar -xJf /tmp/probe-rs.tar.xz -C /tmp; \
    install -m 755 /tmp/probe-rs-tools-x86_64-unknown-linux-gnu/probe-rs /usr/local/bin/probe-rs; \
    install -m 755 /tmp/probe-rs-tools-x86_64-unknown-linux-gnu/cargo-embed /usr/local/bin/cargo-embed; \
    install -m 755 /tmp/probe-rs-tools-x86_64-unknown-linux-gnu/cargo-flash /usr/local/bin/cargo-flash; \
    # wlink (WCH CH32V)
    curl -fsSL -o /tmp/wlink.tar.gz \
        "https://github.com/ch32-rs/wlink/releases/download/v${WLINK_VERSION}/wlink-v${WLINK_VERSION}-linux-x64.tar.gz"; \
    tar -xzf /tmp/wlink.tar.gz -C /tmp; \
    install -m 755 /tmp/wlink-linux-x64/wlink /usr/local/bin/wlink; \
    rm -rf /tmp/espflash* /tmp/cargo-espflash* /tmp/probe-rs* /tmp/wlink*

# Small cargo-installed tools (no usable prebuilt releases)
RUN cargo install --locked ldproxy elf2uf2-rs ravedude \
    && rm -rf /usr/local/cargo/registry /usr/local/cargo/git

# ---------------------------------------------------------------------------
# 5. Python-based tools via uv (esptool for classic ESP flashing, nrfutil)
# ---------------------------------------------------------------------------
COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv

ENV UV_TOOL_DIR=/opt/uv/tools \
    UV_TOOL_BIN_DIR=/usr/local/bin

RUN uv tool install esptool \
    && uv tool install nrfutil

# ---------------------------------------------------------------------------
# 6. Precache build-std artifacts for tier-3 targets via dummy compiles
#    into a shared target dir so real projects reuse them.
# ---------------------------------------------------------------------------
ENV CARGO_TARGET_DIR=/opt/cargo-target

# --- AVR (avr-none, core only, needs explicit target-cpu) ---
# Note: cargo reads .cargo/config.toml from the cwd, not the manifest dir,
# so flags are passed explicitly here.
RUN mkdir -p /tmp/precache-avr/src && \
    printf '[package]\nname = "precache-avr"\nversion = "0.1.0"\nedition = "2021"\n' > /tmp/precache-avr/Cargo.toml && \
    echo '#![no_std] #![no_main] #[panic_handler] fn panic(_: &core::panic::PanicInfo) -> ! { loop {} }' > /tmp/precache-avr/src/lib.rs && \
    RUSTFLAGS='-C target-cpu=atmega328p' \
    cargo +"${NIGHTLY_VERSION}" build --release --lib --manifest-path /tmp/precache-avr/Cargo.toml \
        --target avr-none -Z build-std=core && \
    rm -rf /tmp/precache-avr

# --- Xtensa bare-metal (esp-hal) + Xtensa esp-idf, via esp toolchain ---
RUN mkdir -p /tmp/precache-xt/src && \
    printf '[package]\nname = "precache-xt"\nversion = "0.1.0"\nedition = "2021"\n' > /tmp/precache-xt/Cargo.toml && \
    echo '#![no_std] #![no_main] #[panic_handler] fn panic(_: &core::panic::PanicInfo) -> ! { loop {} }' > /tmp/precache-xt/src/lib.rs && \
    for t in xtensa-esp32-none-elf xtensa-esp32s2-none-elf xtensa-esp32s3-none-elf; do \
        cargo +esp build --release --lib --manifest-path /tmp/precache-xt/Cargo.toml \
            --target "$t" -Z build-std=core; \
    done && \
    for t in xtensa-esp32-espidf xtensa-esp32s2-espidf xtensa-esp32s3-espidf; do \
        RUSTFLAGS='--cfg espidf_time64' \
        cargo +esp build --release --lib --manifest-path /tmp/precache-xt/Cargo.toml \
            --target "$t" -Z build-std=std,panic_abort; \
    done && \
    rm -rf /tmp/precache-xt

# --- RISC-V esp-idf, via pinned nightly (rust-lang/rust#164555) ---
RUN mkdir -p /tmp/precache-rv/src && \
    printf '[package]\nname = "precache-rv"\nversion = "0.1.0"\nedition = "2021"\n' > /tmp/precache-rv/Cargo.toml && \
    echo '#![no_std] #![no_main] #[panic_handler] fn panic(_: &core::panic::PanicInfo) -> ! { loop {} }' > /tmp/precache-rv/src/lib.rs && \
    for t in riscv32imc-esp-espidf riscv32imac-esp-espidf riscv32imafc-esp-espidf; do \
        RUSTFLAGS='--cfg espidf_time64' \
        cargo +"${NIGHTLY_VERSION}" build --release --lib --manifest-path /tmp/precache-rv/Cargo.toml \
            --target "$t" -Z build-std=std,panic_abort; \
    done && \
    rm -rf /tmp/precache-rv

# ---------------------------------------------------------------------------
# 7. Housekeeping
# ---------------------------------------------------------------------------
# Drop rust-docs from every toolchain to save space
RUN rustup component remove --toolchain stable rust-docs || true; \
    rustup component remove --toolchain "${NIGHTLY_VERSION}" rust-docs || true; \
    rustup component remove --toolchain esp rust-docs || true

# Allow non-root users to read toolchains
RUN chmod -R a+rX "${RUSTUP_HOME}" "${CARGO_HOME}"

# Source esp environment (xtensa toolchain paths) for every shell
RUN printf '#!/bin/sh\n. /usr/local/cargo/export-esp.sh\nexec "$@"\n' > /usr/local/bin/entrypoint.sh \
    && chmod +x /usr/local/bin/entrypoint.sh

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["bash"]