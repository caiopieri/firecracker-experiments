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
    python3-websocket \
    curl \
    iproute2 \
    zstd \
    xvfb \
    chromium \
    blender \
    ca-certificates \
    procps \
    util-linux \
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

PHASE="active"
for arg in $(cat /proc/cmdline); do
  case "$arg" in
    experiment_phase=*)
      PHASE="${arg#experiment_phase=}"
      ;;
  esac
done

echo "==> Guest init starting phase=${PHASE}"
python3 /opt/guest_agent.py "${PHASE}"
RC=$?

sync
umount /mnt/user || true
sync
echo "==> Guest init finished phase=${PHASE} rc=${RC}"
echo o > /proc/sysrq-trigger || reboot -f
EOF
chmod +x "${ROOTFS_DIR}/sbin/init"

# Create 3000M sparse ext4 image
IMG="${ART_DIR}/base-rootfs.ext4"
truncate -s 3000M "${IMG}"
mkfs.ext4 -d "${ROOTFS_DIR}" -F "${IMG}" >/dev/null
rm -rf "${ROOTFS_DIR}"

echo "==> Built ${IMG} ($(du -h "${IMG}" | awk '{print $1}'))"
