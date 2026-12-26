"""Typed schema, strict validation, and resolution for kslauncher.toml files.

This module is the single source of truth for the kslauncher configuration
schema: every allowed key, scope, type, built-in default, and validation rule
lives in the dataclasses below.

Merge precedence (highest wins):
    1. ``[vms.<name>]`` in the ``*kslauncher.toml`` fleet file
    2. ``[defaults]`` in the fleet file
    3. Built-in defaults on ``VmConfig``

Lists replace lower-level lists rather than appending. ``vars`` tables merge
key-by-key. Relative paths expand ``~`` and resolve against the fleet TOML
file's directory without dereferencing symlinks.
"""

from __future__ import annotations

import ipaddress
import os
import re
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, fields
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from types import MappingProxyType
from typing import Literal, NewType, NoReturn

from kslauncher.errors import BadInputError, NotFoundError

# ---------------------------------------------------------------------------
# Domain identifiers and schema models (single source of truth)
# ---------------------------------------------------------------------------

FleetName = NewType("FleetName", str)
VmName = NewType("VmName", str)
NetworkName = NewType("NetworkName", str)
SnapshotName = NewType("SnapshotName", str)
GroupName = NewType("GroupName", str)
UserName = NewType("UserName", str)

DiskBus = Literal["virtio", "sata", "scsi"]
BootMode = Literal["bios", "uefi"]


@dataclass(frozen=True, slots=True, kw_only=True)
class GeneratedSshKey:
    """Use a kslauncher-managed Ed25519 keypair generated per fleet on create."""


@dataclass(frozen=True, slots=True, kw_only=True)
class ExistingSshKey:
    """Use an existing SSH keypair on disk; secrets never live in TOML."""

    private_key: Path
    public_key: Path


type SshKeySpec = GeneratedSshKey | ExistingSshKey


@dataclass(frozen=True, slots=True, kw_only=True)
class NetworkConfig:
    """Fleet-owned libvirt NAT network declared under ``[network]``."""

    # Required
    name: NetworkName
    cidr: IPv4Network

    # Optional (gateway defaults to the first host address in cidr)
    gateway: IPv4Address
    domain: str | None = None
    dhcp_range: tuple[IPv4Address, IPv4Address] | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class VmConfig:
    """Fully resolved and validated configuration for one VM."""

    # Required (must be set in [defaults] or [vms.<name>])
    name: VmName
    kickstart: Path
    install_iso: Path
    os_variant: str

    # Optional — hardware & storage
    vcpus: int = 1  # >= 1
    ram: int = 2048  # MiB, >= 256
    disks: tuple[int, ...] = (20,)  # non-empty, each >= 1 GiB
    disk_bus: DiskBus = "virtio"
    storage_pool: str = "default"
    boot: BootMode = "bios"
    attach_install_iso: bool = False
    isos: tuple[Path, ...] = ()

    # Optional — networking (network defaults to [network].name when present)
    network: NetworkName = NetworkName("default")
    nic_pci_slot: int | None = None  # PCI bus 0 slot, 1..30 (q35 reserves 31)
    ip: IPv4Address | None = None  # allowed in [vms.<name>] only

    # Optional — SSH, Ansible & templates
    groups: tuple[GroupName, ...] = ()
    ssh_key: SshKeySpec | None = None
    ssh_users: tuple[UserName, ...] = ()
    ssh_config: bool = False
    virt_install_args: tuple[str, ...] = ()
    extra_args: tuple[str, ...] = ()
    vars: Mapping[str, object] = MappingProxyType({})


@dataclass(frozen=True, slots=True, kw_only=True)
class FleetConfig:
    """Fully resolved and validated fleet configuration."""

    name: FleetName
    source: Path
    network: NetworkConfig | None
    vms: Mapping[VmName, VmConfig]


# ---------------------------------------------------------------------------
# Derived key sets, choices, and bounds
# ---------------------------------------------------------------------------

TOP_LEVEL_KEYS: frozenset[str] = frozenset({"fleet", "defaults", "network", "vms"})
NETWORK_KEYS: frozenset[str] = frozenset(f.name for f in fields(NetworkConfig))
VM_KEYS: frozenset[str] = frozenset(f.name for f in fields(VmConfig)) - {"name"}
DEFAULTS_KEYS: frozenset[str] = VM_KEYS - {"ip"}

