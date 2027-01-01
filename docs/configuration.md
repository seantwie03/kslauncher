# Configuration Reference

`kslauncher` reads TOML fleet files whose names end in `kslauncher.toml` (for example, `kslauncher.toml`, `lab1.kslauncher.toml`, or `lab2-kslauncher.toml`). Other `.toml` files such as `pyproject.toml` are ignored.

Validation is strict: unknown keys, out-of-range values, invalid CIDRs, missing files, and undefined Jinja2 variables fail before libvirt is modified. Personal configs containing passwords or keys belong in the gitignored `vms/` directory when kept inside this repository.

## Annotated Example

```toml
# Optional: overrides the fleet name derived from the filename or parent directory
fleet = "demo"

# Shared defaults applied to every VM (any VM key except ip)
[defaults]
os_variant = "rhel10.0"
install_iso = "/var/lib/libvirt/images/isos/rhel-10.0-x86_64-dvd.iso"
attach_install_iso = true
kickstart = "server.ks.j2"
vcpus = 2
ram = 2048
disks = [20]
disk_bus = "sata"
boot = "uefi"
nic_pci_slot = 8
ssh_users = ["student", "root"]
ssh_key = "generate"
ssh_config = true
vars = { role = "lab" }

# Optional: fleet-owned NAT network with automatic <dns><host> entries
[network]
name = "demo-net"
domain = "demo.example.com"
cidr = "172.25.250.0/24"
dhcp_range = ["172.25.250.128", "172.25.250.254"]

[vms.servera]
ip = "172.25.250.10"
disks = [10, 5]
groups = ["servers"]
vars = { tier = "web" }
```

## Top-Level Keys

- `fleet` (`string`, optional): Overrides the fleet name derived from the filename or parent directory (hostname-style label, max 63 characters).
- `defaults` (`table`, optional): Default per-VM settings merged underneath each `[vms.<name>]` table; accepts every VM key except `ip`.
- `network` (`table`, optional): Declares a fleet-owned NAT libvirt network created on `create` and deleted when the fleet's last VM is removed.
- `vms` (`table`, required, non-empty): Maps each libvirt domain name (`[vms.<name>]`, hostname label, cannot be all-numeric) to its VM configuration.

## Required VM Settings

Each VM must end up with these three keys set (in `[defaults]`, `[vms.<name>]`, or both):

- `kickstart` (`string` path, required): Existing regular file passed to `virt-install --initrd-inject`; plain `.ks`/`.cfg` files are staged verbatim, while `.j2` files are rendered with Jinja2.
- `install_iso` (`string` path, required): Existing ISO file passed to `virt-install --location` for installation (detached automatically after install unless `attach_install_iso = true`).
- `os_variant` (`string`, required): `osinfo-db` short ID passed to `virt-install --osinfo` (such as `"rhel10.0"` or `"fedora43"`); validated with `osinfo-query` unless set to `"generic"` or `"detect=..."`.

## Optional VM Settings

### Hardware

- `vcpus` (`integer`, default `1`): Virtual CPU count (`>= 1`).
- `ram` (`integer`, default `2048`): Guest memory in MiB (`>= 256`).
- `boot` (`"bios"` | `"uefi"`, default `"bios"`): Firmware mode; `"uefi"` passes `--boot uefi` to `virt-install` (enabling EFI firmware with `qcow2` NVRAM) and `--nvram` to `virsh undefine`.

### Storage and ISOs

- `disks` (`list[integer]`, default `[20]`): Non-empty list of hard-disk sizes in GiB (each `>= 1`), created as `qcow2` volumes with `discard=unmap` and sequential `boot_order`.
- `disk_bus` (`"virtio"` | `"sata"` | `"scsi"`, default `"virtio"`): Disk controller bus used for hard disks only.
- `storage_pool` (`string`, default `"default"`): Existing libvirt storage pool where `virt-install` creates hard-disk volumes.
- `attach_install_iso` (`boolean`, default `false`): Keeps `install_iso` attached permanently after installation as a read-only CD-ROM ordered after all hard disks.
- `isos` (`list[string]` paths, default `[]`): Additional existing read-only ISO files attached permanently as CD-ROMs after `install_iso`.

Device order is fixed: hard disks in `disks` order, then `install_iso` (when `attach_install_iso = true`), then `isos` in list order. Because `virt-install --location` leaves an empty temporary install CD-ROM at `/dev/sr0`, persistent CD-ROMs start at `/dev/sr1`; mount them by filesystem label in Kickstarts rather than by device path.

### Networking

- `network` (`string`, default `[network].name` when `[network]` is defined, otherwise `"default"`): Libvirt network to attach the VM's NIC to; pre-existing networks are never created or deleted by `kslauncher`.
- `nic_pci_slot` (`integer`, default unset): Pin the NIC to PCI bus 0 slot `1..30` (slot `31` is reserved by `q35`) for predictable guest interface names such as `enp0s8`.
- `ip` (`string` IPv4, default unset, `[vms.<name>]` only): Static IPv4 address recorded in VM metadata, fleet DNS, SSH config, and Ansible inventory; leave unset for DHCP.

