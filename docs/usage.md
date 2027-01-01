# Usage Guide

This guide covers day-to-day workflows, safety guarantees, and host files managed by `kslauncher`. For TOML keys, see [docs/configuration.md](configuration.md).

## Choosing a Fleet or VMs

Every fleet command uses the same targeting rules:

- **Current directory (default):** Without `--fleet`, `kslauncher` looks for a single `*kslauncher.toml` file in the current directory. No matching file exits `2`; multiple matching files exit `1` and ask for `--fleet`.
- **Explicit `--fleet <path-or-name>`:** Pass either a `*kslauncher.toml` path or a fleet name. Lifecycle commands (`ps`, `start`, `stop`, `rm`, `inventory`, `snap`) query libvirt `<metadata>` directly by fleet name so they work from any directory. Config commands (`validate`, `render`, `create`, `setup-ssh`) resolve a fleet name to its stored source config path.
- **Narrowing to VMs:** Positional arguments restrict the command to specific VMs within the fleet (for example `kslauncher create servera serverb --wait` or `kslauncher snap revert servera`). Naming a VM not in the fleet exits `2`.
- **All fleets:** `kslauncher ps --all` lists every `kslauncher`-managed VM across all fleets (cannot be combined with `--fleet`).

## Creating, Starting, and Rebuilding VMs

- **Create, don't run:** `kslauncher create` validates the entire config, ensures any fleet-owned `[network]`, renders and stages Kickstarts, launches `virt-install --noautoconsole --noreboot`, and stamps libvirt `<metadata>` (`urn:kslauncher:1`). Installs finish with VMs shut off so you can adjust hardware before first boot or run `kslauncher start --wait`.
- **Waiting for installs and SSH:** Pass `--wait` to `create` to poll `virsh domstate` concurrently until all newly created VMs shut off (Ctrl-C exits `130` and leaves installs running; waiting times out after 1 hour). Follow with `kslauncher start --wait` to boot VMs and wait until SSH port 22 is reachable so first-boot SSH host keys are generated before your first snapshot.
- **Additive by default:** Re-running `kslauncher create` skips VMs already tagged with the same fleet and creates only newly added VMs. If a VM's configured static `ip` changed, `create` warns you and keeps the VM's live IP in DNS and SSH config until you rebuild with `--replace`. A pre-existing VM or network not tagged with this fleet causes an error.
- **Rebuilding with `--replace`:** `kslauncher create [vm...] --replace` runs `validate` and checks host prerequisites (`os_variant`, storage pool, network) first, then runs the normal `rm` confirmation and deletion path on targeted fleet VMs (keeping the managed network intact) before recreating them. Because `kslauncher create --dry-run` only prints the `virt-install` command and does not validate `virt_install_args`, an invalid pass-through flag can still fail after the old VM is removed; try new `virt_install_args` on a throwaway VM first.
- **Stopping VMs:** `kslauncher stop` sends graceful ACPI shutdown (`virsh shutdown`), `--force` powers off immediately (`virsh destroy`), and `--wait` waits until every targeted VM is `shut off`.

## Snapshots and UEFI

`kslauncher snap` uses libvirt **internal snapshots** (`virsh snapshot-create-as`, `snapshot-revert`, `snapshot-delete`), running all three operations in parallel across target VMs without creating extra overlay, DVD, or memory files.