DISK_BUSES: Mapping[str, DiskBus] = MappingProxyType(
    {"virtio": "virtio", "sata": "sata", "scsi": "scsi"}
)
BOOT_MODES: Mapping[str, BootMode] = MappingProxyType({"bios": "bios", "uefi": "uefi"})
RESERVED_VAR_NAMES: frozenset[str] = frozenset({"vm", "fleet"})
RESERVED_GROUP_NAMES: frozenset[str] = frozenset({"all", "ungrouped"})

_DISALLOWED_SHORT_FLAGS: frozenset[str] = frozenset(
    {"-n", "-r", "-w", "-l", "-x", "-f", "-c", "-b"}
)
_DISALLOWED_LONG_FLAGS: frozenset[str] = frozenset(
    {
        "--connect",
        "--name",
        "--disk",
        "--file",
        "--nodisks",
        "--network",
        "--nonetworks",
        "--bridge",
        "--location",
        "--cdrom",
        "--pxe",
        "--import",
        "--livecd",
        "--install",
        "--initrd-inject",
        "--extra-args",
        "--osinfo",
        "--os-variant",
        "--vcpu",
        "--vcpus",
        "--memory",
        "--ram",
        "--boot",
        "--metadata",
        "--autoconsole",
        "--noautoconsole",
        "--reboot",
        "--noreboot",
        "--wait",
        "--transient",
        "--unattended",
        "--print-xml",
        "--dry-run",
    }
)
DISALLOWED_VIRT_INSTALL_FLAGS: frozenset[str] = _DISALLOWED_SHORT_FLAGS | _DISALLOWED_LONG_FLAGS

FLEET_CONFIG_SUFFIX: str = "kslauncher.toml"
MIN_RAM_MIB: int = 256
MIN_PCI_SLOT: int = 1
MAX_PCI_SLOT: int = 30

_HOSTNAME_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}$")
_DOMAIN_RE = re.compile(
    r"^[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*$"
)
_SSH_USER_RE = re.compile(r"^[a-zA-Z0-9._-]+$")
_GROUP_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_-]*$")


# ---------------------------------------------------------------------------
# Path and discovery helpers
# ---------------------------------------------------------------------------


def is_fleet_config_file(path: Path) -> bool:
    """Return True if path's filename ends with ``kslauncher.toml``."""
    return path.name.endswith(FLEET_CONFIG_SUFFIX)


def derive_fleet_name(path: Path) -> FleetName:
    """Derive a fleet name from a ``*kslauncher.toml`` path."""
    abs_path = _abs_path(path)
    filename = abs_path.name
    if filename == FLEET_CONFIG_SUFFIX:
        candidate = abs_path.parent.name
    elif filename.endswith(FLEET_CONFIG_SUFFIX):
        candidate = filename[: -len(FLEET_CONFIG_SUFFIX)].rstrip("._-")
    else:
        raise BadInputError(f"{path}: expected a *{FLEET_CONFIG_SUFFIX} config file")

    if not _NAME_RE.fullmatch(candidate):
        raise BadInputError(
            f"{path}: derived fleet name {candidate!r} is invalid; set top-level fleet = ..."
        )
    return FleetName(candidate)


def discover_cwd_fleet_config(cwd: Path) -> Path:
    """Locate the single ``*kslauncher.toml`` file in CWD."""
    matches = sorted(
        _abs_path(entry)
        for entry in cwd.iterdir()
        if entry.is_file() and is_fleet_config_file(entry)
    )
    if not matches:
        raise NotFoundError(
            f"no *{FLEET_CONFIG_SUFFIX} file found in {cwd}; pass --fleet <path-or-name>"
        )
    if len(matches) > 1:
        names = ", ".join(match.name for match in matches)
        raise BadInputError(f"multiple fleet configs found in {cwd}: {names}; pass --fleet <path>")
    return matches[0]


def select_vms(fleet: FleetConfig, requested: Sequence[str]) -> tuple[VmConfig, ...]:
    """Return requested VMs from FLEET (or all VMs when REQUESTED is empty)."""
    if not requested:
        return tuple(fleet.vms.values())

    selected: list[VmConfig] = []
    seen: set[VmName] = set()
    missing: list[str] = []
    for raw_name in requested:
        vm_name = VmName(raw_name)
        vm = fleet.vms.get(vm_name)
        if vm is None:
            missing.append(raw_name)
        elif vm_name not in seen:
            seen.add(vm_name)
            selected.append(vm)

    if missing:
        available = ", ".join(fleet.vms)
        joined = ", ".join(missing)
        raise NotFoundError(f"VM(s) not in fleet {fleet.name!r}: {joined} (available: {available})")
    return tuple(selected)


