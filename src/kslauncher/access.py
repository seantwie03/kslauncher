"""SSH key generation, per-fleet SSH config, known_hosts, and cleanup."""

from __future__ import annotations

import contextlib
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from ipaddress import IPv4Address
from pathlib import Path
from typing import assert_never

from kslauncher.config import (
    ExistingSshKey,
    FleetConfig,
    FleetName,
    GeneratedSshKey,
    UserName,
    VmConfig,
    VmName,
)
from kslauncher.process import Runner

INCLUDE_LINE = "Include config.d/*.conf"


@dataclass(frozen=True, slots=True, kw_only=True)
class AccessPaths:
    """Filesystem locations for kslauncher-managed SSH files (injectable in tests)."""

    home: Path
    data_dir: Path

    @classmethod
    def default(
        cls, *, env: Mapping[str, str] | None = None, home: Path | None = None
    ) -> AccessPaths:
        base_home = Path.home() if home is None else home
        environ = os.environ if env is None else env
        xdg_data = environ.get("XDG_DATA_HOME", "").strip()
        if xdg_data:
            data_root = Path(xdg_data).expanduser() / "kslauncher"
        else:
            data_root = base_home / ".local" / "share" / "kslauncher"
        return cls(home=base_home, data_dir=data_root)

    def key_dir(self, fleet: FleetName) -> Path:
        return self.data_dir / "keys" / fleet

    def generated_key_path(self, fleet: FleetName) -> Path:
        return self.key_dir(fleet) / "id_ed25519"

    def generated_pub_path(self, fleet: FleetName) -> Path:
        return self.key_dir(fleet) / "id_ed25519.pub"

    def known_hosts_path(self, fleet: FleetName) -> Path:
        return self.data_dir / "known_hosts" / fleet

    def ssh_dir(self) -> Path:
        return self.home / ".ssh"

    def ssh_config_file(self) -> Path:
        return self.ssh_dir() / "config"

    def ssh_config_d(self) -> Path:
        return self.ssh_dir() / "config.d"

    def fleet_ssh_config(self, fleet: FleetName) -> Path:
        return self.ssh_config_d() / f"kslauncher-{fleet}.conf"


@dataclass(frozen=True, slots=True, kw_only=True)
class SshHostEntry:
    """Minimum VM details needed to render ``~/.ssh/config.d/kslauncher-<fleet>.conf``."""

    name: VmName
    ip: IPv4Address | None
    ssh_users: tuple[UserName, ...]
    ssh_key: Path | None
    ssh_config: bool


def resolve_vm_ssh_key_path(
    vm: VmConfig,
    fleet: FleetName,
    *,
    paths: AccessPaths,
) -> tuple[Path | None, bool]:
    """Return ``(private_key_path, is_generated)`` for VM."""
    match vm.ssh_key:
        case None:
            return (None, False)
        case ExistingSshKey(private_key=priv):
            return (priv, False)
        case GeneratedSshKey():
            return (paths.generated_key_path(fleet), True)
        case _ as unreachable:
            assert_never(unreachable)


def resolve_live_ssh_key_path(
    fleet: FleetName,
    *,
    ssh_key: Path | None,
    ssh_key_generated: bool,
    paths: AccessPaths,
) -> Path | None:
    """Return the caller's private key for a VM from its libvirt metadata.

    The metadata has the path of whoever created the VM, and every user has a
    generated key of their own.
    """
    return paths.generated_key_path(fleet) if ssh_key_generated else ssh_key


def fleet_needs_generated_key(fleet: FleetConfig) -> bool:
    """Return True if any VM in FLEET uses ``ssh_key = "generate"``."""
    return any(isinstance(vm.ssh_key, GeneratedSshKey) for vm in fleet.vms.values())


def ensure_generated_ssh_key(
    runner: Runner,
    fleet: FleetName,
    *,
    paths: AccessPaths,
) -> Path:
    """Generate ``~/.local/share/kslauncher/keys/<fleet>/id_ed25519`` if missing."""
    key_dir = paths.key_dir(fleet)
    key_path = paths.generated_key_path(fleet)
    pub_path = paths.generated_pub_path(fleet)
    if key_path.is_file() and pub_path.is_file():
        return key_path

    key_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(key_dir, 0o700)
    if key_path.exists():
        key_path.unlink()
    if pub_path.exists():
        pub_path.unlink()

    runner(
        [
            "ssh-keygen",
            "-t",
            "ed25519",
            "-N",
            "",
            "-C",
            f"kslauncher-{fleet}",
            "-f",
            key_path,
        ],
        capture=True,
        check=True,
    )
    if key_path.exists():
        os.chmod(key_path, 0o600)
    return key_path


def entries_from_fleet(fleet: FleetConfig, *, paths: AccessPaths) -> tuple[SshHostEntry, ...]:
    """Build SSH config entries for every VM in a fleet TOML."""
    entries: list[SshHostEntry] = []
    for vm in fleet.vms.values():
        key_path, _ = resolve_vm_ssh_key_path(vm, fleet.name, paths=paths)
        entries.append(
            SshHostEntry(
                name=vm.name,
                ip=vm.ip,
                ssh_users=vm.ssh_users,
                ssh_key=key_path,
                ssh_config=vm.ssh_config,
            )
        )
    return tuple(entries)


