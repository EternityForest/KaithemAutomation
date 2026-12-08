variable "DOCKER_BUILD_DIR" {}
variable "KAITHEM_VERSION" {}

variable "SOURCE_DATE_EPOCH" {
  type    = number
  default = 0
}

group "default" {
  targets = ["kaithem", "kaithem-kiosk", "kaithem-dev"]
}
variable "CACHE_DIR" {
  default = "${BAKE_CMD_CONTEXT}/.buildx-cache"
}



# Build step: platform-independent wheel. amd64 only, runs on the host.
target "kaithem-build" {
  platforms  = ["linux/amd64"]
  output     = ["type=cache"]
  cache-from = ["type=local,src=${CACHE_DIR}/build"]
  cache-to   = ["type=local,dest=${CACHE_DIR}/build,mode=max"]
  
  args = {
    SOURCE_DATE_EPOCH = "${SOURCE_DATE_EPOCH}"  
  }
}

# Platform-build step: installs the wheel from build into a native venv with
# all compiled deps. Runs once per target platform.
target "kaithem-platform-build" {
  contexts   = { kaithem-build = "target:kaithem-build" }
  platforms  = ["linux/amd64", "linux/arm64"]
  output     = ["type=cache"]
  cache-from = ["type=local,src=${CACHE_DIR}/platform-build"]
  cache-to   = ["type=local,dest=${CACHE_DIR}/platform-build,mode=max"]
  args = {
    SOURCE_DATE_EPOCH = "${SOURCE_DATE_EPOCH}"  
  }
}

# Native rust builder used by the kiosk image.
target "kaithem-native-rust-builder" {
  platforms  = ["linux/amd64", "linux/arm64"]
  output     = ["type=cache"]
  cache-from = ["type=local,src=${CACHE_DIR}/rust-builder"]
  cache-to   = ["type=local,dest=${CACHE_DIR}/rust-builder,mode=max"]
  args = {
    SOURCE_DATE_EPOCH = "${SOURCE_DATE_EPOCH}"  
  }
}

target "kaithem" {
  contexts   = { kaithem-platform-build = "target:kaithem-platform-build" }
  platforms  = ["linux/amd64", "linux/arm64"]
  output     = ["type=oci,dest=${DOCKER_BUILD_DIR}/kaithem-${KAITHEM_VERSION}.tar,rewrite-timestamp=true"]
  cache-from = ["type=local,src=${CACHE_DIR}/kaithem"]
  cache-to   = ["type=local,dest=${CACHE_DIR}/kaithem,mode=max"]
  args = {
    SOURCE_DATE_EPOCH = "${SOURCE_DATE_EPOCH}"  
  }
}

target "kaithem-kiosk" {
  contexts   = { kaithem-native-rust-builder = "target:kaithem-native-rust-builder" }
  platforms  = ["linux/amd64", "linux/arm64"]
  output     = ["type=oci,dest=${DOCKER_BUILD_DIR}/kaithem-kiosk-${KAITHEM_VERSION}.tar,rewrite-timestamp=true"]
  cache-from = ["type=local,src=${CACHE_DIR}/kiosk"]
  cache-to   = ["type=local,dest=${CACHE_DIR}/kiosk,mode=max"]
  args = {
    SOURCE_DATE_EPOCH = "${SOURCE_DATE_EPOCH}"  
  }
}

target "kaithem-embedded-lab-rust" {
  contexts   = { kaithem-embedded-lab-rust = "target:kaithem-embedded-lab-rust" }
  platforms  = ["linux/amd64"]
  output     = ["type=oci,dest=${DOCKER_BUILD_DIR}/kaithem-embedded-lab-rust-${KAITHEM_VERSION}.tar,rewrite-timestamp=true"]
  cache-from = ["type=local,src=${CACHE_DIR}/embedded-lab-rust"]
  cache-to   = ["type=local,dest=${CACHE_DIR}/embedded-lab-rust,mode=max"]
  args = {
    SOURCE_DATE_EPOCH = "${SOURCE_DATE_EPOCH}"  
  }
}

target "kaithem-dev" {
  contexts   = { kaithem-build = "target:kaithem-build" }
  platforms  = ["linux/amd64"]
  output     = ["type=oci,dest=${DOCKER_BUILD_DIR}/kaithem-dev-${KAITHEM_VERSION}.tar,rewrite-timestamp=true"]
  cache-from = ["type=local,src=${CACHE_DIR}/dev"]
  cache-to   = ["type=local,dest=${CACHE_DIR}/dev,mode=max"]
  args = {
    SOURCE_DATE_EPOCH = "${SOURCE_DATE_EPOCH}"  
  }
}