# ---------------------------------------------------------------------------
# Public loader
# ---------------------------------------------------------------------------


def load_fleet_config(path: Path, *, check_paths: bool = True) -> FleetConfig:
    """Load and strictly validate a ``*kslauncher.toml`` fleet file.

    When CHECK_PATHS is True, verifies all referenced files exist and are
    readable.
    """
    abs_path = _abs_path(path)
    if not abs_path.exists():
        raise NotFoundError(f"config file not found: {path}")
    if not abs_path.is_file():
        raise BadInputError(f"config path is not a file: {path}")
    if not is_fleet_config_file(abs_path):
        raise BadInputError(f"{path}: expected a *{FLEET_CONFIG_SUFFIX} config file")

    document = _read_toml(abs_path)
    problems: list[str] = []
    base_dir = abs_path.parent

    for key in sorted(document.keys() - TOP_LEVEL_KEYS):
        problems.append(f"{key}: unknown top-level key")

    fleet_name = _parse_fleet_name(document.get("fleet"), path=abs_path, problems=problems)

    raw_defaults: dict[str, object] = {}
    defaults_vars: dict[str, object] = {}
    if "defaults" in document:
        candidate = document["defaults"]
        if not isinstance(candidate, dict):
            problems.append("defaults: must be a table [defaults]")
        else:
            raw_defaults = candidate
            defaults_vars = _validate_defaults(
                raw_defaults,
                base_dir=base_dir,
                check_paths=check_paths,
                problems=problems,
            )

    network: NetworkConfig | None = None
    if "network" in document:
        raw_network = document["network"]
        if not isinstance(raw_network, dict):
            problems.append("network: must be a table [network]")
        else:
            network = _parse_network(raw_network, problems=problems)

    raw_vms = document.get("vms")
    vms: dict[VmName, VmConfig] = {}
    if raw_vms is None:
        problems.append("vms: missing required [vms.<name>] table")
    elif not isinstance(raw_vms, dict):
        problems.append("vms: must be a table of [vms.<name>] entries")
    elif not raw_vms:
        problems.append("vms: must define at least one [vms.<name>] entry")
    else:
        for raw_name, raw_table in raw_vms.items():
            if not _HOSTNAME_LABEL_RE.fullmatch(raw_name) or raw_name.isdigit():
                problems.append(
                    f"[vms.{raw_name}]: VM name must be a lowercase hostname label containing "
                    "at least one letter (letters, digits, hyphens; 1-63 chars)"
                )
                continue
            if not isinstance(raw_table, dict):
                problems.append(f"[vms.{raw_name}]: must be a table")
                continue
            vm = _parse_vm(
                VmName(raw_name),
                raw_defaults=raw_defaults,
                defaults_vars=defaults_vars,
                raw_vm=raw_table,
                fleet_network=network,
                base_dir=base_dir,
                check_paths=check_paths,
                problems=problems,
            )
            if vm is not None:
                vms[vm.name] = vm

    if problems or fleet_name is None:
        _raise_validation_errors(abs_path, list(dict.fromkeys(problems)))

    return FleetConfig(
        name=fleet_name,
        source=abs_path,
        network=network,
        vms=MappingProxyType(vms),
    )


# ---------------------------------------------------------------------------
# Section parsers
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class _OptionalVmFields:
    vcpus: int
    ram: int
    disks: tuple[int, ...]
    disk_bus: DiskBus
    storage_pool: str
    boot: BootMode
    attach_install_iso: bool
    isos: tuple[Path, ...]
    network: NetworkName
    nic_pci_slot: int | None
    groups: tuple[GroupName, ...]
    ssh_key: SshKeySpec | None
    ssh_users: tuple[UserName, ...]
    ssh_users_had_error: bool
    ssh_config: bool
    virt_install_args: tuple[str, ...]
    extra_args: tuple[str, ...]


