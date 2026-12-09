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

# ---------------- BASE ROOTFS (Chromium + Xvfb + Playwright + Blender) ----------------
if [[ ! -f "${ART_DIR}/base-rootfs.ext4" ]]; then
  echo "==> Building rootfs with Chromium, Xvfb, Playwright, Blender, Python3..."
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
mount -t tmpfs -o size=512m,mode=1777 tmpfs /dev/shm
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

  IMG="${ART_DIR}/base-rootfs.ext4"
  truncate -s 3000M "${IMG}"
  mkfs.ext4 -d "${ROOTFS_DIR}" -F "${IMG}" >/dev/null
  rm -rf "${ROOTFS_DIR}"
  echo "==> Built ${IMG} ($(du -h "${IMG}" | awk '{print $1}'))"
fi

# ---------------- MINIMAL CHROOT TARBALL (Etapa 8.1 verification) ----------------
if [[ ! -f "${ART_DIR}/minimal-chroot.tar" ]]; then
  echo "==> Exporting bare debian:bookworm-slim minimal chroot archive..."
  CID_MIN="$(docker create debian:bookworm-slim)"
  docker export "${CID_MIN}" -o "${ART_DIR}/minimal-chroot.tar"
  docker rm "${CID_MIN}" >/dev/null
  echo "==> Exported ${ART_DIR}/minimal-chroot.tar ($(du -h "${ART_DIR}/minimal-chroot.tar" | awk '{print $1}'))"
fi

# ---------------- ETAPA 7 & 8.1 ARTIFACT: SELF-CONTAINED blender.sqsh ----------------
if [[ ! -f "${ART_DIR}/blender.sqsh" ]]; then
  echo "==> Building self-contained Blender 3.6.5 SquashFS inside debian:bookworm-slim..."
  BLENDER_CTX="$(mktemp -d)"
  cat > "${BLENDER_CTX}/Dockerfile" <<'EOF'
FROM debian:bookworm-slim
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    xz-utils \
    python3 \
    libx11-6 \
    libxext6 \
    libxi6 \
    libxxf86vm1 \
    libxfixes3 \
    libxrender1 \
    libsm6 \
    libice6 \
    libxkbcommon0 \
    libgl1 \
    libglu1-mesa \
    libgomp1 \
    libstdc++6 \
    libgcc-s1 \
    zlib1g \
    && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL -o /tmp/blender.tar.xz "https://download.blender.org/release/Blender3.6/blender-3.6.5-linux-x64.tar.xz" \
    && mkdir -p /opt/blender_pkg \
    && tar -xJf /tmp/blender.tar.xz -C /opt/blender_pkg --strip-components=1 \
    && rm -f /tmp/blender.tar.xz \
    && mv /opt/blender_pkg/blender /opt/blender_pkg/blender.bin \
    && mkdir -p /opt/blender_pkg/lib
EOF
  cat > "${BLENDER_CTX}/collect_libs.py" <<'PYEOF'
import os
import re
import shutil
import subprocess

PKG_DIR = "/opt/blender_pkg"
LIB_DIR = os.path.join(PKG_DIR, "lib")
SKIP_PREFIXES = (
    "libc.so.",
    "libm.so.",
    "libdl.so.",
    "libpthread.so.",
    "librt.so.",
    "libresolv.so.",
    "ld-linux",
    "libnss_",
    "libanl.so.",
    "libutil.so.",
    "linux-vdso.so.",
)

def collect_from(target):
    env = os.environ.copy()
    env["LD_LIBRARY_PATH"] = f"{LIB_DIR}:{env.get('LD_LIBRARY_PATH', '')}"
    out = subprocess.check_output(["ldd", target], env=env, text=True, stderr=subprocess.STDOUT)
    copied = 0
    for line in out.splitlines():
        m = re.search(r"=>\s+(\S+)\s+\(0x", line)
        if not m:
            continue
        src = m.group(1)
        if src.startswith(PKG_DIR) or not os.path.exists(src):
            continue
        soname = line.strip().split()[0]
        if any(soname.startswith(p) for p in SKIP_PREFIXES):
            continue
        dst = os.path.join(LIB_DIR, soname)
        if not os.path.exists(dst):
            shutil.copy2(os.path.realpath(src), dst)
            copied += 1
    return copied

for _pass in range(4):
    targets = [os.path.join(PKG_DIR, "blender.bin")]
    for fn in os.listdir(LIB_DIR):
        p = os.path.join(LIB_DIR, fn)
        if os.path.isfile(p) and ".so" in fn:
            targets.append(p)
    total = sum(collect_from(t) for t in targets)
    print(f"ldd pass {_pass + 1}: copied {total} libraries")
    if total == 0:
        break
PYEOF
  cat >> "${BLENDER_CTX}/Dockerfile" <<'EOF'
COPY collect_libs.py /tmp/collect_libs.py
RUN python3 /tmp/collect_libs.py && rm -f /tmp/collect_libs.py
RUN printf '#!/bin/sh\nHERE="$(cd "$(dirname "$0")" && pwd)"\nexport LD_LIBRARY_PATH="${HERE}/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"\nexec "${HERE}/blender.bin" "$@"\n' > /opt/blender_pkg/blender \
    && chmod +x /opt/blender_pkg/blender
