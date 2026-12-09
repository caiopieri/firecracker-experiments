# Firecracker 3-State Lifecycle Experiments

Experimentos reais com **Firecracker microVMs** (`/dev/kvm`), **Chromium + Xvfb**, **Blender (CPU)**, **cgroups v2 (`cpu.max`)** e persistência de estado em **Cold Hibernate → Wake-up** rodando no GitHub Actions (`ubuntu-latest`).

## Ciclo testado

1. **Estado Ativo (MicroVM 1):**
   - Rootfs base compartilhado *read-only* (`base-rootfs.ext4`) + disco gravável do usuário (`/mnt/user`).
   - Chromium real no `Xvfb :99` faz login por cookie (`LOGIN_OK`), clica no botão autenticado (`CLICK_OK total=1`) e persiste o perfil em `/mnt/user/chrome`.
   - Burst de `cpu.max` (1 vCPU → 4 vCPUs) e render real de um `.blend` no Blender (`CPU`).
2. **Warm Pause / Resume (API Firecracker):**
   - `PATCH /vm` (`Paused`) -> mede latência e comprova `0` ticks de CPU durante a pausa.
   - `PATCH /vm` (`Resumed`) -> mede latência de retomada.
3. **Cold Hibernate:**
   - Destrói a MicroVM 1 (`0%` CPU, `0 MB` RAM) e comprime `/mnt/user` (`tar --zstd`) para o bucket R2 simulado.
4. **Wake-up (MicroVM 2):**
   - Restaura `/mnt/user` em um novo disco, sobe a MicroVM 2 e executa o clique autenticado com Chromium **sem relogar** (`CLICK_OK total=2`), validando SHA-256 dos artefatos do Blender.
