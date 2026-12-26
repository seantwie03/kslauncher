# RHEL 10 RHCSA/RHCE Study Lab Example

This fleet defines four RHEL 10 virtual machines (`workstation`, `servera`, `serverb`, and `serverc`) on a dedicated NAT libvirt network (`lab-example-com`, `172.25.250.0/24`, DNS domain `lab.example.com`) with an offline RHEL DVD repository mounted at `/mnt/dvd`.

See [docs/configuration.md](../../docs/configuration.md) and [docs/usage.md](../../docs/usage.md) for general `kslauncher` documentation.

## Prerequisites

1. Download the RHEL 10.0 binary DVD ISO and update `install_iso` in `kslauncher.toml` if your ISO is not at `/var/lib/libvirt/images/isos/rhel-10.0-x86_64-dvd.iso`.
2. Verify your host environment with `kslauncher doctor`.

## Lab Walkthrough

```sh
cd examples/rhel-lab
kslauncher validate
kslauncher create --wait
kslauncher start --wait
kslauncher snap create --snap fresh-install
```

Connect via the generated SSH aliases (`ssh servera`, `ssh servera-root`, `ssh workstation`) or emit an Ansible inventory (`kslauncher inventory`). Revert back after practice with `kslauncher snap revert`, and remove the lab with `kslauncher rm`.

## Lab-Specific Notes

- `workstation` installs `@^graphical-server-environment` (20 GiB disk, 6000 MiB RAM); `servera`–`serverc` install `@^minimal-environment` with three extra 5 GiB disks for storage/LVM exercises.
- `ks-server.cfg.j2` sets lab-only passwords (`root`/`redhat`, `student`/`student`), grants `student` passwordless `sudo`, and installs the generated per-fleet Ed25519 keypair for passwordless SSH between lab VMs.
- Do not reuse the legacy RSA key from older commits in git history; `ssh_key = "generate"` creates a fresh per-fleet key under `~/.local/share/kslauncher/keys/rhel-lab/`.
