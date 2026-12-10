#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ART_DIR="${ROOT_DIR}/artifacts"
mkdir -p "${ART_DIR}"

ARCH="$(uname -m)"
RELEASE_URL="https://github.com/firecracker-microvm/firecracker/releases"
LATEST_TAG="$(basename "$(curl -fsSLI -o /dev/null -w '%{url_effective}' "${RELEASE_URL}/latest")")"
echo "==> Firecracker tag: ${LATEST_TAG}"

if [[ ! -x "${ART_DIR}/firecracker" || ! -x "${ART_DIR}/jailer" ]]; then
  FC_TGZ="firecracker-${LATEST_TAG}-${ARCH}.tgz"
  curl -fsSL -o "/tmp/${FC_TGZ}" "${RELEASE_URL}/download/${LATEST_TAG}/${FC_TGZ}"
  tar -xzf "/tmp/${FC_TGZ}" -C /tmp
  cp "/tmp/release-${LATEST_TAG}-${ARCH}/firecracker-${LATEST_TAG}-${ARCH}" "${ART_DIR}/firecracker"
  cp "/tmp/release-${LATEST_TAG}-${ARCH}/jailer-${LATEST_TAG}-${ARCH}" "${ART_DIR}/jailer"
  chmod +x "${ART_DIR}/firecracker" "${ART_DIR}/jailer"
  rm -rf "/tmp/${FC_TGZ}" "/tmp/release-${LATEST_TAG}-${ARCH}"
fi

if [[ ! -f "${ART_DIR}/vmlinux" ]]; then
  S3_URL="https://s3.amazonaws.com/spec.ccfc.min"
  LATEST_CI_PREFIX="$(curl -fsSL "${S3_URL}?list-type=2&prefix=firecracker-ci/&delimiter=/" \
    | grep -oP "(?<=<Prefix>)(firecracker-ci/v[0-9]+\.[0-9]+/)(?=</Prefix>)" \
    | sort -V | tail -n 1)"
  KERNEL_KEY="$(curl -fsSL "${S3_URL}?list-type=2&prefix=${LATEST_CI_PREFIX}${ARCH}/vmlinux-" \
    | grep -oP "(?<=<Key>)(${LATEST_CI_PREFIX}${ARCH}/vmlinux-[0-9]+\.[0-9]+\.[0-9]{1,3})(?=</Key>)" \
    | sort -V | tail -n 1)"
  echo "==> Downloading baseline CI kernel: ${KERNEL_KEY}"
  curl -fsSL -o "${ART_DIR}/vmlinux" "${S3_URL}/${KERNEL_KEY}"
fi

# ---------------- 1. STATIC RUST PID 1 + ULTRA-BASE SQUASHFS (LZ4) ----------------
echo "==> Building static musl Rust guest-init..."
rustup target add x86_64-unknown-linux-musl >/dev/null 2>&1 || true
cargo build --release --target x86_64-unknown-linux-musl --manifest-path "${ROOT_DIR}/guest-init/Cargo.toml"
GUEST_INIT_BIN="${ROOT_DIR}/guest-init/target/x86_64-unknown-linux-musl/release/guest-init"
ldd "${GUEST_INIT_BIN}" 2>&1 || true
GUEST_INIT_BYTES="$(du -sb "${GUEST_INIT_BIN}" | awk '{print $1}')"