def _parse_optional_vm_fields(
    p: _SectionParser,
    *,
    default_network: NetworkName,
    label_for: Callable[[str], str],
    problems: list[str],
) -> _OptionalVmFields:
    vcpus = p.integer("vcpus", default=1, minimum=1)
    ram = p.integer("ram", default=2048, minimum=MIN_RAM_MIB)
    disks = p.disks("disks", default=(20,))
    disk_bus = p.choice("disk_bus", DISK_BUSES, default="virtio")
    storage_pool = p.text("storage_pool", default="default")
    boot = p.choice("boot", BOOT_MODES, default="bios")
    attach_install_iso = p.flag("attach_install_iso", default=False)
    isos = p.paths("isos")

    raw_net = p.opt_text("network")
    if raw_net is None:
        network = default_network
    elif not _NAME_RE.fullmatch(raw_net):
        problems.append(f"{label_for('network')}: invalid libvirt network name {raw_net!r}")
        network = default_network
    else:
        network = NetworkName(raw_net)

    nic_pci_slot = p.opt_integer("nic_pci_slot", minimum=MIN_PCI_SLOT, maximum=MAX_PCI_SLOT)
    groups = tuple(
        GroupName(g)
        for g in p.validated_list(
            "groups",
            pattern=_GROUP_RE,
            description="a valid Ansible group name",
            disallowed=RESERVED_GROUP_NAMES,
        )
    )
    ssh_key = p.ssh_key("ssh_key")

    before_users = len(problems)
    ssh_users = tuple(
        UserName(u)
        for u in p.validated_list(
            "ssh_users", pattern=_SSH_USER_RE, description="a valid SSH username"
        )
    )
    ssh_users_had_error = len(problems) > before_users

    ssh_config = p.flag("ssh_config", default=False)
    virt_install_args = p.virt_install_args("virt_install_args")
    extra_args = p.text_list("extra_args")

    return _OptionalVmFields(
        vcpus=vcpus,
        ram=ram,
        disks=disks,
        disk_bus=disk_bus,
        storage_pool=storage_pool,
        boot=boot,
        attach_install_iso=attach_install_iso,
        isos=isos,
        network=network,
        nic_pci_slot=nic_pci_slot,
        groups=groups,
        ssh_key=ssh_key,
        ssh_users=ssh_users,
        ssh_users_had_error=ssh_users_had_error,
        ssh_config=ssh_config,
        virt_install_args=virt_install_args,
        extra_args=extra_args,
    )


def _validate_defaults(
    raw_defaults: Mapping[str, object],
    *,
    base_dir: Path,
    check_paths: bool,
    problems: list[str],
) -> dict[str, object]:
    """Validate every key present in ``[defaults]`` even if all VMs override it."""
    for key in sorted(raw_defaults.keys() - DEFAULTS_KEYS):
        if key == "ip":
            problems.append("[defaults] ip: only allowed under [vms.<name>], not [defaults]")
        else:
            problems.append(f"[defaults] {key}: unknown key")

    def label_for(key: str) -> str:
        return f"[defaults] {key}"

    p = _SectionParser(raw_defaults, base_dir=base_dir, problems=problems, label_for=label_for)
    kickstart = p.opt_path("kickstart")
    install_iso = p.opt_path("install_iso")
    p.opt_text("os_variant")
    opt = _parse_optional_vm_fields(
        p, default_network=NetworkName("default"), label_for=label_for, problems=problems
    )

    if check_paths:
        _check_optional_paths(
            kickstart=kickstart,
            install_iso=install_iso,
            isos=opt.isos,
            ssh_key=opt.ssh_key,
            label_for=label_for,
            problems=problems,
        )

    return _parse_vars(raw_defaults.get("vars"), label="[defaults] vars", problems=problems)