EOF

  docker build -t fc-exp-blender-builder:latest "${BLENDER_CTX}"
  rm -rf "${BLENDER_CTX}"
  CID_B="$(docker create fc-exp-blender-builder:latest)"
  BLENDER_EXT="/tmp/blender_pkg"
  rm -rf "${BLENDER_EXT}"
  docker cp "${CID_B}:/opt/blender_pkg" "${BLENDER_EXT}"
  docker rm "${CID_B}" >/dev/null

  echo "==> Smoke-testing self-contained Blender in bare debian:bookworm-slim container..."
  docker run --rm -v "${BLENDER_EXT}:/opt/apps/blender:ro" debian:bookworm-slim /opt/apps/blender/blender --background --version

  RAW_BLENDER_BYTES="$(du -sb "${BLENDER_EXT}" | awk '{print $1}')"
  BUNDLED_SO_COUNT="$(find "${BLENDER_EXT}/lib" -maxdepth 1 -name '*.so*' | wc -l)"
  mksquashfs "${BLENDER_EXT}" "${ART_DIR}/blender.sqsh" -comp zstd -noappend >/dev/null
  SQSH_BLENDER_BYTES="$(du -sb "${ART_DIR}/blender.sqsh" | awk '{print $1}')"
  # Sparse-pad to 1024M so Firecracker PATCH /drives/app_blender matches empty_app.img capacity
  truncate -s 1024M "${ART_DIR}/blender.sqsh"
  rm -rf "${BLENDER_EXT}"
  cat > "${ART_DIR}/blender_meta.json" <<EOF
{"raw_bytes": ${RAW_BLENDER_BYTES}, "sqsh_bytes": ${SQSH_BLENDER_BYTES}, "bundled_so_count": ${BUNDLED_SO_COUNT}}
EOF
  echo "==> Built blender.sqsh: raw=${RAW_BLENDER_BYTES} bytes, sqsh=${SQSH_BLENDER_BYTES} bytes, bundled_so=${BUNDLED_SO_COUNT}"
fi

# ---------------- CLEAN BASE-NO-BLENDER ROOTFS (Etapas 7, 8 & 9) ----------------
if [[ ! -f "${ART_DIR}/base-no-blender.ext4" ]]; then
  echo "==> Building clean base-no-blender.ext4 (Chromium + Xvfb + Playwright, ZERO Blender binaries or GL/X11 Blender deps)..."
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
  cp "${ROOT_DIR}/scripts/mt_tenant.py" "${ROOTFS_DIR2}/opt/mt_tenant.py"
  chmod +x "${ROOTFS_DIR2}/opt/guest_agent.py" "${ROOTFS_DIR2}/opt/mt_tenant.py"

  cat > "${ROOTFS_DIR2}/usr/local/bin/blender" <<'EOF'
#!/bin/sh
if [ ! -x /opt/apps/blender/blender ]; then
  T0=$(date +%s%3N)
  if [ -n "${MT_HOTMOUNT_URL:-}" ]; then
    curl -fsS -X POST "${MT_HOTMOUNT_URL}" >/dev/null
  else
    curl -fsS -X POST "http://172.16.0.1:8080/hotmount?app=blender" >/dev/null
    mkdir -p /opt/apps/blender
    mount -t squashfs -o ro /dev/vdc /opt/apps/blender
  fi
  T1=$(date +%s%3N)
  echo $((T1 - T0)) > /tmp/hotmount_ms
  python3 -c 'import json,os; p="/mnt/user/.sandbox_manifest.json"; d=json.load(open(p)) if os.path.exists(p) else {"mounted_apps":[]}; d["mounted_apps"]=sorted(set(d.get("mounted_apps",[])+["blender"])); json.dump(d,open(p,"w"))'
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
mount -t tmpfs -o size=512m,mode=1777 tmpfs /dev/shm
mount -t tmpfs tmpfs /run
mkdir -p /tmp/home /tmp/xdg-config /tmp/xdg-cache

ip link set lo up
ip addr add 172.16.0.2/24 dev eth0
ip link set eth0 up
ip route add default via 172.16.0.1

mkdir -p /mnt/user /opt/apps/blender
mount /dev/vdb /mnt/user

if [ -f /mnt/user/.sandbox_manifest.json ]; then
  if python3 -c 'import json,sys; d=json.load(open("/mnt/user/.sandbox_manifest.json")); sys.exit(0 if "blender" in d.get("mounted_apps",[]) else 1)' 2>/dev/null; then
    mount -t squashfs -o ro /dev/vdc /opt/apps/blender && echo "1" > /tmp/boot_premount
  fi
fi

exec python3 /opt/guest_agent.py
EOF
  chmod +x "${ROOTFS_DIR2}/sbin/init"

  IMG2="${ART_DIR}/base-no-blender.ext4"
  truncate -s 2500M "${IMG2}"
  mkfs.ext4 -d "${ROOTFS_DIR2}" -F "${IMG2}" >/dev/null
  rm -rf "${ROOTFS_DIR2}"
  echo "==> Built ${IMG2} ($(du -h "${IMG2}" | awk '{print $1}'))"
fi