ULTRA_DIR="$(mktemp -d)"
mkdir -p "${ULTRA_DIR}"/{bin,sbin,proc,sys,dev,dev/pts,dev/shm,tmp,run,var/run/postgresql,etc,mnt/user,usr/share/postgresql/15,usr/share/zoneinfo,usr/lib/postgresql/15/lib,opt/apps/blender,opt/apps/chromium_ro,opt/apps/chromium_env,opt/apps/obscura,opt/apps/sculta,opt/apps/postgres}
chmod -R a+rX "${ULTRA_DIR}"
touch "${ULTRA_DIR}/bin/sh" && chmod 0000 "${ULTRA_DIR}/bin/sh"
chmod 1777 "${ULTRA_DIR}/tmp" "${ULTRA_DIR}/dev/shm" "${ULTRA_DIR}/var/run/postgresql"
cp "${GUEST_INIT_BIN}" "${ULTRA_DIR}/sbin/init"
chmod +x "${ULTRA_DIR}/sbin/init"
printf "127.0.0.1 localhost\n" > "${ULTRA_DIR}/etc/hosts"
printf "nameserver 127.0.0.1\n" > "${ULTRA_DIR}/etc/resolv.conf"
printf "root:x:0:0:root:/root:/bin/sh\npostgres:x:101:101:postgres:/mnt/user:/bin/sh\n" > "${ULTRA_DIR}/etc/passwd"
printf "root:x:0:\npostgres:x:101:\n" > "${ULTRA_DIR}/etc/group"

rm -f "${ART_DIR}/ultra-base.sqsh"
mksquashfs "${ULTRA_DIR}" "${ART_DIR}/ultra-base.sqsh" -comp lz4 -noappend >/dev/null
rm -rf "${ULTRA_DIR}"
ULTRA_BASE_BYTES="$(du -sb "${ART_DIR}/ultra-base.sqsh" | awk '{print $1}')"
echo "==> Built ultra-base.sqsh (LZ4): guest-init=${GUEST_INIT_BYTES} B, sqsh=${ULTRA_BASE_BYTES} B"

# ---------------- 2. SELF-CONTAINED BLENDER SQUASHFS (WITH GLIBC FOR MUSL/SCRATCH) ----------------
if [[ ! -f "${ART_DIR}/blender-ultra.sqsh" || ! -f "${ART_DIR}/blender-ultra.sqsh.bytes" ]]; then
  echo "==> Building blender-ultra.sqsh (with bundled glibc + .so libs, verified in alpine:3.20)..."
  BCTX="$(mktemp -d)"
  cat > "${BCTX}/Dockerfile" <<'EOF'
FROM debian:bookworm-slim
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl xz-utils python3 \
    libx11-6 libxext6 libxi6 libxxf86vm1 libxfixes3 libxrender1 \
    libsm6 libice6 libxkbcommon0 libgl1 libglu1-mesa libgomp1 libstdc++6 libgcc-s1 zlib1g \
    && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL -o /tmp/blender.tar.xz "https://download.blender.org/release/Blender3.6/blender-3.6.5-linux-x64.tar.xz" \
    && mkdir -p /opt/blender_pkg/lib /opt/blender_pkg/glibc \
    && tar -xJf /tmp/blender.tar.xz -C /opt/blender_pkg --strip-components=1 \
    && rm -f /tmp/blender.tar.xz \
    && mv /opt/blender_pkg/blender /opt/blender_pkg/blender.bin
EOF
  cat > "${BCTX}/collect.py" <<'PYEOF'
import os, re, shutil, subprocess

PKG = "/opt/blender_pkg"
LIB = os.path.join(PKG, "lib")
GLIBC = os.path.join(PKG, "glibc")
GLIBC_PREFIXES = ("libc.so.", "libm.so.", "libdl.so.", "libpthread.so.", "librt.so.", "libresolv.so.", "ld-linux")

def scan(target):
    env = os.environ.copy()
    env["LD_LIBRARY_PATH"] = f"{LIB}:{env.get('LD_LIBRARY_PATH','')}"
    out = subprocess.check_output(["ldd", target], env=env, text=True, stderr=subprocess.STDOUT)
    copied = 0
    for ln in out.splitlines():
        m = re.search(r"=>\s+(\S+)\s+\(0x", ln)
        if not m:
            continue
        src = m.group(1)
        if src.startswith(PKG) or not os.path.exists(src):
            continue
        soname = ln.strip().split()[0]
        if any(soname.startswith(p) for p in GLIBC_PREFIXES) or soname.startswith("linux-vdso"):
            continue
        dst = os.path.join(LIB, soname)
        if not os.path.exists(dst):
            shutil.copy2(os.path.realpath(src), dst)
            copied += 1
    return copied