def _parse_network(table: dict[str, object], *, problems: list[str]) -> NetworkConfig | None:
    start_count = len(problems)
    for key in sorted(table.keys() - NETWORK_KEYS):
        problems.append(f"[network] {key}: unknown key")

    p = _SectionParser(
        table, base_dir=Path("."), problems=problems, label_for=lambda k: f"[network] {k}"
    )

    raw_name = p.req_text("name")
    name: NetworkName | None = None
    if raw_name is not None:
        if not _NAME_RE.fullmatch(raw_name):
            problems.append("[network] name: must be a valid libvirt network name")
        else:
            name = NetworkName(raw_name)

    cidr: IPv4Network | None = None
    raw_cidr = p.req_text("cidr")
    if raw_cidr is not None:
        try:
            parsed_net = ipaddress.ip_network(raw_cidr, strict=True)
        except ValueError:
            problems.append(f"[network] cidr: invalid IPv4 CIDR {raw_cidr!r}")
        else:
            if not isinstance(parsed_net, IPv4Network):
                problems.append(f"[network] cidr: must be an IPv4 CIDR, got {raw_cidr!r}")
            elif parsed_net.prefixlen > 30:
                problems.append(
                    f"[network] cidr: prefix length must be <= 30 to allow host addresses, "
                    f"got {raw_cidr!r}"
                )
            else:
                cidr = parsed_net

    domain = p.opt_text("domain")
    if domain is not None and not _DOMAIN_RE.fullmatch(domain):
        problems.append("[network] domain: must be a valid DNS domain name")
        domain = None

    gateway: IPv4Address | None = None
    if "gateway" not in table:
        if cidr is not None:
            gateway = next(cidr.hosts())
    else:
        gateway = p.ipv4("gateway")
        if gateway is not None and cidr is not None:
            if gateway not in cidr:
                problems.append(f"[network] gateway: {gateway} is outside {cidr}")
            elif gateway in (cidr.network_address, cidr.broadcast_address):
                problems.append(
                    f"[network] gateway: {gateway} cannot be the network or broadcast address"
                )

    dhcp_range: tuple[IPv4Address, IPv4Address] | None = None
    if "dhcp_range" in table:
        raw_dhcp = table["dhcp_range"]
        if not isinstance(raw_dhcp, list) or len(raw_dhcp) != 2:
            problems.append("[network] dhcp_range: must be a 2-element list [start_ip, end_ip]")
        else:
            items: list[object] = raw_dhcp
            start_ip = _parse_ipv4(items[0], label="[network] dhcp_range[0]", problems=problems)
            end_ip = _parse_ipv4(items[1], label="[network] dhcp_range[1]", problems=problems)
            if start_ip is not None and end_ip is not None:
                if start_ip > end_ip:
                    problems.append(
                        f"[network] dhcp_range: start {start_ip} must be <= end {end_ip}"
                    )
                if cidr is not None:
                    for bound, addr in (("start", start_ip), ("end", end_ip)):
                        if addr not in cidr:
                            problems.append(
                                f"[network] dhcp_range: {bound} {addr} is outside {cidr}"
                            )
                        elif addr in (cidr.network_address, cidr.broadcast_address):
                            problems.append(
                                f"[network] dhcp_range: {bound} {addr} cannot be the "
                                "network or broadcast address"
                            )
                    if gateway is not None and start_ip <= gateway <= end_ip:
                        problems.append(
                            f"[network] dhcp_range: range {start_ip}-{end_ip} must not include "
                            f"gateway {gateway}"
                        )
                dhcp_range = (start_ip, end_ip)

    if len(problems) > start_count or name is None or cidr is None or gateway is None:
        return None
    return NetworkConfig(
        name=name,
        cidr=cidr,
        gateway=gateway,
        domain=domain,
        dhcp_range=dhcp_range,
    )


def _parse_vm(
    name: VmName,
    *,
    raw_defaults: Mapping[str, object],
    defaults_vars: Mapping[str, object],
    raw_vm: Mapping[str, object],
    fleet_network: NetworkConfig | None,
    base_dir: Path,
    check_paths: bool,
    problems: list[str],
) -> VmConfig | None:
    section = f"[vms.{name}]"
    start_count = len(problems)

    for key in sorted(raw_vm.keys() - VM_KEYS):
        problems.append(f"{section} {key}: unknown key")

    merged: dict[str, object] = {
        **{k: v for k, v in raw_defaults.items() if k in DEFAULTS_KEYS and k != "vars"},
        **{k: v for k, v in raw_vm.items() if k in VM_KEYS and k != "vars"},
    }
    vm_vars = _parse_vars(raw_vm.get("vars"), label=f"{section} vars", problems=problems)
    merged_vars = MappingProxyType({**defaults_vars, **vm_vars})

    def label_for(key: str) -> str:
        origin = "[defaults]" if key not in raw_vm and key in raw_defaults else section
        return f"{origin} {key}"

    p = _SectionParser(merged, base_dir=base_dir, problems=problems, label_for=label_for)

    kickstart = p.req_path("kickstart")
    install_iso = p.req_path("install_iso")
    os_variant = p.req_text("os_variant")

    default_net = fleet_network.name if fleet_network is not None else NetworkName("default")
    opt = _parse_optional_vm_fields(
        p, default_network=default_net, label_for=label_for, problems=problems
    )
    ip = p.ipv4("ip") if "ip" in merged else None

    if opt.ssh_config:
        if not opt.ssh_users and not opt.ssh_users_had_error:
            problems.append(f"{section} ssh_config: requires non-empty ssh_users")
        if ip is None:
            problems.append(f"{section} ssh_config: requires a static ip on {section}")

    if check_paths:
        _check_optional_paths(
            kickstart=kickstart,
            install_iso=install_iso,
            isos=opt.isos,
            ssh_key=opt.ssh_key,
            label_for=label_for,
            problems=problems,
        )

    if (
        len(problems) > start_count
        or kickstart is None
        or install_iso is None
        or os_variant is None
    ):
        return None

    return VmConfig(
        name=name,
        kickstart=kickstart,
        install_iso=install_iso,
        os_variant=os_variant,
        vcpus=opt.vcpus,
        ram=opt.ram,
        disks=opt.disks,
        disk_bus=opt.disk_bus,
        storage_pool=opt.storage_pool,
        boot=opt.boot,
        attach_install_iso=opt.attach_install_iso,
        isos=opt.isos,
        network=opt.network,
        nic_pci_slot=opt.nic_pci_slot,
        ip=ip,
        groups=opt.groups,
        ssh_key=opt.ssh_key,
        ssh_users=opt.ssh_users,
        ssh_config=opt.ssh_config,
        virt_install_args=opt.virt_install_args,
        extra_args=opt.extra_args,
        vars=merged_vars,
    )