#### `[network]` Table

- `name` (`string`, required): Libvirt network name; `create` errors if a network with this name already exists and is not tagged with this fleet.
- `cidr` (`string` IPv4 CIDR, required): Subnet in CIDR notation (for example `"172.25.250.0/24"`).
- `gateway` (`string` IPv4, default first usable host address in `cidr`): Host bridge IP address inside `cidr`.
- `domain` (`string`, default unset): DNS domain name for the network; static-IP VMs get both `<vm>` and `<vm>.<domain>` `<dns><host>` entries.
- `dhcp_range` (`[start, end]` IPv4 pair, default unset): Inclusive DHCP range inside `cidr` (must not overlap `gateway`).

### SSH and Ansible

- `groups` (`list[string]`, default `[]`): Ansible inventory groups emitted under `all.children`; `"all"` and `"ungrouped"` are reserved and rejected.
- `ssh_key` (`"generate"` | `string` path, default unset): Keypair for templates, SSH config, and inventory; `"generate"` creates a per-fleet Ed25519 key under `~/.local/share/kslauncher/keys/<fleet>/id_ed25519`, while a file path uses an existing private key and its sibling `<path>.pub` without storing secrets in TOML.
- `ssh_users` (`list[string]`, default `[]`): Login usernames for SSH config and Ansible inventory; `ssh_users[0]` gets the plain `Host <vm>` SSH alias and is emitted as `ansible_user` (falling back to `"root"` when empty), while additional users get `Host <vm>-<user>`. With `ssh_key` set too, `kslauncher` appends [sections that set up SSH access](usage.md#ssh-ansible-inventory-and-consoles) to the Kickstart, plain or `.j2`.
- `ssh_config` (`boolean`, default `false`): Generates `~/.ssh/config.d/kslauncher-<fleet>.conf` and ensures `Include config.d/*.conf` is at the top of `~/.ssh/config`; requires non-empty `ssh_users` and a static `ip` on every VM that enables it.

### Advanced

- `virt_install_args` (`list[string]`, default `[]`): Extra arguments appended verbatim to `virt-install`; flags managed by `kslauncher` itself (such as `--name`, `--disk`, `--network`, `--boot`, `--memory`, `--vcpus`, `--noreboot`, `--wait`, `--transient`, `--print-xml`, and `--dry-run`) are rejected.
- `extra_args` (`list[string]`, default `[]`): Extra tokens appended to `virt-install --extra-args` alongside `inst.ks=file:<basename>`.
- `vars` (`table`, default `{}`): Arbitrary per-fleet or per-VM variables exposed directly in `.j2` Kickstart templates; keys named `"vm"` or `"fleet"` are rejected to avoid shadowing built-in template variables.

## Fleet Naming, Defaults Merge, and Path Resolution

- **Fleet name:** Uses top-level `fleet` when set; otherwise strips `kslauncher.toml` (and any trailing `.`, `-`, or `_`) from the filename (`lab1.kslauncher.toml` → `lab1`), or uses the parent directory name for a bare `kslauncher.toml` (`examples/rhel-lab/kslauncher.toml` → `rhel-lab`).
- **Precedence:** `[vms.<name>]` overrides `[defaults]`, which overrides the built-in defaults above. List keys (`disks`, `isos`, `groups`, `ssh_users`, `virt_install_args`, `extra_args`) replace lower-level lists rather than appending; `vars` tables merge key-by-key.
- **Path resolution:** Relative paths in `kickstart`, `install_iso`, `isos`, and `ssh_key` expand `~` and resolve against the directory containing the TOML file without dereferencing symlinks (preserving `.j2` suffixes and symlinked keys).

## `.j2` Kickstart Template Variables

Templates ending in `.j2` are rendered with Jinja2 `StrictUndefined`, so referencing an unset key fails validation instead of rendering `"None"`:

- `vm.name`, `vm.vcpus`, `vm.ram`, `vm.disks`, `vm.network`, `vm.ssh_users`: Always defined.
- `vm.ip`: Defined only when `ip` is set on the VM.
- `vm.ssh_public_key`, `vm.ssh_private_key`: File contents of the VM's keypair; defined only when `ssh_key` is set. During `validate`, `render`, and `create --dry-run` before a `"generate"` key exists on disk, deterministic placeholder strings are substituted so those commands stay side-effect-free.
- `fleet.name`: Always defined.
- `fleet.cidr`, `fleet.gateway`: Defined only when `[network]` is configured.
- `fleet.domain`: Defined only when `[network].domain` is configured.
- User `vars`: Exposed at top level in the template (for example `{{ system_type }}`).
