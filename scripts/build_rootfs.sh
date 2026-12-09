#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ART_DIR="${ROOT_DIR}/artifacts"
mkdir -p "${ART_DIR}"

ARCH="$(uname -m)"
echo "==> Detecting latest Firecracker release for ${ARCH}..."
RELEASE_URL="https://github.com/firecracker-microvm/firecracker/releases"
LATEST_TAG="$(basename "$(curl -fsSLI -o /dev/null -w '%{url_effective}' "${RELEASE_URL}/latest")")"
echo "==> Latest Firecracker tag: ${LATEST_TAG}"

if [[ ! -x "${ART_DIR}/firecracker" ]]; then
  FC_TGZ="firecracker-${LATEST_TAG}-${ARCH}.tgz"
  curl -fsSL -o "/tmp/${FC_TGZ}" "${RELEASE_URL}/download/${LATEST_TAG}/${FC_TGZ}"
  tar -xzf "/tmp/${FC_TGZ}" -C /tmp
  cp "/tmp/release-${LATEST_TAG}-${ARCH}/firecracker-${LATEST_TAG}-${ARCH}" "${ART_DIR}/firecracker"
  chmod +x "${ART_DIR}/firecracker"
  rm -rf "/tmp/${FC_TGZ}" "/tmp/release-${LATEST_TAG}-${ARCH}"
fi

if [[ ! -f "${ART_DIR}/vmlinux" ]]; then
  CI_VERSION="${LATEST_TAG%.*}"
  S3_URL="https://s3.amazonaws.com/spec.ccfc.min"
  KERNEL_KEY="$(curl -fsSL "${S3_URL}?list-type=2&prefix=firecracker-ci/${CI_VERSION}/${ARCH}/vmlinux-" \
    | grep -oP "(?<=<Key>)(firecracker-ci/${CI_VERSION}/${ARCH}/vmlinux-[0-9]+\.[0-9]+\.[0-9]{1,3})(?=</Key>)" \
    | sort -V | tail -n 1 || true)"
  if [[ -z "${KERNEL_KEY}" ]]; then
    LATEST_CI_PREFIX="$(curl -fsSL "${S3_URL}?list-type=2&prefix=firecracker-ci/&delimiter=/" \
      | grep -oP "(?<=<Prefix>)(firecracker-ci/v[0-9]+\.[0-9]+/)(?=</Prefix>)" \
      | sort -V | tail -n 1)"
    KERNEL_KEY="$(curl -fsSL "${S3_URL}?list-type=2&prefix=${LATEST_CI_PREFIX}${ARCH}/vmlinux-" \
      | grep -oP "(?<=<Key>)(${LATEST_CI_PREFIX}${ARCH}/vmlinux-[0-9]+\.[0-9]+\.[0-9]{1,3})(?=</Key>)" \
      | sort -V | tail -n 1)"
  fi
  echo "==> Downloading kernel: ${KERNEL_KEY}"
  curl -fsSL -o "${ART_DIR}/vmlinux" "${S3_URL}/${KERNEL_KEY}"
fi

if [[ -f "${ART_DIR}/base-rootfs.ext4" ]]; then
  echo "==> base-rootfs.ext4 already exists, skipping build."
  exit 0
fi