def _check_optional_paths(
    *,
    kickstart: Path | None,
    install_iso: Path | None,
    isos: tuple[Path, ...],
    ssh_key: SshKeySpec | None,
    label_for: Callable[[str], str],
    problems: list[str],
) -> None:
    if kickstart is not None:
        _check_readable_file(kickstart, label=label_for("kickstart"), problems=problems)
    if install_iso is not None:
        _check_readable_file(install_iso, label=label_for("install_iso"), problems=problems)
    for index, iso_path in enumerate(isos):
        _check_readable_file(iso_path, label=f"{label_for('isos')}[{index}]", problems=problems)
    if isinstance(ssh_key, ExistingSshKey):
        _check_readable_file(ssh_key.private_key, label=label_for("ssh_key"), problems=problems)
        _check_readable_file(
            ssh_key.public_key, label=f"{label_for('ssh_key')} (.pub)", problems=problems
        )


# ---------------------------------------------------------------------------
# Internal table parser and primitives
# ---------------------------------------------------------------------------


class _SectionParser:
    """Typed field extractor that records validation errors into PROBLEMS."""

    def __init__(
        self,
        table: Mapping[str, object],
        *,
        base_dir: Path,
        problems: list[str],
        label_for: Callable[[str], str],
    ) -> None:
        self._table = table
        self._base_dir = base_dir
        self._problems = problems
        self._label_for = label_for

    def req_text(self, key: str) -> str | None:
        if key not in self._table:
            self._problems.append(f"{self._label_for(key)}: missing required key")
            return None
        return self.opt_text(key)

    def text(self, key: str, *, default: str) -> str:
        value = self.opt_text(key)
        return default if value is None else value

    def opt_text(self, key: str) -> str | None:
        if key not in self._table:
            return None
        raw = self._table[key]
        if not isinstance(raw, str) or not raw.strip():
            self._problems.append(f"{self._label_for(key)}: must be a non-empty string")
            return None
        return raw

    def req_path(self, key: str) -> Path | None:
        if key not in self._table:
            self._problems.append(f"{self._label_for(key)}: missing required key")
            return None
        return self.opt_path(key)

    def opt_path(self, key: str) -> Path | None:
        if key not in self._table:
            return None
        raw = self._table[key]
        if not isinstance(raw, str) or not raw.strip():
            self._problems.append(f"{self._label_for(key)}: must be a non-empty file path string")
            return None
        return _resolve_path(
            raw, base_dir=self._base_dir, label=self._label_for(key), problems=self._problems
        )

    def flag(self, key: str, *, default: bool) -> bool:
        if key not in self._table:
            return default
        raw = self._table[key]
        if not isinstance(raw, bool):
            self._problems.append(f"{self._label_for(key)}: must be a boolean")
            return default
        return raw

    def integer(
        self,
        key: str,
        *,
        default: int,
        minimum: int,
        maximum: int | None = None,
    ) -> int:
        value = self.opt_integer(key, minimum=minimum, maximum=maximum)
        return default if value is None else value

    def opt_integer(
        self,
        key: str,
        *,
        minimum: int,
        maximum: int | None = None,
    ) -> int | None:
        if key not in self._table:
            return None
        raw = self._table[key]
        if isinstance(raw, bool) or not isinstance(raw, int):
            self._problems.append(f"{self._label_for(key)}: must be an integer")
            return None
        if raw < minimum:
            self._problems.append(f"{self._label_for(key)}: must be >= {minimum}, got {raw}")
            return None
        if maximum is not None and raw > maximum:
            self._problems.append(f"{self._label_for(key)}: must be <= {maximum}, got {raw}")
            return None
        return raw

    def choice[T](self, key: str, choices: Mapping[str, T], *, default: T) -> T:
        if key not in self._table:
            return default
        raw = self._table[key]
        if isinstance(raw, str) and raw in choices:
            return choices[raw]
        allowed = ", ".join(sorted(choices))
        self._problems.append(f"{self._label_for(key)}: must be one of {allowed}, got {raw!r}")
        return default

    def disks(self, key: str, *, default: tuple[int, ...]) -> tuple[int, ...]:
        if key not in self._table:
            return default
        raw = self._table[key]
        if not isinstance(raw, list) or not raw:
            self._problems.append(
                f"{self._label_for(key)}: must be a non-empty list of positive integer GiB sizes"
            )
            return default
        items: list[object] = raw
        sizes: list[int] = []
        for index, item in enumerate(items):
            if isinstance(item, bool) or not isinstance(item, int) or item < 1:
                self._problems.append(
                    f"{self._label_for(key)}[{index}]: must be a positive integer GiB size"
                )
            else:
                sizes.append(item)
        return tuple(sizes)

    def paths(self, key: str) -> tuple[Path, ...]:
        if key not in self._table:
            return ()
        raw = self._table[key]
        if not isinstance(raw, list):
            self._problems.append(f"{self._label_for(key)}: must be a list of file path strings")
            return ()
        items: list[object] = raw
        result: list[Path] = []
        for index, item in enumerate(items):
            item_label = f"{self._label_for(key)}[{index}]"
            if not isinstance(item, str) or not item.strip():
                self._problems.append(f"{item_label}: must be a non-empty file path string")
            else:
                resolved = _resolve_path(
                    item, base_dir=self._base_dir, label=item_label, problems=self._problems
                )
                if resolved is not None:
                    result.append(resolved)
        return tuple(result)

    def text_list(self, key: str) -> tuple[str, ...]:
        if key not in self._table:
            return ()
        raw = self._table[key]
        if not isinstance(raw, list):
            self._problems.append(f"{self._label_for(key)}: must be a list of strings")
            return ()
        items: list[object] = raw
        result: list[str] = []
        for index, item in enumerate(items):
            if not isinstance(item, str) or not item.strip():
                self._problems.append(
                    f"{self._label_for(key)}[{index}]: must be a non-empty string"
                )
            else:
                result.append(item)
        return tuple(result)

    def validated_list(
        self,
        key: str,
        *,
        pattern: re.Pattern[str],
        description: str,
        disallowed: frozenset[str] = frozenset(),
    ) -> tuple[str, ...]:
        values = self.text_list(key)
        seen: set[str] = set()
        valid: list[str] = []
        for index, value in enumerate(values):
            if not pattern.fullmatch(value):
                self._problems.append(
                    f"{self._label_for(key)}[{index}]: must be {description}, got {value!r}"
                )
            elif value in disallowed:
                self._problems.append(
                    f"{self._label_for(key)}[{index}]: {value!r} is a reserved name"
                )
            elif value in seen:
                self._problems.append(f"{self._label_for(key)}[{index}]: duplicate value {value!r}")
            else:
                seen.add(value)
                valid.append(value)
        return tuple(valid)

    def ipv4(self, key: str) -> IPv4Address | None:
        return _parse_ipv4(self._table[key], label=self._label_for(key), problems=self._problems)

    def ssh_key(self, key: str) -> SshKeySpec | None:
        if key not in self._table:
            return None
        raw = self._table[key]
        if not isinstance(raw, str) or not raw.strip():
            self._problems.append(
                f"{self._label_for(key)}: must be 'generate' or a path to an SSH private key"
            )
            return None
        if raw == "generate":
            return GeneratedSshKey()
        private_key = _resolve_path(
            raw, base_dir=self._base_dir, label=self._label_for(key), problems=self._problems
        )
        if private_key is None:
            return None
        return ExistingSshKey(
            private_key=private_key,
            public_key=private_key.with_name(f"{private_key.name}.pub"),
        )

    def virt_install_args(self, key: str) -> tuple[str, ...]:
        values = self.text_list(key)
        for arg in values:
            blocked = _match_disallowed_virt_install_flag(arg)
            if blocked is not None:
                self._problems.append(
                    f"{self._label_for(key)}: {arg!r} ({blocked}) is managed by kslauncher "
                    "and cannot be passed in virt_install_args"
                )
        return values