def render_ssh_config(
    fleet: FleetName,
    entries: Sequence[SshHostEntry],
    *,
    paths: AccessPaths,
) -> str:
    """Render ``kslauncher-<fleet>.conf`` content for entries with ``ssh_config = True``."""
    known_hosts = paths.known_hosts_path(fleet)
    blocks: list[str] = []
    for entry in entries:
        if not entry.ssh_config or entry.ip is None or not entry.ssh_users:
            continue
        for index, user in enumerate(entry.ssh_users):
            host_alias = str(entry.name) if index == 0 else f"{entry.name}-{user}"
            lines = [
                f"Host {host_alias}",
                f"    Hostname {entry.ip}",
                f"    User {user}",
            ]
            if entry.ssh_key is not None:
                lines.append(f"    IdentityFile {entry.ssh_key}")
                lines.append("    IdentitiesOnly yes")
            lines.append("    StrictHostKeyChecking accept-new")
            lines.append(f"    UserKnownHostsFile {known_hosts}")
            blocks.append("\n".join(lines))

    if not blocks:
        return ""
    header = f"# Managed by kslauncher for fleet {fleet}\n\n"
    return header + "\n\n".join(blocks) + "\n"


def ensure_ssh_include(*, paths: AccessPaths) -> None:
    """Ensure ``~/.ssh/config.d/`` (0700) and ``Include config.d/*.conf`` at top of ``~/.ssh/config``."""
    ssh_dir = paths.ssh_dir()
    ssh_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(ssh_dir, 0o700)

    config_d = paths.ssh_config_d()
    config_d.mkdir(parents=True, exist_ok=True)
    os.chmod(config_d, 0o700)

    ssh_config = paths.ssh_config_file()
    if ssh_config.exists():
        existing = ssh_config.read_text(encoding="utf-8")
        lines = existing.splitlines()
        if any(line.strip() == INCLUDE_LINE for line in lines):
            return
        updated = f"{INCLUDE_LINE}\n\n{existing}" if existing.strip() else f"{INCLUDE_LINE}\n"
    else:
        updated = f"{INCLUDE_LINE}\n"

    ssh_config.write_text(updated, encoding="utf-8")
    os.chmod(ssh_config, 0o600)


def sync_fleet_ssh_config(
    fleet: FleetName,
    entries: Sequence[SshHostEntry],
    *,
    paths: AccessPaths,
) -> Path | None:
    """Write or remove ``~/.ssh/config.d/kslauncher-<fleet>.conf``."""
    content = render_ssh_config(fleet, entries, paths=paths)
    target = paths.fleet_ssh_config(fleet)
    if not content:
        if target.exists():
            target.unlink()
        return None

    ensure_ssh_include(paths=paths)
    paths.known_hosts_path(fleet).parent.mkdir(parents=True, exist_ok=True)
    # Leave an up-to-date file alone: a parallel ssh could read it half-written.
    if not target.is_file() or target.read_text(encoding="utf-8") != content:
        target.write_text(content, encoding="utf-8")
    os.chmod(target, 0o600)
    return target


def remove_known_hosts_entries(
    runner: Runner,
    known_hosts_path: Path,
    targets: Sequence[str],
) -> bool:
    """Remove plain or hashed entries matching TARGETS using ``ssh-keygen -R``."""
    if not known_hosts_path.is_file() or not targets:
        return False
    before = known_hosts_path.read_text(encoding="utf-8")
    for target in dict.fromkeys(targets):
        runner(
            ["ssh-keygen", "-R", target, "-f", known_hosts_path],
            capture=True,
            check=False,
        )
    backup = known_hosts_path.with_name(f"{known_hosts_path.name}.old")
    backup.unlink(missing_ok=True)
    after = known_hosts_path.read_text(encoding="utf-8") if known_hosts_path.is_file() else ""
    return after != before


def cleanup_fleet_access(
    runner: Runner,
    fleet: FleetName,
    *,
    removed_targets: Sequence[str],
    remaining_entries: Sequence[SshHostEntry],
    paths: AccessPaths,
) -> tuple[Path, ...]:
    """Update or remove fleet SSH config, known_hosts, and generated keys after ``rm``."""
    deleted: list[Path] = []
    known_hosts = paths.known_hosts_path(fleet)
    ssh_conf = paths.fleet_ssh_config(fleet)

    if remaining_entries:
        remove_known_hosts_entries(runner, known_hosts, removed_targets)
        if any(entry.ssh_config for entry in remaining_entries):
            sync_fleet_ssh_config(fleet, remaining_entries, paths=paths)
        elif ssh_conf.exists():
            ssh_conf.unlink()
            deleted.append(ssh_conf)
        return tuple(deleted)

    # Last VM in the fleet is gone: delete fleet SSH config, known_hosts, and generated keys.
    if ssh_conf.exists():
        ssh_conf.unlink()
        deleted.append(ssh_conf)
    if known_hosts.exists():
        known_hosts.unlink()
        deleted.append(known_hosts)
    key_dir = paths.key_dir(fleet)
    if key_dir.is_dir():
        for file_path in (paths.generated_key_path(fleet), paths.generated_pub_path(fleet)):
            if file_path.exists():
                file_path.unlink()
                deleted.append(file_path)
        with contextlib.suppress(OSError):
            key_dir.rmdir()
    return tuple(deleted)
