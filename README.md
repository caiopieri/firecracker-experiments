# Firecracker Elastic Agent Sandbox — Experimentos Completos (Etapas 1 a 12)

Repositório experimental que valida, **100% em execução real no GitHub Actions (`ubuntu-latest` com `/dev/kvm` habilitado)**, uma arquitetura completa de **Computador Elástico para Agentes de IA com Custo Zero no Ocioso**, evoluindo de uma VM Debian tradicional (`1,7 GB` ext4 + Python + Chromium + Blender) até um stack ultra-minimalista em **Rust estático (`musl`) + SquashFS + `virtio-vsock` + Kernel Slim + `Obscura` + `Sculta` + Orquestrador/Proxy `tokio` + `UFFD` + `fastcdc`**.

> **Execução de Referência (100% Verde):** [GitHub Actions Run #48362913742](https://github.com/caiopieri/firecracker-experiments/actions/runs/48362913742)  
> - Job `firecracker-poc` (Etapas 1–9): **PASS (`8m15s`)**  
> - Job `rust-optimizations-10-11` (Etapas 10–12): **PASS (`12m59s`)**  
> - Hardware do runner: `Linux runnervm5g69j 7.0.0-1020-azure #21-Ubuntu SMP PREEMPT x86_64`, `4 vCPUs`, `/dev/kvm` e `/dev/userfaultfd` nativos.

---

## Resumo Comparativo Geral: Evolução da Arquitetura

| Dimensão | Baseline Legado (Etapas 1–8: Debian + Python + CI Kernel + `eth0` + Chromium + Blender) | Stack Ultra-Minimalista Rust (Etapas 10–12: `musl` + SquashFS + Slim Kernel + `vsock` + Obscura + Sculta) | Ganho Real Medido |
| :--- | :--- | :--- | :--- |
| **Rootfs Base Read-Only** | `1718 MB` (`ext4`) | **`416.0 KB` (`0.41 MB`)** (`ultra-base.sqsh` LZ4) | **~4.190× menor** |
| **PID 1 + Agente Guest** | `/bin/sh` + `python3` + `iproute2` + `curl` | **`580.82 KB`** binário Rust estático (`guest-init`) | **`init_us = 3.44 ms`** |
| **Kernel `vmlinux`** | `42.23 MB` (CI padrão) | **`31.91 MB`** (`vmlinux-slim` sem ACPI/PCI/USB/Som/Ftrace) | **-24,4% no binário** |
| **Boot até 1º `PING`** | `1950.09 ms` (Debian+Python) / `988.97 ms` (CI verbose) | **`217.13 ms`** (`vmlinux-slim` + `quiet loglevel=0`) | **8,98× mais rápido** |
| **Wake-up c/ Manifesto de Apps** | `2358.49 ms` (Etapa 8.2) / `2240.87 ms` | **`233.25 ms`** (Etapa 10C) • **`16.38 ms`** (Pool Paused) • **`0.99 ms`** (Speculative) | **Até 2.380× menos espera pós-LLM** |
| **Browser do Agente** | Chromium `252.16 MB` sqsh (`512 MB /dev/shm`, `880.11 MB` RSS, `1836.58 ms` render) | **Obscura `v0.2.8`** `34.57 MB` sqsh (`0 MB /dev/shm`, **`28.54 MB`** RSS, **`203.73 ms`** render) | **9,0× mais rápido • 30,8× menos RAM** |
| **Engine 3D do Agente** | Blender `3.6.5` `343.48 MB` sqsh (`815.79 ms` só `--version`, `1673–5026 ms` render) | **Sculta `forma 0.4.6`** **`1.31 MB`** sqsh (**`32.64 ms`** cena+`.glb`+PNG 512px, **`2.08 MB`** RSS) | **262× menor • ~25×+ mais rápido** |
| **Proxy de Egresso (100 conc)** | Python `ThreadingHTTPServer`: `9.33 req/s`, `P99 = 14524.0 ms` | **Rust `tokio`**: **`18960.46 req/s`**, **`P99 = 12.81 ms`** | **2.032× throughput • 1.133× melhor P99** |
| **Sync de Hibernação (5% diff)** | `tar --zstd` full: `20.0 MB` (`38.67 ms`) | **`fastcdc + blake3` delta**: **`0.97 MB`** (`1265` chunks reusados) | **95,14% menos rede** |
| **Tokens de DOM p/ LLM** | HTML SaaS bruto: `274.356 B` (`~68.589` tokens) | **`host-orch compact-dom`**: **`21.879 B`** (`~5.470` tokens) em **`920 µs`** | **-92,03% tokens** |

---

## Detalhamento Etapa por Etapa (Etapas 1 a 12)

### Etapas 1 a 6 — Ciclo de Vida de 3 Estados no Firecracker KVM
**Arquivos:** [`scripts/build_rootfs.sh`](scripts/build_rootfs.sh), [`scripts/guest_agent.py`](scripts/guest_agent.py), [`scripts/run_experiment.py`](scripts/run_experiment.py)

**O que foi feito e como ajudou:**  
Validamos o ciclo completo **`Ativo → Warm Pause → Cold Hibernate → Wake-up em outro Sandbox`** dentro de microVMs **Firecracker v1.18.0** reais sobre `/dev/kvm`. A imagem base (`1718 MB` ext4 com Chromium + Xvfb + Playwright + Blender 3.6.5) foi montada em modo `read-only` e compartilhada entre microVMs, enquanto o estado mutável do agente ficou isolado em um disco `virtio-blk` separado montado em `/mnt/user`.

| Etapa | Métrica | Valor Medido (Run #48362913742) |
| :--- | :--- | :--- |
| **1. Base Compartilhada** | Imagem base `read-only` + disco extra Sandbox 1 | Base: `1718 MB` • Extra alocado: **`17 MB`** |
| **1. Boot VM 1** | Criação + boot da MicroVM 1 até agente pronto | **`1950.09 ms`** |
| **2. Estado Ativo (Chromium)** | `POST /login` (cookie) + clique autenticado (`Contador = 1`) + screenshot | **`2492.96 ms`** |
| **3. Burst CPU (Blender 1c → 4c)** | Render Cycles `640×480`: `cpu.max = 100000` vs `400000` ao vivo | `5026.34 ms` → **`1673.48 ms`** (**3,0× speedup**) |
| **4. Warm Pause / Resume** | `PATCH /vm Paused` • CPU em 5s • `PATCH /vm Resumed` + HTTP ping | Pause: **`457.65 µs`** • CPU 5s: **`0,0%`** (`usage_usec=0`) • Resume: **`1748.79 µs`** (`5.44 ms` HTTP) |
| **5. Cold Hibernate** | `/mnt/user` comprimido com `tar --zstd` (`/tmp/fake_r2`) + destruição da VM1 | `3.73 MB` → **`0.49 MB`** (**`7,6×`**) em **`1526.82 ms`** |
| **6. Wake-up (VM 2)** | Restauração + boot VM2 + clique sem relogar (`Contador = 2`) + SHA-256 | **`4833.2 ms`** • `SHA-256` de `render_burst.png`: **`True`** |

---

### Etapa 7 — Hot-Mount Sob Demanda (`SquashFS`) sem Fechar o Chromium
**O que foi feito e como ajudou:**  
Empacotamos o Blender e suas `128` bibliotecas `.so` em uma imagem `blender.sqsh` (`zstd`). A VM sobe **sem Blender instalado**, apenas com um stub de `675 bytes` em `/usr/local/bin/blender`. Na 1ª chamada, o stub solicita ao host um `PATCH /drives/app_blender` ao vivo e monta o SquashFS em `/opt/apps/blender` (`ro`) sem copiar binários e sem reiniciar o Chromium.

| Métrica | Valor Medido |
| :--- | :--- |
| **Imagem `blender.sqsh`** | `1226.96 MB` bruto → **`342.16 MB`** SquashFS (`zstd`, `128` `.so`) |
| **Tempo de Hot-Mount** | **`36.0 ms`** (`PATCH /drives/app_blender` no host: **`0.55 ms`**) |
| **Bytes copiados para `/mnt/user`** | **`0 bytes`** de binário (apenas `182.722 B` do PNG renderizado) |
| **PID principal do Chromium** | Intacto (`unchanged=True`, PID **`333`**) |
| **Hot-Mount + Render vs `apt-get`** | **`3066.86 ms`** (vs ~15–30s de `apt-get install blender`) |
| **RAM compartilhada (2 sandboxes, `smaps_rollup`)** | Sandbox A: `Shared_Clean=116.892 kB` (`Private_Dirty=74.916 kB`) • Sandbox B: `Shared_Clean=116.964 kB` (`Private_Dirty=82.188 kB`) |

---

### Etapa 8 — Hardening de Produção
**O que foi feito e como ajudou:**  
Validamos os requisitos críticos para rodar agentes em produção multi-tenant:

| Subetapa | Validação Executada | Resultado Medido |
| :--- | :--- | :--- |
| **8.1 Camada Autocontida** | Execução do `blender.sqsh` em `chroot debian:bookworm-slim` puro (sem `libGL`/`libX11` no rootfs) | `128` libs embutidas • `0` faltantes no `ldd` • `Blender 3.6.5` OK |
| **8.2 Manifesto `mounted_apps`** | `.sandbox_manifest.json` lido no boot da VM4 pré-montando `/opt/apps/blender` | Wake-up total: **`2358.49 ms`** (`boot_premount=True`, `hotmount_rpc_skipped=True`, `--version` em `966.1 ms`) |
| **8.3 Estabilidade `/dev/shm`** | `/dev/shm = 512 MB` com **5 abas pesadas** (`1920×1080` canvas + `32 MB`/aba) | **`0` crashes** (`tabs_ok=5`, RSS `1784.12 MB`, `/dev/shm` usado `0.0 MB`) |
| **8.4 Proxy Credenciais + SSRF + Billing** | Troca de `DUMMY_API_TOKEN` → chave real em voo + bloqueio IMDS/loopback + `cgroup v2` externo | Swap HTTP **`200 REAL_KEY_ACCEPTED`** (`secret_leaked=False`) • SSRF `403`/`403` • Direct bypass bloqueado • VM1 `15,84 s` CPU / `1148,45 MB`, VM4 `11,42 s` CPU / `1335,8 MB` |

---

### Etapa 9 — Simulação Multi-Tenant Realista (12 Sandboxes Simultâneos por 30s)
**Arquivos:** [`scripts/mt_tenant.py`](scripts/mt_tenant.py), [`scripts/run_multitenant.py`](scripts/run_multitenant.py)

**O que foi feito e como ajudou:**  
Subimos **12 sandboxes isolados simultâneos** (`OverlayFS + unshare + cgroups v2`) durante **`30.06 s`** divididos em 5 perfis (`A1–A5` Warm Pause, `B1–B3` Chromium+SQLite a cada 200ms, `C1–C2` Burst Blender on-demand em `t=5s`, `D1` Vizinho Barulhento com bomb de CPU+RAM+SSRF em `t=10s`, `E1` Cold Hibernate em `t=8s` → Wake-up em `t=20s`).

#### Uso Global & Isolamento de Vizinho Barulhento (D1)
| Métrica Global | Com CoW + Page Cache + Warm Pause | Sem Compartilhamento | Economia / Resultado |
| :--- | :--- | :--- | :--- |
| **RAM no Host (`t=30s`)** | **`3413.7 MB`** (PSS real) • Pico cgroups: `4156.53 MB` | `13868.4 MB` | **`10454.7 MB` economizados** |
| **Disco** | **`1417.96 MB`** (`1` base + `1` SquashFS + `0.8 MB` deltas) | `16580.89 MB` | **`15162.93 MB` economizados** |
| **Latência B1–B3 (`0–10s` antes vs `10–20s` durante D1)** | Antes D1: `P50=2.554 ms`, `P95=16.488 ms`, `P99=344.607 ms` | Durante D1: `P50=2.383 ms`, `P95=2.88 ms`, **`P99=4.79 ms`** | **Variação P99 `-98.61%`** (`453` reqs, `0` erros, D1 contido com `oom_kill=1`, `nr_throttled=146`, SSRF `403`) |

#### Tabela de Billing / Metering Externo (`cgroups v2` + Proxy)
| Cliente | Perfil | Tempo Real | vCPU-segundos | Pico RAM | MB-segundos | Tráfego Proxy |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **A1–A5** | Warm Pause (`5×`) | `30.06 s` | **`0.0 s`** (todos) | `272.48 – 424.52 MB` | `8181.7 – 12706.5 MB·s` | `0 B` |
| **B1 / B2 / B3** | Leve HTTP+SQLite | `30.06 s` | `1.2523 s` / `1.2694 s` / `1.2822 s` | `301.71 – 314.19 MB` | `8800.4 – 9110.4 MB·s` | `28321 B` (`ok=151`) cada |
| **C1 / C2** | Burst Blender (`t=5s`) | `30.06 s` | `6.3678 s` / `6.4669 s` | `422.44 MB` / `397.55 MB` | `9900.2` / `9251.3 MB·s` | Hot-mount `19/32 ms`, render `3677/3706 ms` |
| **D1** | Noisy Neighbor (`t=10s`) | `30.06 s` | `5.8265 s` | `320.0 MB` (cap OOM) | `8451.8 MB·s` | `411 B` (`ssrf403=2`) |
| **E1 → E1_woken** | Hibernate `t=8s` → Wake `t=20s` | `9.35 s` → `10.04 s` | `0.2822 s` → `2.1157 s` | `479.35` → `292.33 MB` | `7201.4` → `2649.2 MB·s` | Hibernate `1315.61 ms` (`2.63→0.04 MB`), Wake `2234.43 ms` |

---

### Etapa 10 — Guest Ultra-Minimalista (`PID 1` Rust + SquashFS LZ4 + `virtio-vsock` + Kernel Slim + Sculta)
**Arquivos:** [`guest-init/src/main.rs`](guest-init/src/main.rs), [`scripts/build_ultra.sh`](scripts/build_ultra.sh), [`scripts/run_etapa10.py`](scripts/run_etapa10.py)

**O que foi feito e como ajudou:**
1. **Substituição de `/sbin/init` + Python por Rust estático (`x86_64-unknown-linux-musl`):** Um único binário `guest-init` (`580.82 KB`) atua como PID 1, monta `/proc`, `/sys`, `/dev`, `/mnt/user`, lê `.sandbox_manifest.json` e atende comandos em `3.44 ms` (`init_us=3440 µs`), eliminando `python3`, `iproute2`, `curl`, `procps` e `util-linux`.
2. **Rootfs `ultra-base.sqsh` (LZ4):** Caiu de `1718–2500 MB` (`ext4`) para **`416.0 KB` (`0.41 MB`)**.
3. **Apps pesados fora do rootfs (Hot-Mount via `virtio-vsock`):**
   - **Sculta (`wrong-nebula/sculta` `forma 0.4.6` static musl):** `1.31 MB` (`sculta.sqsh`) montado em **`1.51 ms`**; modela cena + exporta `.glb` (`21.304 B`) + renderiza PNG 512px (`140.002 B`) em **`31.18 ms`** (`peak_rss = 4.18 MB`).
   - **Chromium (Opção B sob demanda):** `chromium.sqsh` (`252.16 MB`) montado em **`4.47 ms`**, executando `--headless=new --dump-dom` via ponte TCP→vsock (`127.0.0.1:3128 → AF_VSOCK:5202`) em `1863.91 ms`.
4. **Remoção total de `eth0` (TAP) → `virtio-vsock` puro:** `net_ifaces = ['lo']`. Tentativa de SSRF TCP direto falha no kernel da VM com `Network unreachable (os error 101)`, enquanto tráfego autorizado passa pelo proxy via `AF_VSOCK:5202` (`200 REAL_KEY_ACCEPTED`, `403 SSRF_BLOCKED` para IMDS).
5. **Kernel `vmlinux-slim` + `quiet loglevel=0`:** Compilado do Linux `6.1.155` removendo ACPI, PCI, IPv6, Netfilter, USB, Som e Ftrace (`42.23 MB` → **`31.91 MB`**), derrubando o boot até 1º `PING` de `988.97 ms` para **`217.13 ms`** (e wake-up com manifesto `['chromium', 'sculta']` em **`233.25 ms`**).
6. **`/dev/shm` dinâmico por perfil:** `0 MB` em `vm_profile=offline` (`tmp=64 MB`), alocando `512 MB` automaticamente apenas quando o perfil `browser` ou `HOTMOUNT chromium` é acionado.

---

### Etapa 11 — Orquestrador e Otimizações de Produção em Rust no Host
**Arquivos:** [`host-orch/src/main.rs`](host-orch/src/main.rs), [`scripts/run_etapa11.py`](scripts/run_etapa11.py)

| Subetapa | O que foi construído | Resultado Real Medido |
| :--- | :--- | :--- |
| **11A Proxy Python vs Rust (`tokio`)** | Benchmark `100` concorrência, `2000` reqs | Python: `9.33 req/s`, `P99 = 14524.006 ms`, `19.63 MB`, `16` erros • **Rust `tokio`:** **`18960.46 req/s`**, **`P99 = 12.814 ms`**, **`4.07 MB`**, `0` erros (**2032,2× throughput**) |
| **11B.1 Sync `fastcdc + blake3` vs `tar --zstd`** | Disco `32 MB` com 5% de modificação | `tar --zstd`: `20.0 MB` (`38.67 ms`) • **`fastcdc` delta:** **`0.97 MB`** (`1265` chunks reusados / `17` novos, **`95,14%` menos rede**, `blake3_match=True`) |
| **11B.2 Snapshot Resume (`File` vs Rust `UFFD`)** | Snapshot `256 MiB` servido por `host-orch uffd-handler` | `File`: `18.75 ms` (`15.28 MB`) • **`Uffd` lazy:** **`31.71 ms`**, apenas **`853 / 65536` páginas (`1.3%` = `3.33 MB`)** carregadas sob demanda • `Uffd --prefetch`: `23.33 ms` (`3.44%`) |
| **11C Rede em Escala (`50×` TAP + firewall)** | `iptables` sequencial vs Pool TAP + `nftables -f -` atômico + eBPF `tc` | `iptables`: `363.82 ms` • **Pool (`0.012 ms`) + `nftables` (`6.44 ms`):** **`6.45 ms`** (**56,39× mais rápido**) • eBPF `tc`: `OK (1545.28 ms)` |
| **11D.1 `virtio-balloon` RAM Reclaim** | VM `512 MiB` aloca `240 MB` → libera → infla balloon `256 MB` | Pico `282.27 MB` → pós-free `282.27 MB` → pós-balloon **`42.71 MB`** (**`239.56 MB` devolvidos ao host** em `201.39 ms`) |
| **11D.2 Pool de 5 VMs em `Paused`** | `5` microVMs restauradas em `Paused` por 2s → `Resumed` | **`0` CPU ticks** em 2s • Resume até `PING`: min **`15.33 ms`**, avg **`16.38 ms`**, P99 **`18.139 ms`** |

---

### Etapa 12 — Browsers & Engines 3D em Rust (`Obscura` + `Sculta`) e Otimizações para LLM
**Arquivos:** [`scripts/run_etapa12.py`](scripts/run_etapa12.py), [`host-orch/src/main.rs`](host-orch/src/main.rs)

| Subetapa | Comparação | Resultado Real Medido |
| :--- | :--- | :--- |
| **12A Browser: Obscura `v0.2.8` (Rust+V8) vs Chromium** | SquashFS • `/dev/shm` • Hot-Mount • Execução JS (`/js_app` → `V8_RENDERED_OK_42`) • RSS | **Obscura:** **`34.57 MB`**, `shm=0 MB`, hot-mount `2.97 ms`, render **`203.73 ms`**, guest RSS **`28.54 MB`** (`host=95.87 MB`) • **Chromium:** `252.16 MB`, `shm=512 MB`, hot-mount `4.3 ms`, render `1836.58 ms`, guest RSS `880.11 MB` (`host=490.18 MB`) |
| **12A-3D Engine 3D: Sculta `forma 0.4.6` (Rust musl) vs Blender `3.6.5`** | SquashFS • Hot-Mount • Modelagem+`.glb`+PNG 512px • RSS | **Sculta:** **`1.31 MB`** (`3.02 MB` raw), hot-mount `1.75 ms`, cena+`.glb` (`21.304 B`)+PNG (`140.002 B`) em **`32.64 ms`**, guest RSS **`2.08 MB`** (`host=62.74 MB`) • **Blender:** `343.48 MB`, hot-mount `2.78 ms`, só `--version` **`815.79 ms`** (`host=238.17 MB`) |
| **12B Speculative Wake-up** | Streaming LLM de `150 ms` (Reativo vs Especulativo ao token 0) | Reativo pós-LLM: `24.6 ms` • **Especulativo pós-LLM:** **`0.99 ms`** (**`95,98%` da espera escondida**) |
| **12C Proxy Rust Pooling + Cache DNS** | `400` reqs (`40` conc) sobre `veth + netem 10ms RTT` | Sem pool: `1754.02 req/s`, `P50=21.058 ms`, `P99=32.289 ms` • **Com pool + DNS:** **`3303.17 req/s`**, **`P50=10.53 ms`**, **`P99=24.098 ms`** (**`1,88×` throughput**, `pool_hits=360`, `dns_hits=39`) |
| **12D Compactação DOM/HTML (`compact-dom`)** | HTML SaaS (`274.356 B` / `~68.589` tokens) antes do LLM | **`21.879 B`** (`~5.470` tokens, **`-92,03%` tokens**) em **`920 µs`** com `interactive_preserved=True` |

---

## O Que Deu Certo e Problemas Reais Encontrados / Resolvidos no CI

1. **Desligamento do Firecracker via `guest-init` (`RB_POWER_OFF` vs `RB_AUTOBOOT`):**  
   Com `boot_args` usando `reboot=k`, chamar `libc::reboot(RB_POWER_OFF)` fazia o kernel imprimir `reboot: System halted` e travar a VM sem encerrar o processo Firecracker. Trocar para `RB_AUTOBOOT` fez o Firecracker sair imediatamente com `exit_code=0`.
2. **Kernel `vmlinux-slim` sem ACPI/PCI:**  
   O config padrão de CI do Firecracker usa `CONFIG_ACPI=y` e não habilita `CONFIG_VIRTIO_MMIO_CMDLINE_DEVICES`. Ao remover `ACPI` e `PCI` no `vmlinux-slim`, foi necessário habilitar explicitamente `CONFIG_X86_MPPARSE=y`, `CONFIG_VIRTIO_MMIO=y` e `CONFIG_VIRTIO_MMIO_CMDLINE_DEVICES=y` para os discos `virtio_blk` e o `virtio-vsock` subirem.
3. **`BLENDER_VER` capturando aviso de color management:**  
   No `blender-ultra.sqsh`, a 1ª linha de `stdout` era `Color management: using fallback mode for management` e a versão vinha na linha seguinte. Ajustamos o parser em `guest-init` para buscar a linha iniciada por `"Blender "`.
4. **Deadlock sutil de `tokio::sync::MutexGuard` no Connection Pool (`host-orch`):**  
   Na 1ª tentativa da Etapa 12A, `if let Some(mut pooled) = self.pool.lock().await.pop() { ... self.pool.lock().await.push(pooled); }` manteve o `MutexGuard` temporário vivo durante todo o bloco `if let`, causando deadlock na 2ª requisição que reutilizava o pool. Armazenar `let maybe_pooled = self.pool.lock().await.pop();` antes do `if let` resolveu o deadlock imediatamente.
5. **`app_sculta` vs `app_blender` no `PATCH /drives`:**  
   Ao substituir o Blender pelo Sculta na Etapa 10, o `HotmountServer` passou a enviar `PATCH /drives/app_sculta`, enquanto `start_ultra_vm` ainda registrava o slot como `app_blender`. Alinhar ambos para `app_sculta` resolveu o erro 400 do Firecracker.

---

## Estrutura do Repositório

- [`.github/workflows/firecracker-experiment.yml`](.github/workflows/firecracker-experiment.yml) — Pipeline completo no GitHub Actions (`firecracker-poc` + `rust-optimizations-10-11`).
- [`scripts/build_rootfs.sh`](scripts/build_rootfs.sh), [`scripts/guest_agent.py`](scripts/guest_agent.py), [`scripts/run_experiment.py`](scripts/run_experiment.py) — Etapas 1 a 8.
- [`scripts/mt_tenant.py`](scripts/mt_tenant.py), [`scripts/run_multitenant.py`](scripts/run_multitenant.py) — Etapa 9 (simulação multi-tenant de 12 sandboxes).
- [`guest-init/src/main.rs`](guest-init/src/main.rs) — PID 1 + agente `virtio-vsock` em Rust estático (`musl`).
- [`host-orch/src/main.rs`](host-orch/src/main.rs) — Orquestrador Rust (`tokio` proxy, `fastcdc+blake3`, `userfaultfd` handler, `compact-dom`).
- [`scripts/build_ultra.sh`](scripts/build_ultra.sh), [`scripts/run_etapa10.py`](scripts/run_etapa10.py), [`scripts/run_etapa11.py`](scripts/run_etapa11.py), [`scripts/run_etapa12.py`](scripts/run_etapa12.py) — Etapas 10, 11 e 12.