def _match_disallowed_virt_install_flag(arg: str) -> str | None:
    """Return the matched disallowed flag if ARG targets a kslauncher-managed option."""
    flag = arg.split("=", 1)[0]
    if flag.startswith("--"):
        if flag in _DISALLOWED_LONG_FLAGS:
            return flag
        if len(flag) >= 4:
            for disallowed in sorted(_DISALLOWED_LONG_FLAGS):
                if disallowed.startswith(flag):
                    return disallowed
        return None
    if flag.startswith("-") and len(flag) >= 2 and flag[:2] in _DISALLOWED_SHORT_FLAGS:
        return flag[:2]
    return None


def _abs_path(path: Path) -> Path:
    """Return an absolute normalized path without dereferencing symlinks."""
    return Path(os.path.abspath(path))


def _read_toml(path: Path) -> dict[str, object]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BadInputError(f"cannot read {path}: {exc.strerror}") from exc
    except UnicodeDecodeError as exc:
        raise BadInputError(f"{path}: file is not valid UTF-8: {exc}") from exc
    try:
        parsed: dict[str, object] = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise BadInputError(f"{path}: invalid TOML: {exc}") from exc
    return parsed


def _raise_validation_errors(source: Path, problems: Sequence[str]) -> NoReturn:
    lines = [f"{source} is invalid:", *(f"    {problem}" for problem in problems)]
    raise BadInputError("\n".join(lines))