- **Live vs. `--offline` (and disk growth):** Running `kslauncher snap create` on live VMs embeds in-use RAM inside each VM's first `qcow2` disk alongside disk and UEFI NVRAM state. Deleting a snapshot (`kslauncher snap rm`) frees those clusters internally for reuse rather than shrinking the host file size immediately. Passing `--offline` first verifies every target VM is `running` or `shut off` (failing fast if any is paused), shuts down running VMs gracefully, takes compact disk-and-NVRAM-only snapshots with no RAM stored, and leaves the VMs shut off.
- **`qcow2` requirement and UEFI NVRAM:** Every writable disk (and any UEFI NVRAM file) must be `qcow2`. `kslauncher` creates all disks as `qcow2`, and `boot = "uefi"` enables EFI firmware with `qcow2` NVRAM on modern libvirt; both live and offline internal snapshots restore disk contents and UEFI NVRAM variables (persisting across subsequent cold reboots). `snap create` validates all target VMs before shutting down or snapshotting anything, naming any non-`qcow2` disk or raw NVRAM, while read-only attached ISOs (`attach_install_iso = true`) work normally.
- **Revert targeting:** `kslauncher snap revert` without `--snap` reverts each VM to its own newest snapshot by `<creationTime>` (supporting uneven per-VM histories). Pass `--snap <name>` to require a specific snapshot across all targets.
- **External snapshots created outside `kslauncher`:** `kslauncher` manages internal snapshots only. If a VM has an external snapshot created manually (for example via Virt Manager or `virsh --disk-only`), `snap revert` and `snap rm` refuse to touch it and print the `virsh` command to manage it manually, while `rm` warns about possible leftover external memory or CD-ROM overlay files.

## What `rm` Deletes, Keeps, and Refuses to Touch

Before modifying anything, `kslauncher rm` prints a full deletion summary and asks `[y/N]` (pass `-y`/`--yes` to skip; non-interactive shells without `-y` exit `1`).

- **Deleted on confirmation:** Targeted VMs (destroyed if running and undefined with `--snapshots-metadata --managed-save`, plus `--nvram` for UEFI), their managed `qcow2` disks (via `virsh vol-delete`), any extra file-backed disks attached outside `kslauncher` (flagged `UNTRACKED` in the summary), staged Kickstart files, and removed VMs' entries in the fleet `known_hosts` and SSH config. When the fleet's last VM is removed, `rm` also removes the fleet-owned `[network]` (unless `--keep-network` or another VM still uses it), the fleet SSH config, `known_hosts`, and any `kslauncher`-generated keypair.
- **Detached, never deleted:** Read-only CD-ROM ISOs (`cdrom (detached, not deleted)`) and attached host block devices under `/dev/` (`block device (detached, not deleted)`), including block devices reached through a `qcow2` backing chain. User-supplied `ssh_key` files and `~/.ssh/config` itself are never deleted.
- **Refused before changing anything:** `rm` (and `create --replace`) inspects every non-target libvirt domain's XML, snapshots, and full backing chains (via `virsh vol-dumpxml`, falling back to `qemu-img info -U --backing-chain --output=json` for existing files outside a storage pool while skipping paths that definitely do not exist). If another VM depends on a target VM's disk, `rm` refuses and names that VM. If an existing disk on another VM cannot be inspected, `rm` stops rather than guessing and suggests adding its folder as a libvirt storage pool.

## SSH, Ansible Inventory, and Consoles

