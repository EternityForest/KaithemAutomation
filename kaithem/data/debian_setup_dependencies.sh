#!/bin/bash

# These are needed when installing the app because
# UV will use them to build wheels

apt-get install -y \
    gcc g++ make ninja-build cmake pkg-config clang libclang-dev \
    linux-libc-dev libasound2-dev libjack-jackd2-dev python3-dev \
    liblilv-dev libopus-dev libeigen3-dev faust