def _parse_fleet_name(raw: object, *, path: Path, problems: list[str]) -> FleetName | None:
    if raw is None:
        try:
            return derive_fleet_name(path)
        except BadInputError as exc:
            problems.append(str(exc))
            return None
    if not isinstance(raw, str) or not _NAME_RE.fullmatch(raw):
        problems.append(
            "fleet: must be a non-empty name starting with a letter or digit "
            "(letters, digits, '.', '_', '-')"
        )
        return None
    return FleetName(raw)


def _parse_vars(raw: object, *, label: str, problems: list[str]) -> dict[str, object]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        problems.append(f"{label}: must be a table")
        return {}
    for key in sorted(raw.keys() & RESERVED_VAR_NAMES):
        problems.append(f"{label}.{key}: reserved template variable name")
    return dict(raw)


def _parse_ipv4(raw: object, *, label: str, problems: list[str]) -> IPv4Address | None:
    if not isinstance(raw, str):
        problems.append(f"{label}: must be an IPv4 address string")
        return None
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        problems.append(f"{label}: invalid IPv4 address {raw!r}")
        return None
    if not isinstance(addr, IPv4Address):
        problems.append(f"{label}: must be an IPv4 address, got {raw!r}")
        return None
    return addr


def _resolve_path(
    raw: str,
    *,
    base_dir: Path,
    label: str,
    problems: list[str],
) -> Path | None:
    if "\x00" in raw:
        problems.append(f"{label}: path must not contain NUL bytes")
        return None
    try:
        expanded = Path(raw).expanduser()
    except RuntimeError as exc:
        problems.append(f"{label}: cannot expand path {raw!r}: {exc}")
        return None
    if expanded.is_absolute():
        return _abs_path(expanded)
    return _abs_path(base_dir / expanded)


def _check_readable_file(path: Path, *, label: str, problems: list[str]) -> None:
    try:
        exists = path.exists()
        is_file = path.is_file() if exists else False
        readable = os.access(path, os.R_OK) if is_file else False
    except OSError as exc:
        problems.append(f"{label}: cannot access {path}: {exc.strerror}")
        return
    if not exists:
        problems.append(f"{label}: file not found: {path}")
    elif not is_file:
        problems.append(f"{label}: not a regular file: {path}")
    elif not readable:
        problems.append(f"{label}: file is not readable: {path}")
