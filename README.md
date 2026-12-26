# kslauncher

`kslauncher` is a standalone Python CLI for creating, inspecting, and tearing down KVM/libvirt (`qemu:///system`) virtual machines from Kickstart files—with zero Ansible runtime dependency and no `sudo` required when your user is in the `libvirt` group.

## Features

- **Declarative TOML fleet configs (`*kslauncher.toml`):** Define one or more VMs, optional fleet-owned NAT networks with `<dns><host>` entries, hardware/storage layouts, and per-host Jinja2 variables in a single self-contained file.
- **Strict early validation:** Validates the entire TOML file, referenced paths, host prerequisites, and `.j2` Kickstart templates (`StrictUndefined`) before modifying any libvirt resources.
- **Kickstart delivery via `--initrd-inject`:** Plain `.ks`/`.cfg` files are staged verbatim; `.j2` files are rendered with `vm`, `fleet`, and user `vars`. Check Kickstart syntax directly with `ksvalidator <(kslauncher render <vm>)`.
- **Create, don't run:** `kslauncher create` runs `virt-install --noautoconsole --noreboot` so installs finish with VMs shut off, ready for hardware tweaks or `kslauncher start --wait` (so first-boot SSH host keys are generated cleanly). Pass `--wait` on `create` to wait concurrently until all installs shut off.
- **Libvirt `<metadata>` as source of truth:** Tags managed VMs and networks under `urn:kslauncher:1` so `ps`, `inventory`, and `rm` work cleanly from any directory with no sidecar state database.
- **Safe teardown & SSH management:** `rm` prints a complete deletion summary (flagging untracked disks, refusing to delete disks another VM depends on, and never deleting CD-ROM ISOs), asks `[y/N]`, cleans up disks via `virsh vol-delete`, and cleans up per-fleet SSH configs, `known_hosts`, and generated keys.
- **Internal snapshots & revert:** `kslauncher snap` creates, reverts, and deletes libvirt internal snapshots in parallel across fleets (no extra overlay or memory files), works cleanly with shared attached ISOs, and supports both BIOS and UEFI (`boot = "uefi"`) guests with full NVRAM restoration.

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
kslauncher snap create --snap fresh-install
kslauncher ps
kslauncher inventory
kslauncher console servera
kslauncher snap revert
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
- `kslauncher rm [vm...] [--fleet <path-or-name>] [--keep-network] [-y|--yes]` — Confirm and delete VMs, disks, managed networks, staged kickstarts, and fleet SSH files.
- `kslauncher inventory [vm...] [--fleet <path-or-name>] [--json]` — Emit an Ansible inventory in YAML or JSON (using `ssh_users[0]` as `ansible_user`, falling back to `root` when `ssh_users` is empty).
- `kslauncher console <vm> [--mode auto|viewer|cockpit|serial]` — Connect via `virt-viewer`, Cockpit, or `virsh console`.
- `kslauncher snap create [vm...] [--fleet <path-or-name>] [--snap <name>] [--offline]` — Create internal snapshots in parallel. `--offline` shuts down running VMs gracefully first, takes disk-and-NVRAM-only snapshots (no RAM saved), and leaves the VMs shut off.
- `kslauncher snap list [vm...] [--fleet <path-or-name>]` — List snapshots and timestamps per VM.
- `kslauncher snap revert [vm...] [--fleet <path-or-name>] [--snap <name>] [-y|--yes]` — Revert target VMs in parallel to `--snap` or each VM's latest snapshot.
- `kslauncher snap rm [vm...] [--fleet <path-or-name>] --snap <name> [-y|--yes]` — Delete a named snapshot in parallel across target VMs.

## UEFI & Snapshots

Setting `boot = "uefi"` passes `--boot uefi` to `virt-install` (enabling EFI firmware with Secure Boot and `qcow2` NVRAM on modern libvirt) and passes `--nvram` to `virsh undefine` on `kslauncher rm`. Both live and offline (`--offline`) internal snapshots restore disk contents and UEFI NVRAM variables (persisting across subsequent cold reboots), and work cleanly alongside shared attached ISOs and internal snapshots in Virt Manager.

**Internal snapshot requirements & trade-offs:**

- **`qcow2` required:** Every writable disk (and UEFI NVRAM) must use the `qcow2` format. `kslauncher` creates all disks as `qcow2` by default, and `kslauncher snap create` checks all writable disks before starting so any manually attached `raw` disk fails fast with a clear message. Read-only attached CD-ROM ISOs (`attach_install_iso = true`) work without issue.
- **Disk growth:** Each live snapshot embeds the VM's in-use RAM inside its first `qcow2` disk image. Deleting a snapshot (`kslauncher snap rm`) frees those clusters internally for reuse rather than shrinking the host file size immediately. Pass `--offline` on `kslauncher snap create` when you want compact disk-and-NVRAM-only snapshots with no RAM stored.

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