- **SSH (`ssh_config = true`):** Each `create` regenerates `~/.ssh/config.d/kslauncher-<fleet>.conf` and adds `Include config.d/*.conf` to the top of `~/.ssh/config`. `ssh_users[0]` gets the plain VM name alias (`ssh servera`) and extra users get `<vm>-<user>` (`ssh servera-root`). Host keys are stored per fleet in `~/.local/share/kslauncher/known_hosts/<fleet>` with `StrictHostKeyChecking accept-new` and `IdentitiesOnly yes`.
- **SSH access in new VMs:** When a VM has both `ssh_key` and `ssh_users`, `create` appends sections to its staged Kickstart, so the Kickstart does not have to install the key. They add the public key to each of `ssh_users` that exists, and prepare `setup-ssh`: they install `qemu-guest-agent` and turn on the SELinux boolean `virt_qemu_ga_manage_ssh`, which lets the guest agent change `authorized_keys`. The package must be in the installation's repositories. The SSH server and firewall are left to your Kickstart: install `openssh-server`, and set `services --enabled=sshd` and `firewall --enabled --service=ssh` unless the distribution's defaults already do that. `kslauncher render <vm>` shows the sections, and their log in the VM is `/root/ks-kslauncher-ssh.log`.
- **SSH access to existing VMs (`kslauncher setup-ssh [vm...]`):** Every host user has their own `"generate"` key, and a VM starts with only its creator's. Any other user who can manage the VM runs `setup-ssh` while it runs. It creates your key and SSH config if they are missing, adds the key for each of `ssh_users` through the guest agent (`virsh set-user-sshkeys`), and logs in as each to check. It also forgets the old host key of a VM that was rebuilt. Run it again whenever access is missing, such as after `snap revert` to a snapshot from before your key was added. `setup-ssh` changes nothing when `ssh_key` or `ssh_users` is unset, and prints the lines to add.
- **When `setup-ssh` is refused:** If the guest agent is missing or SELinux refuses the key, `setup-ssh` prints the command to run as root in the VM. SELinux can also refuse it in a VM that `kslauncher` prepared, if its `selinux-policy` is too old: Fedora 45 needs a newer one than its release had (45.23 refuses, 45.35 works), so give the Kickstart the updates repository.
- **Ansible inventory:** `kslauncher inventory` emits YAML by default or JSON with `--json`, including `ansible_host`, `ansible_user` (`ssh_users[0]`, falling back to `root` when `ssh_users` is empty), `ansible_ssh_private_key_file`, `ansible_ssh_common_args`, and `all.children` groups. For DHCP VMs, `kslauncher` queries `virsh domifaddr` and `virsh net-dhcp-leases` and exits `2` if no active IP is found.
- **Consoles (`kslauncher console <vm> [--mode auto|viewer|cockpit|serial]`):**
  - `viewer`: Launches `virt-viewer` detached so your terminal prompt returns immediately.
  - `serial`: Runs `virsh console` in the foreground (detach with `Ctrl+]`). For GRUB, kernel boot messages, and a login prompt to appear over serial, configure the guest Kickstart with `bootloader --append="console=tty0 console=ttyS0,115200n8"` (and `GRUB_TERMINAL="console serial"` + `grub2-mkconfig` in `%post` if you also want the GRUB menu on serial).
  - `cockpit`: Opens `https://localhost:9090/machines` via `xdg-open` when `cockpit-machines` is installed and `cockpit.socket` is active. Note that Cockpit's in-browser graphical console requires VNC rather than `virt-install`'s default SPICE (`virt_install_args = ["--graphics", "vnc"]` if you want in-browser graphics), though Cockpit can also download a `.vv` viewer file for SPICE.
  - `auto` (default): Uses `viewer` when the VM has `<graphics>`, a GUI session (`DISPLAY`/`WAYLAND_DISPLAY`) is active, and `virt-viewer` is installed; falls back to Cockpit if active, otherwise `serial`.

## Libvirt Metadata

`kslauncher` keeps no sidecar state database. Instead, it stores authoritative state directly in `qemu:///system` as libvirt `<metadata>` XML under the custom namespace `urn:kslauncher:1` (key `kslauncher`):