echo "==> Building rootfs with Chromium, Xvfb, Blender, Python3..."
BUILD_CTX="$(mktemp -d)"
cat > "${BUILD_CTX}/Dockerfile" <<'EOF'
FROM debian:bookworm-slim
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 \
    python3-pip \
    curl \
    iproute2 \
    zstd \
    xvfb \
    chromium \
    blender \
    ca-certificates \
    procps \
    util-linux \
    libatomic1 \
    && pip install --no-cache-dir --break-system-packages playwright \
    && rm -rf /var/lib/apt/lists/*
RUN mkdir -p /mnt/user /opt /tmp /run /dev/shm \
    && chmod 1777 /tmp /dev/shm
EOF

docker build -t fc-exp-rootfs:latest "${BUILD_CTX}"
CID="$(docker create fc-exp-rootfs:latest)"

ROOTFS_DIR="$(mktemp -d)"
docker export "${CID}" | tar -xf - -C "${ROOTFS_DIR}"
docker rm "${CID}" >/dev/null
rm -rf "${BUILD_CTX}"

cp "${ROOT_DIR}/scripts/guest_agent.py" "${ROOTFS_DIR}/opt/guest_agent.py"
cp "${ROOT_DIR}/scripts/render_test.py" "${ROOTFS_DIR}/opt/render_test.py"
chmod +x "${ROOTFS_DIR}/opt/guest_agent.py"

rm -f "${ROOTFS_DIR}/sbin/init"
cat > "${ROOTFS_DIR}/sbin/init" <<'EOF'
#!/bin/sh
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export HOME=/tmp/home
export TMPDIR=/tmp
export XDG_CONFIG_HOME=/tmp/xdg-config
export XDG_CACHE_HOME=/tmp/xdg-cache

mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
mkdir -p /dev/pts /dev/shm /tmp /run
mount -t devpts devpts /dev/pts
mount -t tmpfs -o size=512m tmpfs /tmp
mount -t tmpfs -o size=256m tmpfs /dev/shm
mount -t tmpfs tmpfs /run
mkdir -p /tmp/home /tmp/xdg-config /tmp/xdg-cache

ip link set lo up
ip addr add 172.16.0.2/24 dev eth0
ip link set eth0 up
ip route add default via 172.16.0.1

mkdir -p /mnt/user
mount /dev/vdb /mnt/user

exec python3 /opt/guest_agent.py
EOF
chmod +x "${ROOTFS_DIR}/sbin/init"

# Create 3000M sparse ext4 image
IMG="${ART_DIR}/base-rootfs.ext4"
truncate -s 3000M "${IMG}"
mkfs.ext4 -d "${ROOTFS_DIR}" -F "${IMG}" >/dev/null
rm -rf "${ROOTFS_DIR}"

echo "==> Built ${IMG} ($(du -h "${IMG}" | awk '{print $1}'))"

# ---------------- ETAPA 7 ARTIFACTS: blender.sqsh & base-no-blender.ext4 ----------------
if [[ ! -f "${ART_DIR}/blender.sqsh" ]]; then
  echo "==> Downloading portable Blender 3.6.5 for SquashFS packaging..."
  BLENDER_TAR="/tmp/blender-3.6.5-linux-x64.tar.xz"
  curl -fsSL -o "${BLENDER_TAR}" "https://download.blender.org/release/Blender3.6/blender-3.6.5-linux-x64.tar.xz"
  BLENDER_EXT="/tmp/blender_pkg"
  rm -rf "${BLENDER_EXT}" && mkdir -p "${BLENDER_EXT}"
  tar -xJf "${BLENDER_TAR}" -C "${BLENDER_EXT}" --strip-components=1
  rm -f "${BLENDER_TAR}"
  RAW_BLENDER_BYTES="$(du -sb "${BLENDER_EXT}" | awk '{print $1}')"
  mksquashfs "${BLENDER_EXT}" "${ART_DIR}/blender.sqsh" -comp zstd -noappend >/dev/null
  SQSH_BLENDER_BYTES="$(du -sb "${ART_DIR}/blender.sqsh" | awk '{print $1}')"
  # Sparse-pad to 1024M so Firecracker PATCH /drives/app_blender matches empty_app.img capacity
  truncate -s 1024M "${ART_DIR}/blender.sqsh"
  rm -rf "${BLENDER_EXT}"
  cat > "${ART_DIR}/blender_meta.json" <<EOF
{"raw_bytes": ${RAW_BLENDER_BYTES}, "sqsh_bytes": ${SQSH_BLENDER_BYTES}}
EOF
  echo "==> Built blender.sqsh: raw=${RAW_BLENDER_BYTES} bytes -> sqsh=${SQSH_BLENDER_BYTES} bytes"
fi

if [[ ! -f "${ART_DIR}/base-no-blender.ext4" ]]; then
  echo "==> Building clean base-no-blender.ext4 (Chromium + Xvfb + Playwright, NO Blender)..."
  BUILD_CTX2="$(mktemp -d)"
  cat > "${BUILD_CTX2}/Dockerfile" <<'EOF'
FROM debian:bookworm-slim
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 \
    python3-pip \
    curl \
    iproute2 \
    zstd \
    xvfb \
    chromium \
    ca-certificates \
    procps \
    util-linux \
    libatomic1 \
    libgl1 \
    libxxf86vm1 \
    libsm6 \
    libice6 \
    && pip install --no-cache-dir --break-system-packages playwright \
    && rm -rf /var/lib/apt/lists/*
RUN mkdir -p /mnt/user /opt/apps/blender /tmp /run /dev/shm \
    && chmod 1777 /tmp /dev/shm
EOF
  docker build -t fc-exp-noblender:latest "${BUILD_CTX2}"
  CID2="$(docker create fc-exp-noblender:latest)"
  ROOTFS_DIR2="$(mktemp -d)"
  docker export "${CID2}" | tar -xf - -C "${ROOTFS_DIR2}"
  docker rm "${CID2}" >/dev/null
  rm -rf "${BUILD_CTX2}"

  cp "${ROOT_DIR}/scripts/guest_agent.py" "${ROOTFS_DIR2}/opt/guest_agent.py"
  cp "${ROOT_DIR}/scripts/render_test.py" "${ROOTFS_DIR2}/opt/render_test.py"
  chmod +x "${ROOTFS_DIR2}/opt/guest_agent.py"

  cat > "${ROOTFS_DIR2}/usr/local/bin/blender" <<'EOF'
#!/bin/sh
if [ ! -x /opt/apps/blender/blender ]; then
  T0=$(date +%s%3N)
  curl -fsS -X POST "http://172.16.0.1:8080/hotmount?app=blender" >/dev/null
  mkdir -p /opt/apps/blender
  mount -t squashfs -o ro /dev/vdc /opt/apps/blender
  T1=$(date +%s%3N)
  echo $((T1 - T0)) > /tmp/hotmount_ms
fi
exec /opt/apps/blender/blender "$@"
EOF
  chmod +x "${ROOTFS_DIR2}/usr/local/bin/blender"

  rm -f "${ROOTFS_DIR2}/sbin/init"
  cat > "${ROOTFS_DIR2}/sbin/init" <<'EOF'
#!/bin/sh
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export HOME=/tmp/home
export TMPDIR=/tmp
export XDG_CONFIG_HOME=/tmp/xdg-config
export XDG_CACHE_HOME=/tmp/xdg-cache

mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
mkdir -p /dev/pts /dev/shm /tmp /run
mount -t devpts devpts /dev/pts
mount -t tmpfs -o size=512m tmpfs /tmp
mount -t tmpfs -o size=256m tmpfs /dev/shm
mount -t tmpfs tmpfs /run
mkdir -p /tmp/home /tmp/xdg-config /tmp/xdg-cache

ip link set lo up
ip addr add 172.16.0.2/24 dev eth0
ip link set eth0 up
ip route add default via 172.16.0.1

mkdir -p /mnt/user /opt/apps/blender
mount /dev/vdb /mnt/user

exec python3 /opt/guest_agent.py
EOF
  chmod +x "${ROOTFS_DIR2}/sbin/init"

  IMG2="${ART_DIR}/base-no-blender.ext4"
  truncate -s 2500M "${IMG2}"
  mkfs.ext4 -d "${ROOTFS_DIR2}" -F "${IMG2}" >/dev/null
  rm -rf "${ROOTFS_DIR2}"
  echo "==> Built ${IMG2} ($(du -h "${IMG2}" | awk '{print $1}'))"
fi
