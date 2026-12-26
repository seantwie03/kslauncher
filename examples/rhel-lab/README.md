# RHEL 10 RHCSA/RHCE Study Lab Example

This fleet defines four RHEL 10 virtual machines (`workstation`, `servera`, `serverb`, and `serverc`) on a dedicated NAT libvirt network (`lab-example-com`, `172.25.250.0/24`, DNS domain `lab.example.com`) with an offline RHEL DVD repository mounted at `/mnt/dvd`.

## Prerequisites

1. Download the RHEL 10.0 binary DVD ISO and update `install_iso` in `kslauncher.toml` if your ISO is not at `/var/lib/libvirt/images/isos/rhel-10.0-x86_64-dvd.iso`.
2. Verify your host environment with `kslauncher doctor`.

## Usage

Run all commands from this directory (`examples/rhel-lab/`), or pass `--fleet examples/rhel-lab/kslauncher.toml` (or `--fleet rhel-lab` once created) from anywhere:

```sh
# Validate config and Kickstart templates without touching libvirt
kslauncher validate

# Inspect or syntax-check the rendered Kickstart for a VM
ksvalidator <(kslauncher render servera)

# Create all four VMs and wait for Kickstart installs to finish
kslauncher create --wait

# Start VMs and wait for first boot + SSH port 22 to come up
kslauncher start --wait

# Take a clean post-first-boot snapshot across all four VMs (stable SSH host keys)
kslauncher snap create --snap fresh-install

# Check fleet status and SSH into a VM (using generated ~/.ssh/config.d/kslauncher-rhel-lab.conf)
kslauncher ps
ssh servera
ssh servera-root

# Revert the fleet back to its latest snapshot after lab practice
kslauncher snap revert

# Emit an Ansible inventory
kslauncher inventory

# Shut down VMs gracefully when finished
kslauncher stop --wait

# Tear down the entire fleet (VMs, disks, managed network, SSH config, generated key)
kslauncher rm
```

## Notes

- `ks-server.cfg.j2` sets lab-only passwords (`root`/`redhat`, `student`/`student`) and installs the generated per-fleet Ed25519 keypair for passwordless SSH between lab VMs.
- Do not reuse the legacy RSA key from older commits in git history; `ssh_key = "generate"` creates a fresh per-fleet key under `~/.local/share/kslauncher/keys/rhel-lab/`.