for _ in range(4):
    targets = [os.path.join(PKG, "blender.bin")] + [
        os.path.join(LIB, f) for f in os.listdir(LIB) if ".so" in f and os.path.isfile(os.path.join(LIB, f))
    ]
    if sum(scan(t) for t in targets) == 0:
        break

for fname in ("ld-linux-x86-64.so.2", "libc.so.6", "libm.so.6", "libdl.so.2", "libpthread.so.0", "librt.so.1", "libresolv.so.2"):
    for d in ("/lib64", "/lib/x86_64-linux-gnu", "/usr/lib/x86_64-linux-gnu"):
        cand = os.path.join(d, fname)
        if os.path.exists(cand):
            shutil.copy2(os.path.realpath(cand), os.path.join(GLIBC, fname))
            break
PYEOF
  cat >> "${BCTX}/Dockerfile" <<'EOF'
COPY collect.py /tmp/collect.py
RUN python3 /tmp/collect.py && rm -f /tmp/collect.py
RUN printf '#!/bin/sh\nHERE="$(cd "$(dirname "$0")" && pwd)"\nexec "${HERE}/glibc/ld-linux-x86-64.so.2" --library-path "${HERE}/lib:${HERE}/glibc" "${HERE}/blender.bin" "$@"\n' > /opt/blender_pkg/blender \
    && chmod +x /opt/blender_pkg/blender
EOF
  docker build -t fc-ultra-blender:latest "${BCTX}"
  rm -rf "${BCTX}"
  CID_BU="$(docker create fc-ultra-blender:latest)"
  BEXT="/tmp/blender_ultra_ext"
  rm -rf "${BEXT}"
  docker cp "${CID_BU}:/opt/blender_pkg" "${BEXT}"
  docker rm "${CID_BU}" >/dev/null

  echo "==> Smoke-testing blender-ultra inside pure musl alpine:3.20..."
  docker run --rm -v "${BEXT}:/opt/apps/blender:ro" alpine:3.20 /opt/apps/blender/blender --background --version

  BLENDER_RAW_BYTES="$(du -sb "${BEXT}" | awk '{print $1}')"
  rm -f "${ART_DIR}/blender-ultra.sqsh"
  mksquashfs "${BEXT}" "${ART_DIR}/blender-ultra.sqsh" -comp zstd -noappend >/dev/null
  BLENDER_SQSH_BYTES="$(du -sb "${ART_DIR}/blender-ultra.sqsh" | awk '{print $1}')"
  printf "%s\n" "${BLENDER_RAW_BYTES}" > "${ART_DIR}/blender-ultra.sqsh.raw"
  printf "%s\n" "${BLENDER_SQSH_BYTES}" > "${ART_DIR}/blender-ultra.sqsh.bytes"
  truncate -s 1024M "${ART_DIR}/blender-ultra.sqsh"
  rm -rf "${BEXT}"
fi
BLENDER_RAW_BYTES="$(cat "${ART_DIR}/blender-ultra.sqsh.raw")"
BLENDER_SQSH_BYTES="$(cat "${ART_DIR}/blender-ultra.sqsh.bytes")"

# ---------------- 3. STRIPPED CHROMIUM SQUASHFS (OPTION B ON-DEMAND) ----------------
if [[ ! -f "${ART_DIR}/chromium.sqsh" || ! -f "${ART_DIR}/chromium.sqsh.bytes" ]]; then
  echo "==> Building stripped chromium.sqsh (on-demand browser module)..."
  CCTX="$(mktemp -d)"
  cat > "${CCTX}/Dockerfile" <<'EOF'
