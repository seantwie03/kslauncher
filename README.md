# kslauncher

`kslauncher` is a standalone Python CLI for creating, inspecting, and tearing down KVM/libvirt (`qemu:///system`) virtual machines from Kickstart files—with zero Ansible runtime dependency and no `sudo` required when your user is in the `libvirt` group.

## Features

- **Declarative TOML fleet configs (`*kslauncher.toml`):** Define one or more VMs, optional fleet-owned NAT networks with `<dns><host>` entries, hardware/storage layouts, and per-host Jinja2 variables in a single self-contained file.
- **Strict early validation:** Validates the entire TOML file, referenced paths, host prerequisites, and `.j2` Kickstart templates (`StrictUndefined`) before modifying any libvirt resources.
- **Kickstart delivery via `--initrd-inject`:** Plain `.ks`/`.cfg` files are staged verbatim; `.j2` files are rendered with `vm`, `fleet`, and user `vars`. Check Kickstart syntax directly with `ksvalidator <(kslauncher render <vm>)`.
- **Create, don't run:** `kslauncher create` runs `virt-install --noautoconsole --noreboot` so installs finish with VMs shut off, ready for hardware tweaks or `kslauncher start --wait` (so first-boot SSH host keys are generated cleanly). Pass `--wait` on `create` to wait concurrently until all installs shut off.
- **Libvirt `<metadata>` as source of truth:** Tags managed VMs and networks under `urn:kslauncher:1` so `ps`, `inventory`, and `rm` work cleanly from any directory with no sidecar state database.
- **Safe teardown & SSH management:** `rm` prints a complete deletion summary (flagging untracked disks and never deleting CD-ROM ISOs), asks `[y/N]`, walks `<backingStore>` chains via `virsh vol-delete`, and cleans up per-fleet SSH configs, `known_hosts`, and generated keys.

## Installation

Requires Python 3.12+, `uv`, `libvirt-client` (`virsh`), and `virt-install`:

```sh
uv tool install --editable .
kslauncher doctor
```

## Quick Start

See [`examples/rhel-lab/`](examples/rhel-lab/README.md) for the flagship four-VM RHEL 10 study lab:

```sh
cd examples/rhel-lab
kslauncher validate
kslauncher create --dry-run
kslauncher create --wait
kslauncher start --wait
kslauncher ps
kslauncher inventory
kslauncher console servera
kslauncher stop --wait
kslauncher rm
```

Personal fleet configs and Kickstarts containing passwords or keys belong in the gitignored `vms/` directory when stored in this repository. Prefer `ssh_key = "generate"` over committing keys.

> **Security note:** An older lab RSA key (`files/lab_rsa*`) was removed from `main` but remains in git history—do not reuse it.

## Commands

- `kslauncher doctor` — Check `virsh`, `virt-install`, `libvirt` group membership, `qemu:///system`, default storage pool, `ssh-keygen`, `virt-viewer`, and Cockpit.
- `kslauncher validate [vm...] [--fleet <path-or-name>]` — Run pre-flight checks, strict TOML validation, and `.j2` template rendering without changing libvirt.
- `kslauncher render <vm> [--fleet <path-or-name>]` — Print a VM's final Kickstart to stdout.
- `kslauncher create [vm...] [--fleet <path-or-name>] [--replace] [--wait] [--dry-run] [-y|--yes]` — Create missing VMs (skipping existing VMs in the same fleet unless `--replace` is passed).
- `kslauncher ps [vm...] [--fleet <path-or-name>] [-a|--all]` — List managed VMs with fleet, state, IP, and snapshot count.
- `kslauncher start [vm...] [--fleet <path-or-name>] [--wait]` — Start targeted VMs (`--wait` waits until SSH port 22 is reachable).
- `kslauncher stop [vm...] [--fleet <path-or-name>] [--force] [--wait]` — Shut down targeted VMs gracefully (or power off with `--force`; `--wait` waits until shut off).
- `kslauncher rm [vm...] [--fleet <path-or-name>] [--keep-network] [-y|--yes]` — Confirm and delete VMs, disks, snapshot overlays/memory files, managed networks, staged kickstarts, and fleet SSH files.
- `kslauncher inventory [vm...] [--fleet <path-or-name>] [--json]` — Emit an Ansible inventory in YAML or JSON.
- `kslauncher console <vm> [--mode auto|viewer|cockpit|serial]` — Connect via `virt-viewer`, Cockpit, or `virsh console`.

## Development

```sh
mise run check
```

Or run the checks directly:

```sh
uv run ruff format --check
uv run ruff check
uv run ty check
uv run pytest
ec
```
