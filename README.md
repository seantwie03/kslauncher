# kslauncher

`kslauncher` is a standalone Python CLI for creating, snapshotting, reverting, and tearing down KVM/libvirt (`qemu:///system`) virtual machines from Kickstart files.

## Minimal Config

Save this as `kslauncher.toml` next to a `server.ks` Kickstart file:

```toml
[vms.server1]
os_variant = "rhel10.0"
install_iso = "/var/lib/libvirt/images/isos/rhel-10.0-x86_64-dvd.iso"
kickstart = "server.ks"
```

## Quick Start

Requires Python 3.12+, `uv`, `libvirt-client` (`virsh`), `virt-install`, and `osinfo-query`:

```sh
uv tool install --editable .
kslauncher doctor
```

From the directory containing `kslauncher.toml` (or [`examples/rhel-lab/`](examples/rhel-lab/README.md)):

```sh
kslauncher validate
kslauncher create --wait
kslauncher start --wait
kslauncher snap create --snap fresh-install
kslauncher snap revert
kslauncher rm
```

## Commands

Run `kslauncher <command> --help` for flags.

- `doctor` — Check host tools, `libvirt` group membership, `qemu:///system`, and storage pool access.
- `validate` — Validate the full TOML config, referenced paths, host prerequisites, and `.j2` templates without changing libvirt.
- `render` — Print a VM's rendered Kickstart to stdout (for inspection or `ksvalidator`).
- `create` — Create missing VMs and optional fleet networks; installs end with VMs shut off.
- `ps` — List `kslauncher`-managed VMs with fleet, state, IP, and snapshot count.
- `start` — Start shut-off or paused VMs (optionally waiting for SSH port 22).
- `setup-ssh` — Give yourself SSH access to running VMs, such as VMs that another user created.
- `stop` — Shut down running VMs gracefully or force power-off.
- `rm` — Confirm and remove VMs, disks, managed networks, staged kickstarts, and fleet SSH files.
- `inventory` — Emit an Ansible inventory in YAML or JSON.
- `console` — Connect to a VM via detached `virt-viewer`, `virsh console`, or Cockpit.
- `snap create` — Take parallel internal snapshots across target VMs.
- `snap list` — Show snapshots and timestamps per VM.
- `snap revert` — Revert target VMs in parallel to a named snapshot or each VM's latest snapshot.
- `snap rm` — Delete a named internal snapshot across target VMs in parallel.
- `completion` — Generate static shell completion scripts for `bash`, `zsh`, or `fish`.

## Documentation

- [Configuration Reference](docs/configuration.md) — Every `kslauncher.toml` setting, defaults merging, path resolution, and `.j2` template variables.
- [Usage Guide](docs/usage.md) — Target resolution, creating/rebuilding, snapshots, `rm` safety, SSH/inventory/consoles, libvirt metadata, moving folders, and host file locations.
- [RHEL 10 Lab Example](examples/rhel-lab/README.md) — Flagship four-VM RHCSA/RHCE practice fleet.
- [AGENTS.md](AGENTS.md) — Code conventions, module map, design decisions, and test checks.