- **VM metadata (`<vm>`):** After `virt-install` creates a domain, `kslauncher create` stamps `<vm>` XML into the domain's persistent config (and live XML while active) via `virsh metadata`. It records `<fleet>` (fleet name), `<source>` (absolute path to the `*kslauncher.toml` file), `<network>`, optional `<managed_network>` (when attached to a fleet-owned `[network]`), optional `<ip>` (static IPv4 address), `<boot>` (`bios` or `uefi`), `<groups>`, `<ssh_users>`, optional `<ssh_key>` (resolved private key path), `<ssh_key_generated>` (`true`/`false`), `<ssh_config>` (`true`/`false`), and `<volumes>` (disk volume paths created by `kslauncher`).
- **Network metadata (`<network>`):** When `kslauncher create` defines a fleet-owned `[network]`, it embeds `<kslauncher:network xmlns:kslauncher="urn:kslauncher:1">` inside the network's `<metadata>` element with `<fleet>` and `<source>`.
- **Ownership and safety:** Only domains and networks tagged with `urn:kslauncher:1` are visible to or managed by `kslauncher`. Pre-existing untagged VMs or networks—or ones tagged with a different fleet—are never adopted, modified, or removed (`create` errors on name collisions instead).
- **What relies on it:** Lifecycle commands (`ps`, `start`, `stop`, `rm`, `inventory`, `snap`) read VM metadata directly so `--fleet <name>` works from any directory without the TOML file; config commands (`validate`, `render`, `create`, `setup-ssh`) use `<source>` to resolve a fleet name back to its TOML file; `rm` compares a VM's current disks against `<volumes>` to flag disks added outside `kslauncher` as `UNTRACKED`; and comparing the current TOML path against `<source>` triggers moved-folder adoption.

To inspect the stored metadata directly:

```sh
virsh --connect qemu:///system metadata <vm> --uri urn:kslauncher:1 --config
virsh --connect qemu:///system net-dumpxml <network>
```

## Moving a Project Folder and Host File Locations

If you move or rename a fleet directory while its VMs still exist in libvirt, `kslauncher` notices that the stored source config path no longer exists:

- Run plain `kslauncher create` from the new location (or preview with `kslauncher create --dry-run`) to adopt the moved project. It updates `<source>` (and `ssh_key` if a project-local key moved with the folder) in each VM's libvirt metadata after confirming every live VM is still present in the config.
- If the config is a bare `kslauncher.toml` without a top-level `fleet` key, renaming the folder changes the derived fleet name; set `fleet = "<old name>"` in `kslauncher.toml` first so `kslauncher create` recognizes and adopts the existing fleet.
- `create --replace` and `rm` from the moved directory refuse until you run plain `kslauncher create` to adopt the new path first.

Files `kslauncher` writes on the host:

- `~/.cache/kslauncher/kickstarts/<fleet>/ks-<vm>.cfg` (`0700` dir) — Staged Kickstarts for `--initrd-inject`.
- `~/.local/share/kslauncher/keys/<fleet>/id_ed25519{,.pub}` — Generated per-fleet Ed25519 keypair (`ssh_key = "generate"`).
- `~/.local/share/kslauncher/known_hosts/<fleet>` — Per-fleet SSH `known_hosts` file.
- `~/.ssh/config.d/kslauncher-<fleet>.conf` (`0600`) — Generated SSH host aliases (`ssh_config = true`).
- Libvirt `<metadata>` (`urn:kslauncher:1`) — Authoritative VM and managed-network state stored directly in `qemu:///system`.

## Shell Completion

`kslauncher completion [bash|zsh|fish]` prints a static completion script to stdout (completing commands, `snap` subcommands, flags, fixed choices like `--mode`, `*kslauncher.toml` files/directories for `--fleet`, and `[vms.<name>]` VM names parsed from `--fleet <file>` or a single `*kslauncher.toml` in the current directory). When the shell argument is omitted, `kslauncher` infers it from `$SHELL` (note that `$SHELL` reflects your login shell rather than a subshell, so passing the shell name explicitly is recommended in shell startup files):

- **Bash:** Add `source <(kslauncher completion bash)` to `~/.bashrc`, or write it to `~/.local/share/bash-completion/completions/kslauncher`. The generated `_kslauncher` function reads only `COMP_WORDS` and `COMP_CWORD` (not `COMP_LINE`), so wrapper scripts can shift those variables and call `_kslauncher` directly.
- **Zsh:** Write `kslauncher completion zsh > "${fpath[1]}/_kslauncher"` and run `compinit`, or add `source <(kslauncher completion zsh)` to `~/.zshrc` after `compinit`.
- **Fish:** Write `kslauncher completion fish > ~/.config/fish/completions/kslauncher.fish`, or run `kslauncher completion fish | source`.