FROM debian:bookworm-slim
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    chromium ca-certificates fonts-dejavu-core libatomic1 \
    && rm -rf /usr/share/doc/* /usr/share/man/* /usr/share/locale/* \
              /var/cache/* /usr/share/info/* /var/lib/apt/lists/* \
    && mkdir -p /mnt/user /tmp /dev/shm /proc \
    && chmod 1777 /tmp /dev/shm
EOF
  docker build -t fc-ultra-chromium:latest "${CCTX}"
  rm -rf "${CCTX}"
  CID_CU="$(docker create fc-ultra-chromium:latest)"
  CEXT="/tmp/chromium_ext"
  rm -rf "${CEXT}" && mkdir -p "${CEXT}"
  docker export "${CID_CU}" | tar -xf - -C "${CEXT}"
  docker rm "${CID_CU}" >/dev/null
  CHROMIUM_RAW_BYTES="$(du -sb "${CEXT}" | awk '{print $1}')"
  rm -f "${ART_DIR}/chromium.sqsh"
  mksquashfs "${CEXT}" "${ART_DIR}/chromium.sqsh" -comp zstd -noappend >/dev/null
  CHROMIUM_SQSH_BYTES="$(du -sb "${ART_DIR}/chromium.sqsh" | awk '{print $1}')"
  printf "%s\n" "${CHROMIUM_RAW_BYTES}" > "${ART_DIR}/chromium.sqsh.raw"
  printf "%s\n" "${CHROMIUM_SQSH_BYTES}" > "${ART_DIR}/chromium.sqsh.bytes"
  truncate -s 1024M "${ART_DIR}/chromium.sqsh"
  rm -rf "${CEXT}"
fi
CHROMIUM_RAW_BYTES="$(cat "${ART_DIR}/chromium.sqsh.raw")"
CHROMIUM_SQSH_BYTES="$(cat "${ART_DIR}/chromium.sqsh.bytes")"

# ---------------- 4. OBSCURA RUST HEADLESS BROWSER (OPTION A ON-DEMAND) ----------------
if [[ ! -f "${ART_DIR}/obscura.sqsh" || ! -f "${ART_DIR}/obscura.sqsh.bytes" ]]; then
  echo "==> Building self-contained obscura.sqsh (Obscura v0.2.8 Rust + V8, verified in alpine:3.20)..."
  OCTX="$(mktemp -d)"
  cat > "${OCTX}/Dockerfile" <<'EOF'
FROM debian:bookworm-slim
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL -o /tmp/obscura.tar.gz "https://github.com/h4ckf0r0day/obscura/releases/download/v0.2.8/obscura-x86_64-linux.tar.gz" \
    && mkdir -p /opt/obscura_pkg/lib /tmp/obx \
    && tar -xzf /tmp/obscura.tar.gz -C /tmp/obx \
    && mv /tmp/obx/obscura /opt/obscura_pkg/obscura.bin \
    && chmod +x /opt/obscura_pkg/obscura.bin \
    && rm -rf /tmp/obscura.tar.gz /tmp/obx \
    && for f in ld-linux-x86-64.so.2 libc.so.6 libm.so.6 libgcc_s.so.1; do \
         for d in /lib64 /lib/x86_64-linux-gnu /usr/lib/x86_64-linux-gnu; do \
           if [ -e "$d/$f" ]; then cp -L "$d/$f" "/opt/obscura_pkg/lib/$f"; break; fi; \
         done; \
       done \
    && printf '#!/bin/sh\nHERE="$(cd "$(dirname "$0")" && pwd)"\nexec "${HERE}/lib/ld-linux-x86-64.so.2" --library-path "${HERE}/lib" "${HERE}/obscura.bin" "$@"\n' > /opt/obscura_pkg/obscura \
    && chmod +x /opt/obscura_pkg/obscura
EOF
  docker build -t fc-ultra-obscura:latest "${OCTX}"
  rm -rf "${OCTX}"
  CID_OU="$(docker create fc-ultra-obscura:latest)"
  OEXT="/tmp/obscura_ext"
  rm -rf "${OEXT}"
  docker cp "${CID_OU}:/opt/obscura_pkg" "${OEXT}"
  docker rm "${CID_OU}" >/dev/null

  echo "==> Smoke-testing obscura inside pure musl alpine:3.20..."
  docker run --rm -v "${OEXT}:/opt/apps/obscura:ro" alpine:3.20 /opt/apps/obscura/obscura --version

  OBSCURA_RAW_BYTES="$(du -sb "${OEXT}" | awk '{print $1}')"
  rm -f "${ART_DIR}/obscura.sqsh"
  mksquashfs "${OEXT}" "${ART_DIR}/obscura.sqsh" -comp zstd -noappend >/dev/null
  OBSCURA_SQSH_BYTES="$(du -sb "${ART_DIR}/obscura.sqsh" | awk '{print $1}')"
  printf "%s\n" "${OBSCURA_RAW_BYTES}" > "${ART_DIR}/obscura.sqsh.raw"
  printf "%s\n" "${OBSCURA_SQSH_BYTES}" > "${ART_DIR}/obscura.sqsh.bytes"
  truncate -s 1024M "${ART_DIR}/obscura.sqsh"
  rm -rf "${OEXT}"
fi
OBSCURA_RAW_BYTES="$(cat "${ART_DIR}/obscura.sqsh.raw")"
OBSCURA_SQSH_BYTES="$(cat "${ART_DIR}/obscura.sqsh.bytes")"

# ---------------- 4b. SCULTA (FORMA) STATIC RUST 3D ENGINE (ON-DEMAND) ----------------
if [[ ! -f "${ART_DIR}/sculta.sqsh" || ! -f "${ART_DIR}/sculta.sqsh.bytes" ]]; then
  echo "==> Building static musl sculta.sqsh (wrong-nebula/sculta v0.4.6, verified in alpine:3.20)..."
  SEXT="/tmp/sculta_ext"
  rm -rf "${SEXT}" && mkdir -p "${SEXT}"
  curl -fsSL -o /tmp/forma-musl.tar.gz "https://github.com/wrong-nebula/sculta/releases/download/v0.4.6/forma-linux-x86_64-musl.tar.gz"
  tar -xzf /tmp/forma-musl.tar.gz -C "${SEXT}"
  rm -f /tmp/forma-musl.tar.gz
  chmod +x "${SEXT}/forma"
  ldd "${SEXT}/forma" 2>&1 || true

  echo "==> Smoke-testing forma (sculta) inside pure musl alpine:3.20..."
  docker run --rm -v "${SEXT}:/opt/apps/sculta:ro" alpine:3.20 /opt/apps/sculta/forma --version

  SCULTA_RAW_BYTES="$(du -sb "${SEXT}" | awk '{print $1}')"
  rm -f "${ART_DIR}/sculta.sqsh"
  mksquashfs "${SEXT}" "${ART_DIR}/sculta.sqsh" -comp zstd -noappend >/dev/null
  SCULTA_SQSH_BYTES="$(du -sb "${ART_DIR}/sculta.sqsh" | awk '{print $1}')"
  printf "%s\n" "${SCULTA_RAW_BYTES}" > "${ART_DIR}/sculta.sqsh.raw"
  printf "%s\n" "${SCULTA_SQSH_BYTES}" > "${ART_DIR}/sculta.sqsh.bytes"
  truncate -s 1024M "${ART_DIR}/sculta.sqsh"
  rm -rf "${SEXT}"
fi
SCULTA_RAW_BYTES="$(cat "${ART_DIR}/sculta.sqsh.raw")"
SCULTA_SQSH_BYTES="$(cat "${ART_DIR}/sculta.sqsh.bytes")"

# ---------------- 4c. SELF-CONTAINED POSTGRES 15 + SQLITE3 SQUASHFS (ON-DEMAND) ----------------
if [[ ! -f "${ART_DIR}/postgres.sqsh" || ! -f "${ART_DIR}/postgres.sqsh.bytes" ]]; then
  echo "==> Building self-contained postgres.sqsh (PostgreSQL 15 + sqlite3, verified in alpine:3.20)..."
  PCTX="$(mktemp -d)"
  cat > "${PCTX}/Dockerfile" <<'EOF'
FROM debian:bookworm-slim
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    postgresql-15 postgresql-client-15 sqlite3 python3 patchelf busybox-static \
    && rm -rf /var/lib/apt/lists/*
EOF
  cat > "${PCTX}/collect_pg.py" <<'PYEOF'
import os, re, shutil, subprocess

PKG = "/opt/pg_pkg"
BIN = os.path.join(PKG, "bin")
LIB = os.path.join(PKG, "lib")
GLIBC = os.path.join(PKG, "glibc")
SHARE = os.path.join(PKG, "share")
PG_LIB = os.path.join(PKG, "pglib")
os.makedirs(BIN, exist_ok=True)
os.makedirs(LIB, exist_ok=True)
os.makedirs(GLIBC, exist_ok=True)

shutil.copytree("/usr/share/postgresql/15", SHARE, dirs_exist_ok=True)
shutil.copytree("/usr/lib/postgresql/15/lib", PG_LIB, dirs_exist_ok=True)
shutil.copytree("/usr/lib/postgresql/15/lib", LIB, dirs_exist_ok=True)
if os.path.exists("/usr/share/zoneinfo"):
    shutil.copytree("/usr/share/zoneinfo", os.path.join(PKG, "zoneinfo"), dirs_exist_ok=True)
else:
    os.makedirs(os.path.join(PKG, "zoneinfo"), exist_ok=True)
shutil.copy2("/bin/busybox", os.path.join(BIN, "sh"))
os.chmod(os.path.join(BIN, "sh"), 0o755)

bins = {
    "postgres": "/usr/lib/postgresql/15/bin/postgres",
    "initdb": "/usr/lib/postgresql/15/bin/initdb",
    "pg_ctl": "/usr/lib/postgresql/15/bin/pg_ctl",
    "psql": "/usr/lib/postgresql/15/bin/psql",
    "sqlite3": "/usr/bin/sqlite3",
}
for name, src in bins.items():
    shutil.copy2(os.path.realpath(src), os.path.join(BIN, name))

GLIBC_PREFIXES = ("libc.so.", "libm.so.", "libdl.so.", "libpthread.so.", "librt.so.", "libresolv.so.", "ld-linux")

def scan(target):
    env = os.environ.copy()
    env["LD_LIBRARY_PATH"] = f"{LIB}:{env.get('LD_LIBRARY_PATH','')}"
    out = subprocess.check_output(["ldd", target], env=env, text=True, stderr=subprocess.STDOUT)
    copied = 0
    for ln in out.splitlines():
        m = re.search(r"=>\s+(\S+)\s+\(0x", ln)
        if not m:
            continue
        src = m.group(1)
        if src.startswith(PKG) or not os.path.exists(src):
            continue
        soname = ln.strip().split()[0]
        if any(soname.startswith(p) for p in GLIBC_PREFIXES) or soname.startswith("linux-vdso"):
            continue
        dst = os.path.join(LIB, soname)
        if not os.path.exists(dst):
            shutil.copy2(os.path.realpath(src), dst)
            copied += 1
    return copied

for _ in range(4):
    targets = [os.path.join(BIN, n) for n in bins] + [
        os.path.join(LIB, f) for f in os.listdir(LIB) if ".so" in f and os.path.isfile(os.path.join(LIB, f))
    ] + [
        os.path.join(PG_LIB, f) for f in os.listdir(PG_LIB) if f.endswith(".so")
    ]
    if sum(scan(t) for t in targets) == 0:
        break

for fname in ("ld-linux-x86-64.so.2", "libc.so.6", "libm.so.6", "libdl.so.2", "libpthread.so.0", "librt.so.1", "libresolv.so.2"):
    for d in ("/lib64", "/lib/x86_64-linux-gnu", "/usr/lib/x86_64-linux-gnu"):
        cand = os.path.join(d, fname)
        if os.path.exists(cand):
            shutil.copy2(os.path.realpath(cand), os.path.join(GLIBC, fname))
            break

for name in bins:
    p = os.path.join(BIN, name)
    subprocess.run([
        "patchelf", "--force-rpath",
        "--set-interpreter", "/opt/apps/postgres/glibc/ld-linux-x86-64.so.2",
        "--set-rpath", "/opt/apps/postgres/lib:/opt/apps/postgres/glibc",
        p,
    ], check=True)
    os.chmod(p, 0o755)

for folder in (LIB, PG_LIB):
    for f in os.listdir(folder):
        fp = os.path.join(folder, f)
        if os.path.isfile(fp) and ".so" in f:
            subprocess.run(["patchelf", "--force-rpath", "--set-rpath", "/opt/apps/postgres/lib:/opt/apps/postgres/glibc", fp], check=False)
PYEOF
  cat >> "${PCTX}/Dockerfile" <<'EOF'
COPY collect_pg.py /tmp/collect_pg.py
RUN python3 /tmp/collect_pg.py && rm -f /tmp/collect_pg.py
EOF
  docker build -t fc-ultra-postgres:latest "${PCTX}"
  rm -rf "${PCTX}"
  CID_PG="$(docker create fc-ultra-postgres:latest)"
  PEXT="/tmp/pg_ext"
  rm -rf "${PEXT}"
  docker cp "${CID_PG}:/opt/pg_pkg" "${PEXT}"
  docker rm "${CID_PG}" >/dev/null
  chmod -R a+rX "${PEXT}"
  chmod 0755 "${PEXT}"/bin/* "${PEXT}"/glibc/ld-linux-x86-64.so.2

  echo "==> Smoke-testing postgres & sqlite3 inside pure musl alpine:3.20..."
  docker run --rm -v "${PEXT}:/opt/apps/postgres:ro" alpine:3.20 /opt/apps/postgres/bin/postgres --version
  docker run --rm -v "${PEXT}:/opt/apps/postgres:ro" alpine:3.20 /opt/apps/postgres/bin/sqlite3 --version

  POSTGRES_RAW_BYTES="$(du -sb "${PEXT}" | awk '{print $1}')"
  rm -f "${ART_DIR}/postgres.sqsh"
  mksquashfs "${PEXT}" "${ART_DIR}/postgres.sqsh" -comp zstd -noappend >/dev/null
  POSTGRES_SQSH_BYTES="$(du -sb "${ART_DIR}/postgres.sqsh" | awk '{print $1}')"
  printf "%s\n" "${POSTGRES_RAW_BYTES}" > "${ART_DIR}/postgres.sqsh.raw"
  printf "%s\n" "${POSTGRES_SQSH_BYTES}" > "${ART_DIR}/postgres.sqsh.bytes"
  truncate -s 1024M "${ART_DIR}/postgres.sqsh"
  rm -rf "${PEXT}"
fi
POSTGRES_RAW_BYTES="$(cat "${ART_DIR}/postgres.sqsh.raw")"
POSTGRES_SQSH_BYTES="$(cat "${ART_DIR}/postgres.sqsh.bytes")"

# ---------------- 5. COMPILE SLIM LINUX 6.1.155 VMLINUX ----------------
if [[ ! -f "${ART_DIR}/vmlinux-slim" ]]; then
  echo "==> Compiling lean Linux 6.1.155 vmlinux-slim for Firecracker..."
  KVER="6.1.155"
  curl -fsSL -o "/tmp/linux-${KVER}.tar.xz" "https://cdn.kernel.org/pub/linux/kernel/v6.x/linux-${KVER}.tar.xz"
  rm -rf "/tmp/linux-${KVER}"
  tar -xJf "/tmp/linux-${KVER}.tar.xz" -C /tmp
  rm -f "/tmp/linux-${KVER}.tar.xz"

  KSRC="/tmp/linux-${KVER}"
  curl -fsSL -o "${KSRC}/.config" "https://raw.githubusercontent.com/firecracker-microvm/firecracker/main/resources/guest_configs/microvm-kernel-ci-x86_64-6.1.config"

  pushd "${KSRC}" >/dev/null
  ./scripts/config \
    --disable ACPI \
    --disable PCI \
    --disable VIRTIO_PCI \
    --disable IPV6 \
    --disable NETFILTER \
    --disable BRIDGE \
    --disable VLAN_8021Q \
    --disable VXLAN \
    --disable WIREGUARD \
    --disable BPF_SYSCALL \
    --disable BPF_PRELOAD \
    --disable AUDIT \
    --disable KEXEC \
    --disable KEXEC_FILE \
    --disable SWAP \
    --disable ZSWAP \
    --disable FTRACE \
    --disable TRACING \
    --disable PERF_EVENTS \
    --disable KPROBES \
    --disable DEBUG_INFO \
    --disable DEBUG_INFO_DWARF_TOOLCHAIN_DEFAULT \
    --disable DEBUG_FS \
    --disable EXT4_DEBUG \
    --disable INPUT_KEYBOARD \
    --disable SERIO_I8042 \
    --disable SOUND \
    --disable USB_SUPPORT \
    --disable MODULES \
    --disable FUSE_FS \
    --disable NFS_FS \
    --disable 9P_FS \
    --disable CIFS \
    --disable SECURITY_SELINUX \
    --disable SECURITY_APPARMOR \
    --disable KALLSYMS_ALL \
    --enable X86_MPPARSE \
    --enable VIRTIO_MMIO \
    --enable VIRTIO_MMIO_CMDLINE_DEVICES \
    --enable VIRTIO_BLK \
    --enable VIRTIO_NET \
    --enable VIRTIO_BALLOON \
    --enable VSOCKETS \
    --enable VIRTIO_VSOCKETS \
    --enable EXT4_FS \
    --enable SQUASHFS \
    --enable SQUASHFS_LZ4 \
    --enable SQUASHFS_ZSTD \
    --enable OVERLAY_FS \
    --enable TMPFS \
    --enable DEVTMPFS \
    --enable DEVTMPFS_MOUNT \
    --enable SERIAL_8250 \
    --enable SERIAL_8250_CONSOLE \
    --enable INET \
    --enable UNIX \
    --enable BINFMT_ELF \
    --enable BINFMT_SCRIPT \
    --enable DEBUG_INFO_NONE \
    --enable KVM_GUEST \
    --enable USERFAULTFD

  make olddefconfig >/dev/null
  make -j"$(nproc)" vmlinux
  cp vmlinux "${ART_DIR}/vmlinux-slim"
  popd >/dev/null
  rm -rf "${KSRC}"
fi

# ---------------- 6. COMPILE RUST HOST ORCHESTRATOR (host-orch) ----------------
echo "==> Compiling Rust host-orch..."
cargo build --release --manifest-path "${ROOT_DIR}/host-orch/Cargo.toml"
cp "${ROOT_DIR}/host-orch/target/release/host-orch" "${ART_DIR}/host-orch"
chmod +x "${ART_DIR}/host-orch"

VMLINUX_CI_BYTES="$(du -sb "${ART_DIR}/vmlinux" | awk '{print $1}')"
VMLINUX_SLIM_BYTES="$(du -sb "${ART_DIR}/vmlinux-slim" | awk '{print $1}')"
HOST_ORCH_BYTES="$(du -sb "${ART_DIR}/host-orch" | awk '{print $1}')"

cat > "${ART_DIR}/ultra_meta.json" <<EOF
{
  "guest_init_bytes": ${GUEST_INIT_BYTES},
  "ultra_base_sqsh_bytes": ${ULTRA_BASE_BYTES},
  "blender_raw_bytes": ${BLENDER_RAW_BYTES},
  "blender_sqsh_bytes": ${BLENDER_SQSH_BYTES},
  "chromium_raw_bytes": ${CHROMIUM_RAW_BYTES},
  "chromium_sqsh_bytes": ${CHROMIUM_SQSH_BYTES},
  "obscura_raw_bytes": ${OBSCURA_RAW_BYTES},
  "obscura_sqsh_bytes": ${OBSCURA_SQSH_BYTES},
  "sculta_raw_bytes": ${SCULTA_RAW_BYTES},
  "sculta_sqsh_bytes": ${SCULTA_SQSH_BYTES},
  "postgres_raw_bytes": ${POSTGRES_RAW_BYTES},
  "postgres_sqsh_bytes": ${POSTGRES_SQSH_BYTES},
  "vmlinux_ci_bytes": ${VMLINUX_CI_BYTES},
  "vmlinux_slim_bytes": ${VMLINUX_SLIM_BYTES},
  "host_orch_bytes": ${HOST_ORCH_BYTES}
}
EOF
cat "${ART_DIR}/ultra_meta.json"
