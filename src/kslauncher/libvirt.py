"""Libvirt (``qemu:///system``) wrappers, XML metadata, networks, and VM lifecycle."""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from ipaddress import IPv4Address
from pathlib import Path
from typing import Protocol

from kslauncher.config import (
    BootMode,
    FleetConfig,
    FleetName,
    GroupName,
    NetworkConfig,
    NetworkName,
    UserName,
    VmConfig,
    VmName,
)
from kslauncher.errors import BadInputError, ExecutionError, MissingPrerequisiteError
from kslauncher.preflight import LIBVIRT_URI, HostEnv, virsh
from kslauncher.process import Clock, Runner
from kslauncher.snapshots import (
    SnapshotDisk,
    SnapshotInfo,
    collect_source_chain,
    list_snapshots,
    qemu_img_backing_chain,
    resolve_volume_backing_chain,
)

METADATA_NS = "urn:kslauncher:1"
METADATA_KEY = "kslauncher"

_IPV4_CIDR_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})/\d{1,2}\b")
_FATAL_INSTALL_STATES = frozenset({"paused", "crashed", "pmsuspended"})
DEFAULT_WAIT_TIMEOUT_SECONDS = 3600.0
DEFAULT_BOOT_WAIT_TIMEOUT_SECONDS = 300.0


class PortProbe(Protocol):
    """Callable checking whether a TCP port accepts connections (injectable in tests)."""

    def __call__(self, host: str, port: int, timeout: float, /) -> bool: ...


def tcp_port_open(host: str, port: int, timeout: float) -> bool:
    """Return True if HOST:PORT accepts a TCP connection within TIMEOUT seconds."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


@dataclass(frozen=True, slots=True, kw_only=True)
class VmMetadata:
    """Metadata stamped onto every kslauncher-managed libvirt VM."""

    fleet: FleetName
    source: Path
    network: NetworkName
    managed_network: NetworkName | None
    ip: IPv4Address | None
    groups: tuple[GroupName, ...]
    ssh_users: tuple[UserName, ...]
    ssh_key: Path | None
    ssh_key_generated: bool
    ssh_config: bool
    volumes: tuple[Path, ...]
    boot: BootMode = "bios"


@dataclass(frozen=True, slots=True, kw_only=True)
class NetworkMetadata:
    """Metadata stamped onto every kslauncher-managed libvirt network."""

    fleet: FleetName
    source: Path


@dataclass(frozen=True, slots=True, kw_only=True)
class ManagedVm:
    """A libvirt domain together with its parsed kslauncher metadata."""

    name: VmName
    metadata: VmMetadata


@dataclass(frozen=True, slots=True, kw_only=True)
class VmVolumePlan:
    """Volumes discovered on a VM for deletion summaries."""

    managed_volumes: tuple[Path, ...]
    extra_volumes: tuple[Path, ...]
    memory_files: tuple[Path, ...]
    cdrom_paths: tuple[Path, ...]
    warnings: tuple[str, ...] = ()

    @property
    def all_deletable(self) -> tuple[Path, ...]:
        seen: set[Path] = set()
        ordered: list[Path] = []
        for path in (*self.managed_volumes, *self.extra_volumes, *self.memory_files):
            if path not in seen:
                seen.add(path)
                ordered.append(path)
        return tuple(ordered)


# ---------------------------------------------------------------------------
# Path comparison & pre-create host checks
# ---------------------------------------------------------------------------


def same_config_path(first: Path, second: Path) -> bool:
    """Return True if FIRST and SECOND refer to the same config file (handling symlinks)."""
    if first == second:
        return True
    try:
        if first.exists() and second.exists():
            return os.path.samefile(first, second)
    except OSError:
        pass
    return Path(os.path.abspath(first)) == Path(os.path.abspath(second))


def validate_create_prerequisites(
    runner: Runner,
    fleet: FleetConfig,
    targets: Sequence[VmConfig],
    *,
    host: HostEnv,
) -> None:
    """Verify storage pools, pre-existing networks, and os_variants exist before mutations."""
    problems: list[str] = []

    pools = dict.fromkeys(vm.storage_pool for vm in targets)
    for pool in pools:
        res = virsh(runner, "pool-info", pool, check=False)
        if res.returncode != 0:
            problems.append(f"storage pool {pool!r} does not exist in {LIBVIRT_URI}")
            continue
        state = ""
        for line in res.stdout.splitlines():
            if line.lower().startswith("state:"):
                state = line.split(":", 1)[1].strip().lower()
                break
        if state and state != "running":
            problems.append(f"storage pool {pool!r} is not running (state: {state})")

    fleet_net_name = fleet.network.name if fleet.network is not None else None
    external_nets = dict.fromkeys(
        vm.network for vm in targets if fleet_net_name is None or vm.network != fleet_net_name
    )
    for net in external_nets:
        res = virsh(runner, "net-info", str(net), check=False)
        if res.returncode != 0:
            problems.append(f"libvirt network {net!r} does not exist in {LIBVIRT_URI}")

    variants = dict.fromkeys(vm.os_variant for vm in targets)
    for variant in variants:
        if variant == "generic" or "=" in variant:
            continue
        res = runner(
            ["osinfo-query", "--fields=short-id", "os", f"short-id={variant}"],
            capture=True,
            check=False,
        )
        found = res.returncode == 0 and any(
            line.strip() == variant for line in res.stdout.splitlines()
        )
        if not found:
            if res.returncode not in (0, 1) and res.stderr.strip():
                problems.append(f"osinfo-query failed for {variant!r}: {res.stderr.strip()}")
            else:
                problems.append(
                    f"unknown os_variant {variant!r} (run `osinfo-query os` for valid values)"
                )

    if problems:
        lines = ["pre-create checks failed:", *(f"    {p}" for p in problems)]
        raise MissingPrerequisiteError("\n".join(lines))


# ---------------------------------------------------------------------------
# Metadata XML serialization & parsing
# ---------------------------------------------------------------------------


def build_vm_metadata_xml(meta: VmMetadata) -> str:
    """Serialize VmMetadata into the XML fragment passed to ``virsh metadata --set``."""
    root = ET.Element("vm")
    _add_text_child(root, "fleet", str(meta.fleet))
    _add_text_child(root, "source", str(meta.source))
    _add_text_child(root, "network", str(meta.network))
    if meta.managed_network is not None:
        _add_text_child(root, "managed_network", str(meta.managed_network))
    if meta.ip is not None:
        _add_text_child(root, "ip", str(meta.ip))
    _add_text_child(root, "ssh_key_generated", "true" if meta.ssh_key_generated else "false")
    _add_text_child(root, "ssh_config", "true" if meta.ssh_config else "false")
    _add_text_child(root, "boot", meta.boot)
    if meta.ssh_key is not None:
        _add_text_child(root, "ssh_key", str(meta.ssh_key))

    groups_el = ET.SubElement(root, "groups")
    for group in meta.groups:
        _add_text_child(groups_el, "group", str(group))

    users_el = ET.SubElement(root, "ssh_users")
    for user in meta.ssh_users:
        _add_text_child(users_el, "user", str(user))

    volumes_el = ET.SubElement(root, "volumes")
    for volume in meta.volumes:
        _add_text_child(volumes_el, "volume", str(volume))

    return ET.tostring(root, encoding="unicode")


def parse_vm_metadata_xml(xml_text: str) -> VmMetadata | None:
    """Parse kslauncher VM metadata XML returned by ``virsh metadata``."""
    root = _parse_xml_or_none(xml_text)
    if root is None:
        return None

    fleet_text = _child_text(root, "fleet")
    source_text = _child_text(root, "source")
    network_text = _child_text(root, "network")
    if not fleet_text or not source_text or not network_text:
        return None

    managed_net_text = _child_text(root, "managed_network")
    ip_text = _child_text(root, "ip")
    parsed_ip: IPv4Address | None = None
    if ip_text:
        try:
            addr = ipaddress.ip_address(ip_text)
            if isinstance(addr, IPv4Address):
                parsed_ip = addr
        except ValueError:
            parsed_ip = None

    ssh_key_text = _child_text(root, "ssh_key")
    ssh_key_generated = _child_text(root, "ssh_key_generated") == "true"
    ssh_config = _child_text(root, "ssh_config") == "true"
    boot_text = _child_text(root, "boot")
    boot: BootMode = "uefi" if boot_text == "uefi" else "bios"

    groups = tuple(GroupName(v) for v in _nested_texts(root, "groups", "group"))
    ssh_users = tuple(UserName(v) for v in _nested_texts(root, "ssh_users", "user"))
    volumes = tuple(Path(v) for v in _nested_texts(root, "volumes", "volume"))

    return VmMetadata(
        fleet=FleetName(fleet_text),
        source=Path(source_text),
        network=NetworkName(network_text),
        managed_network=NetworkName(managed_net_text) if managed_net_text else None,
        ip=parsed_ip,
        groups=groups,
        ssh_users=ssh_users,
        ssh_key=Path(ssh_key_text) if ssh_key_text else None,
        ssh_key_generated=ssh_key_generated,
        ssh_config=ssh_config,
        volumes=volumes,
        boot=boot,
    )


def parse_network_metadata_from_xml(network_xml: str) -> NetworkMetadata | None:
    """Extract kslauncher metadata from a libvirt network XML document."""
    root = _parse_xml_or_none(network_xml)
    if root is None:
        return None

    metadata_el = root.find("metadata")
    if metadata_el is None:
        return None

    for child in metadata_el:
        if child.tag == f"{{{METADATA_NS}}}network":
            fleet_text = _child_text(child, "fleet")
            source_text = _child_text(child, "source")
            if fleet_text and source_text:
                return NetworkMetadata(fleet=FleetName(fleet_text), source=Path(source_text))
    return None


# ---------------------------------------------------------------------------
# Domain queries & metadata commands
# ---------------------------------------------------------------------------


def list_all_domains(runner: Runner) -> tuple[VmName, ...]:
    """Return every defined libvirt domain name in ``qemu:///system``."""
    res = virsh(runner, "list", "--all", "--name")
    return tuple(VmName(line.strip()) for line in res.stdout.splitlines() if line.strip())


def domain_exists(runner: Runner, vm_name: VmName) -> bool:
    """Return True if VM_NAME exists in ``qemu:///system``."""
    return virsh(runner, "dominfo", str(vm_name), check=False).returncode == 0


def domain_state(runner: Runner, vm_name: VmName) -> str:
    """Return the trimmed libvirt state string (e.g. ``running``, ``shut off``)."""
    return virsh(runner, "domstate", str(vm_name)).stdout.strip()


def domain_dumpxml(runner: Runner, vm_name: VmName) -> str:
    """Return the libvirt domain XML for VM_NAME."""
    return virsh(runner, "dumpxml", str(vm_name)).stdout


def read_vm_metadata(runner: Runner, vm_name: VmName) -> VmMetadata | None:
    """Read kslauncher metadata for VM_NAME, or return None if untagged."""
    res = virsh(runner, "metadata", str(vm_name), "--uri", METADATA_NS, "--config", check=False)
    if res.returncode != 0:
        return None
    return parse_vm_metadata_xml(res.stdout)


def stamp_vm_metadata(runner: Runner, vm_name: VmName, meta: VmMetadata) -> None:
    """Stamp kslauncher metadata onto a newly created VM (persistent config and live if active)."""
    _write_vm_metadata(
        runner,
        vm_name,
        meta,
        error_prefix=(
            f"VM {vm_name!r} was created by virt-install, but stamping kslauncher metadata failed; "
            f"clean up {vm_name!r} manually with Virt Manager or `virsh --connect {LIBVIRT_URI} "
            f"undefine {vm_name}`."
        ),
    )


def restamp_vm_metadata(runner: Runner, vm_name: VmName, meta: VmMetadata) -> None:
    """Update kslauncher metadata on an existing VM (e.g. when adopting a moved config path)."""
    _write_vm_metadata(
        runner,
        vm_name,
        meta,
        error_prefix=(
            f"failed to update kslauncher metadata on existing VM {vm_name!r}; "
            "the VM was left untouched—fix the issue and re-run `kslauncher create` to retry."
        ),
    )


def _write_vm_metadata(
    runner: Runner,
    vm_name: VmName,
    meta: VmMetadata,
    *,
    error_prefix: str,
) -> None:
    xml_payload = build_vm_metadata_xml(meta)
    try:
        virsh(
            runner,
            "metadata",
            str(vm_name),
            "--uri",
            METADATA_NS,
            "--key",
            METADATA_KEY,
            "--set",
            xml_payload,
            "--config",
        )
    except ExecutionError as exc:
        raise ExecutionError(f"{error_prefix}\n{exc}") from exc

    virsh(
        runner,
        "metadata",
        str(vm_name),
        "--uri",
        METADATA_NS,
        "--key",
        METADATA_KEY,
        "--set",
        xml_payload,
        "--live",
        check=False,
    )


def list_managed_vms(
    runner: Runner,
    *,
    fleet: FleetName | None = None,
) -> tuple[ManagedVm, ...]:
    """Return all kslauncher-managed VMs (optionally filtered to FLEET)."""
    managed: list[ManagedVm] = []
    for vm_name in list_all_domains(runner):
        meta = read_vm_metadata(runner, vm_name)
        if meta is None:
            continue
        if fleet is not None and meta.fleet != fleet:
            continue
        managed.append(ManagedVm(name=vm_name, metadata=meta))
    return tuple(managed)


# ---------------------------------------------------------------------------
# Managed libvirt networks & DNS entries
# ---------------------------------------------------------------------------


def build_dns_host_xml(ip: IPv4Address, hostnames: Sequence[str]) -> str:
    """Build a single libvirt ``<host ip='...'>`` XML fragment for ``<dns>``."""
    host_el = ET.Element("host", {"ip": str(ip)})
    for hostname in hostnames:
        _add_text_child(host_el, "hostname", hostname)
    return ET.tostring(host_el, encoding="unicode")


def group_dns_hosts(
    vms: Iterable[tuple[VmName, IPv4Address | None]],
    *,
    domain: str | None,
) -> dict[IPv4Address, tuple[str, ...]]:
    """Group VM hostnames (short + FQDN when DOMAIN is set) by static IP."""
    grouped: dict[IPv4Address, list[str]] = {}
    for vm_name, ip in vms:
        if ip is None:
            continue
        names = grouped.setdefault(ip, [])
        short = str(vm_name)
        if short not in names:
            names.append(short)
        if domain:
            fqdn = f"{short}.{domain}"
            if fqdn not in names:
                names.append(fqdn)
    return {ip: tuple(names) for ip, names in grouped.items()}


def build_network_xml(
    fleet: FleetConfig,
    network: NetworkConfig,
    *,
    dns_hosts: Mapping[IPv4Address, Sequence[str]],
) -> str:
    """Build complete libvirt XML for a fleet-owned NAT network."""
    root = ET.Element("network")
    _add_text_child(root, "name", str(network.name))

    metadata_el = ET.SubElement(root, "metadata")
    ns_net = ET.SubElement(metadata_el, f"{{{METADATA_NS}}}network")
    _add_text_child(ns_net, f"{{{METADATA_NS}}}fleet", str(fleet.name))
    _add_text_child(ns_net, f"{{{METADATA_NS}}}source", str(fleet.source))

    ET.SubElement(root, "forward", {"mode": "nat"})
    if network.domain is not None:
        ET.SubElement(root, "domain", {"name": network.domain})

    if dns_hosts:
        dns_el = ET.SubElement(root, "dns")
        for ip, hostnames in dns_hosts.items():
            host_el = ET.SubElement(dns_el, "host", {"ip": str(ip)})
            for hostname in hostnames:
                _add_text_child(host_el, "hostname", hostname)

    ip_el = ET.SubElement(
        root,
        "ip",
        {"address": str(network.gateway), "netmask": str(network.cidr.netmask)},
    )
    if network.dhcp_range is not None:
        dhcp_el = ET.SubElement(ip_el, "dhcp")
        ET.SubElement(
            dhcp_el,
            "range",
            {"start": str(network.dhcp_range[0]), "end": str(network.dhcp_range[1])},
        )

    ET.register_namespace(METADATA_KEY, METADATA_NS)
    return ET.tostring(root, encoding="unicode")


def parse_network_dns_hosts(network_xml: str) -> dict[IPv4Address, tuple[str, ...]]:
    """Extract existing ``<dns><host>`` entries from libvirt network XML."""
    result: dict[IPv4Address, tuple[str, ...]] = {}
    root = _parse_xml_or_none(network_xml)
    if root is None:
        return result
    dns_el = root.find("dns")
    if dns_el is None:
        return result
    for host_el in dns_el.findall("host"):
        raw_ip = host_el.attrib.get("ip", "").strip()
        try:
            addr = ipaddress.ip_address(raw_ip)
        except ValueError:
            continue
        if not isinstance(addr, IPv4Address):
            continue
        names = tuple(
            el.text.strip()
            for el in host_el.findall("hostname")
            if el.text is not None and el.text.strip()
        )
        if names:
            result[addr] = names
    return result


def parse_network_domain(network_xml: str) -> str | None:
    """Extract ``<domain name='...'>`` from libvirt network XML if present."""
    root = _parse_xml_or_none(network_xml)
    if root is None:
        return None
    domain_el = root.find("domain")
    if domain_el is None:
        return None
    return domain_el.attrib.get("name", "").strip() or None


def network_dumpxml(runner: Runner, net_name: NetworkName) -> str | None:
    """Return network XML, or None if NET_NAME does not exist."""
    res = virsh(runner, "net-dumpxml", str(net_name), check=False)
    return res.stdout if res.returncode == 0 else None


def check_managed_network_ownership(
    runner: Runner,
    fleet_name: FleetName,
    net_name: NetworkName,
) -> str | None:
    """Return existing XML if NET_NAME belongs to FLEET_NAME, None if absent, else raise."""
    existing_xml = network_dumpxml(runner, net_name)
    if existing_xml is None:
        return None
    meta = parse_network_metadata_from_xml(existing_xml)
    if meta is None:
        raise BadInputError(
            f"libvirt network {net_name!r} already exists and belongs to an unmanaged source, "
            f"not fleet {fleet_name!r}"
        )
    if meta.fleet != fleet_name:
        if not meta.source.exists():
            raise BadInputError(
                f"libvirt network {net_name!r} already exists under fleet {meta.fleet!r} "
                f"whose config {meta.source} is missing; set fleet = {str(meta.fleet)!r} "
                "to adopt the moved fleet"
            )
        raise BadInputError(
            f"libvirt network {net_name!r} already exists and belongs to fleet {meta.fleet!r}, "
            f"not fleet {fleet_name!r}"
        )
    return existing_xml


def ensure_fleet_network(
    runner: Runner,
    fleet: FleetConfig,
    *,
    effective_ips: Mapping[VmName, IPv4Address | None] | None = None,
) -> None:
    """Create or verify FLEET's managed ``[network]`` and sync its ``<dns><host>`` entries."""
    if fleet.network is None:
        return
    network = fleet.network
    vm_ips: list[tuple[VmName, IPv4Address | None]] = []
    for vm in fleet.vms.values():
        if vm.network != network.name:
            continue
        ip = effective_ips[vm.name] if effective_ips and vm.name in effective_ips else vm.ip
        if ip is not None:
            vm_ips.append((vm.name, ip))
    desired_dns = group_dns_hosts(vm_ips, domain=network.domain)

    existing_xml = check_managed_network_ownership(runner, fleet.name, network.name)
    if existing_xml is not None:
        _ensure_network_active_and_autostart(runner, network.name)
        _sync_network_dns_hosts(
            runner,
            network.name,
            existing=parse_network_dns_hosts(existing_xml),
            desired=desired_dns,
            prune_missing=False,
        )
        return

    xml_text = build_network_xml(fleet, network, dns_hosts=desired_dns)
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".xml", encoding="utf-8", delete=False
    ) as tmp:
        tmp.write(xml_text)
        tmp_path = Path(tmp.name)
    try:
        virsh(runner, "net-define", tmp_path)
    finally:
        tmp_path.unlink(missing_ok=True)

    virsh(runner, "net-start", str(network.name))
    virsh(runner, "net-autostart", str(network.name))


def _ensure_network_active_and_autostart(runner: Runner, net_name: NetworkName) -> None:
    info = virsh(runner, "net-info", str(net_name))
    active = False
    autostart = False
    for line in info.stdout.splitlines():
        lower = line.lower()
        if lower.startswith("active:"):
            active = line.split(":", 1)[1].strip().lower() == "yes"
        elif lower.startswith("autostart:"):
            autostart = line.split(":", 1)[1].strip().lower() == "yes"
    if not active:
        virsh(runner, "net-start", str(net_name))
    if not autostart:
        virsh(runner, "net-autostart", str(net_name))


def _sync_network_dns_hosts(
    runner: Runner,
    net_name: NetworkName,
    *,
    existing: Mapping[IPv4Address, Sequence[str]],
    desired: Mapping[IPv4Address, Sequence[str]],
    prune_missing: bool,
) -> None:
    if prune_missing:
        for ip, old_names in existing.items():
            if ip not in desired:
                _net_update_dns_host(runner, net_name, "delete", build_dns_host_xml(ip, old_names))

    for ip, new_names in desired.items():
        old_names = existing.get(ip)
        if old_names is None:
            _net_update_dns_host(runner, net_name, "add", build_dns_host_xml(ip, new_names))
        elif tuple(old_names) != tuple(new_names):
            _net_update_dns_host(runner, net_name, "delete", build_dns_host_xml(ip, old_names))
            _net_update_dns_host(runner, net_name, "add", build_dns_host_xml(ip, new_names))


def _net_update_dns_host(
    runner: Runner,
    net_name: NetworkName,
    action: str,
    host_xml: str,
) -> None:
    virsh(
        runner,
        "net-update",
        str(net_name),
        action,
        "dns-host",
        host_xml,
        "--live",
        "--config",
    )


def network_in_use_by_other_vms(
    runner: Runner,
    net_name: NetworkName,
    *,
    excluding: set[VmName],
) -> bool:
    """Return True if any libvirt domain outside EXCLUDING attaches to NET_NAME."""
    for domain in list_all_domains(runner):
        if domain in excluding:
            continue
        res = virsh(runner, "dumpxml", str(domain), check=False)
        if res.returncode != 0:
            continue
        if net_name in extract_domain_networks(res.stdout):
            return True
    return False


def teardown_managed_network(runner: Runner, net_name: NetworkName) -> None:
    """Destroy (if active) and undefine a kslauncher-managed libvirt network."""
    virsh(runner, "net-destroy", str(net_name), check=False)
    virsh(runner, "net-undefine", str(net_name))


def update_network_dns_after_rm(
    runner: Runner,
    net_name: NetworkName,
    *,
    remaining_vms: Sequence[ManagedVm],
) -> None:
    """Sync ``<dns><host>`` entries on a kept managed network after partial ``rm``."""
    xml_text = network_dumpxml(runner, net_name)
    if xml_text is None:
        return
    domain = parse_network_domain(xml_text)
    existing = parse_network_dns_hosts(xml_text)
    desired = group_dns_hosts(
        (
            (vm.name, vm.metadata.ip)
            for vm in remaining_vms
            if vm.metadata.network == net_name and vm.metadata.ip is not None
        ),
        domain=domain,
    )
    _sync_network_dns_hosts(
        runner,
        net_name,
        existing=existing,
        desired=desired,
        prune_missing=True,
    )


# ---------------------------------------------------------------------------
# virt-install builder & install waiting
# ---------------------------------------------------------------------------


def build_virt_install_command(vm: VmConfig, *, staged_kickstart: Path) -> list[str]:
    """Build the ``virt-install`` argv for VM according to kslauncher conventions."""
    cmd: list[str] = [
        "virt-install",
        "--connect",
        LIBVIRT_URI,
        "--name",
        str(vm.name),
        "--osinfo",
        vm.os_variant,
        "--vcpus",
        str(vm.vcpus),
        "--memory",
        str(vm.ram),
    ]

    for index, size_gib in enumerate(vm.disks, start=1):
        cmd.extend(
            [
                "--disk",
                (
                    f"pool={vm.storage_pool},size={size_gib},format=qcow2,"
                    f"bus={vm.disk_bus},discard=unmap,boot_order={index}"
                ),
            ]
        )

    if vm.attach_install_iso:
        cmd.extend(["--disk", f"{vm.install_iso},device=cdrom,readonly=on"])

    for iso_path in vm.isos:
        cmd.extend(["--disk", f"{iso_path},device=cdrom,readonly=on"])

    net_spec = f"network={vm.network}"
    if vm.nic_pci_slot is not None:
        net_spec += f",address.type=pci,address.bus=0,address.slot={vm.nic_pci_slot}"
    cmd.extend(["--network", net_spec])

    if vm.boot == "uefi":
        cmd.extend(["--boot", "uefi"])

    extra_args = " ".join([f"inst.ks=file:{staged_kickstart.name}", *vm.extra_args])
    cmd.extend(
        [
            "--location",
            str(vm.install_iso),
            "--initrd-inject",
            str(staged_kickstart),
            "--extra-args",
            extra_args,
            "--noautoconsole",
            "--noreboot",
        ]
    )
    cmd.extend(vm.virt_install_args)
    return cmd


def wait_for_vms_shut_off(
    runner: Runner,
    clock: Clock,
    vm_names: Sequence[VmName],
    *,
    poll_interval: float = 5.0,
    timeout_seconds: float = DEFAULT_WAIT_TIMEOUT_SECONDS,
) -> None:
    """Poll ``virsh domstate`` concurrently until every VM in VM_NAMES is ``shut off``."""
    deadline = clock.now() + timeout_seconds
    pending = list(vm_names)
    while pending:
        still_running: list[VmName] = []
        for vm_name in pending:
            state = domain_state(runner, vm_name)
            if state == "shut off":
                continue
            if state in _FATAL_INSTALL_STATES:
                raise ExecutionError(
                    f"VM {vm_name!r} entered unexpected state {state!r} during installation; "
                    f"inspect it with `kslauncher console {vm_name}`"
                )
            still_running.append(vm_name)
        pending = still_running
        if pending:
            if clock.now() >= deadline:
                names = ", ".join(str(name) for name in pending)
                raise ExecutionError(
                    f"timed out after {int(timeout_seconds)}s waiting for install(s) to finish: "
                    f"{names}"
                )
            clock.sleep(poll_interval)


def start_vm(runner: Runner, vm_name: VmName) -> bool:
    """Start (or resume if paused) VM_NAME. Return False if already running."""
    state = domain_state(runner, vm_name)
    if state == "running":
        return False
    if state == "paused":
        virsh(runner, "resume", str(vm_name))
        return True
    virsh(runner, "start", str(vm_name))
    return True


def stop_vm(runner: Runner, vm_name: VmName, *, force: bool = False) -> bool:
    """Shut down (or destroy with FORCE) VM_NAME. Return False if already shut off."""
    state = domain_state(runner, vm_name)
    if state == "shut off":
        return False
    action = "destroy" if force else "shutdown"
    virsh(runner, action, str(vm_name))
    return True


def wait_for_vms_ssh_ready(
    runner: Runner,
    clock: Clock,
    vms: Sequence[ManagedVm],
    *,
    port_probe: PortProbe = tcp_port_open,
    poll_interval: float = 2.0,
    timeout_seconds: float = DEFAULT_BOOT_WAIT_TIMEOUT_SECONDS,
) -> None:
    """Poll until every VM in VMS is running and accepts TCP connections on port 22."""
    deadline = clock.now() + timeout_seconds
    pending = list(vms)
    while pending:
        still_waiting: list[ManagedVm] = []
        for vm in pending:
            state = domain_state(runner, vm.name)
            if state != "running":
                raise ExecutionError(
                    f"VM {vm.name!r} is in state {state!r} while waiting for SSH; "
                    f"inspect it with `kslauncher console {vm.name}`"
                )
            ip = resolve_vm_ip(runner, vm.name, vm.metadata)
            if ip is not None and port_probe(str(ip), 22, 2.0):
                continue
            still_waiting.append(vm)
        pending = still_waiting
        if pending:
            if clock.now() >= deadline:
                names = ", ".join(str(vm.name) for vm in pending)
                raise ExecutionError(
                    f"timed out after {int(timeout_seconds)}s waiting for SSH (port 22) on: {names}"
                )
            clock.sleep(poll_interval)


# ---------------------------------------------------------------------------
# Domain XML inspection, volume walking, IP discovery, and VM removal
# ---------------------------------------------------------------------------


def extract_domain_disk_volumes(domain_xml: str) -> tuple[Path, ...]:
    """Return all non-CD-ROM disk and ``<backingStore>`` file paths from DOMAIN_XML."""
    disks, _ = _extract_domain_disks_and_cdroms(domain_xml)
    seen: set[Path] = set()
    ordered: list[Path] = []
    for disk in disks:
        for path in disk.chain:
            if path not in seen:
                seen.add(path)
                ordered.append(path)
    return tuple(ordered)


def extract_domain_networks(domain_xml: str) -> tuple[NetworkName, ...]:
    """Return all libvirt network names referenced by domain interfaces."""
    root = _parse_xml_or_none(domain_xml)
    if root is None:
        return ()
    networks: list[NetworkName] = []
    for iface in root.findall("./devices/interface"):
        source = iface.find("source")
        if source is not None:
            raw_net = source.attrib.get("network", "").strip()
            if raw_net:
                net = NetworkName(raw_net)
                if net not in networks:
                    networks.append(net)
    return tuple(networks)


def extract_domain_macs(domain_xml: str) -> tuple[str, ...]:
    """Return lowercase MAC addresses from domain interfaces."""
    root = _parse_xml_or_none(domain_xml)
    if root is None:
        return ()
    macs: list[str] = []
    for iface in root.findall("./devices/interface"):
        mac_el = iface.find("mac")
        if mac_el is not None:
            addr = mac_el.attrib.get("address", "").strip().lower()
            if addr:
                macs.append(addr)
    return tuple(macs)


def domain_has_graphics(domain_xml: str) -> bool:
    """Return True if DOMAIN_XML declares any ``<graphics>`` device."""
    root = _parse_xml_or_none(domain_xml)
    if root is None:
        return False
    return root.find("./devices/graphics") is not None


def domain_uses_uefi(domain_xml: str) -> bool:
    """Return True if DOMAIN_XML configures UEFI firmware or NVRAM."""
    root = _parse_xml_or_none(domain_xml)
    if root is None:
        return False
    os_el = root.find("os")
    if os_el is None:
        return False
    if os_el.attrib.get("firmware", "").strip().lower() == "efi":
        return True
    if os_el.find("nvram") is not None:
        return True
    loader_el = os_el.find("loader")
    return loader_el is not None and loader_el.attrib.get("type", "").strip().lower() == "pflash"


def collect_other_domain_dependencies(
    runner: Runner,
    *,
    excluding: set[VmName],
) -> dict[Path, set[VmName]]:
    """Map every volume/backing path referenced by libvirt domains outside EXCLUDING to those VMs.

    Resolves full backing chains through ``virsh vol-dumpxml`` because a
    shut-off VM's ``dumpxml`` may omit ``<backingStore>``. Raises ExecutionError
    if another domain's disks cannot be read so callers stop rather than guess.
    """
    refreshed = False
    deps: dict[Path, set[VmName]] = {}

    for other in list_all_domains(runner):
        if other in excluding:
            continue
        try:
            xml_text = domain_dumpxml(runner, other)
            snaps = list_snapshots(runner, other)
        except ExecutionError as exc:
            raise ExecutionError(
                f"cannot read disks of other VM {other!r} to verify shared-disk safety: {exc}"
            ) from exc

        domain_disks, domain_cdrom_chains = _extract_domain_disks_and_cdroms(xml_text)

        # Record hard disks and resolve their full backing chains through vol-dumpxml.
        hard_disk_tops: list[Path] = []
        for disk in domain_disks:
            for path in disk.chain:
                deps.setdefault(path, set()).add(other)
            if disk.chain:
                hard_disk_tops.append(disk.chain[-1])
        for snap in snaps:
            if snap.memory_file is not None:
                deps.setdefault(snap.memory_file, set()).add(other)
            for disk in snap.disks:
                for path in disk.chain:
                    deps.setdefault(path, set()).add(other)
                if disk.chain:
                    hard_disk_tops.append(disk.chain[-1])

        for leaf in dict.fromkeys(hard_disk_tops):
            chain, failed, refreshed = resolve_volume_backing_chain(
                runner, leaf, refreshed=refreshed, allow_qemu_img_fallback=False
            )
            for path in chain[:-1] if failed else chain:
                deps.setdefault(path, set()).add(other)
            if not failed:
                continue

            unresolved = chain[-1]
            try:
                unresolved.stat()
            except FileNotFoundError:
                # Definitely missing on disk (e.g. stale snapshot path or removed disk); skip.
                continue
            except OSError:
                # Permission or other stat error: cannot assume missing; try qemu-img then refuse.
                pass

            qemu_chain = qemu_img_backing_chain(runner, unresolved)
            if qemu_chain is not None:
                for path in qemu_chain:
                    deps.setdefault(path, set()).add(other)
                continue

            raise ExecutionError(
                f"cannot inspect backing chain for disk {unresolved} of other VM {other!r}; "
                "stopping rather than guessing whether it shares storage with target VMs "
                f"(if {unresolved} is outside a libvirt storage pool, add {unresolved.parent} "
                "as a storage pool and retry)"
            )

        # Record CD-ROM overlays/ISOs referenced by the other domain.
        cdrom_starts: list[Path] = []
        for cd_chain in (*domain_cdrom_chains, *(c for s in snaps for c in s.cdrom_chains)):
            for path in cd_chain:
                deps.setdefault(path, set()).add(other)
            if cd_chain:
                cdrom_starts.append(cd_chain[-1])

        for path in dict.fromkeys(cdrom_starts):
            chain, _failed, refreshed = resolve_volume_backing_chain(
                runner, path, refreshed=refreshed, allow_qemu_img_fallback=True
            )
            for item in chain:
                deps.setdefault(item, set()).add(other)

    return deps


def inspect_vm_volumes(
    runner: Runner,
    vm_name: VmName,
    metadata: VmMetadata,
    *,
    snapshots: Sequence[SnapshotInfo] | None = None,
    other_domain_deps: Mapping[Path, set[VmName]] | None = None,
) -> VmVolumePlan:
    """Walk domain XML, snapshot XML, and ``vol-dumpxml`` chains to classify every volume."""
    refreshed = False
    warnings: list[str] = []
    other_paths = set(other_domain_deps) if other_domain_deps is not None else set()

    xml_text = domain_dumpxml(runner, vm_name)
    domain_disks, domain_cdrom_chains = _extract_domain_disks_and_cdroms(xml_text)
    snap_infos = list_snapshots(runner, vm_name) if snapshots is None else snapshots

    # Classify CD-ROM chains from domain XML and snapshots:
    # always treat the LAST file in a verified chain as the base ISO regardless of extension.
    # If lookup fails, keep the file and warn.
    cdrom_overlays: list[Path] = []
    base_cdroms: list[Path] = []

    raw_cdrom_chains: list[tuple[Path, ...]] = list(domain_cdrom_chains)
    for snap in snap_infos:
        raw_cdrom_chains.extend(snap.cdrom_chains)

    for raw_chain in raw_cdrom_chains:
        full_chain: list[Path] = list(raw_chain)
        tail_chain, failed, refreshed = resolve_volume_backing_chain(
            runner, raw_chain[-1], refreshed=refreshed, allow_qemu_img_fallback=False
        )
        for item in tail_chain[1:]:
            if item not in full_chain:
                full_chain.append(item)

        if failed:
            # Lookup failed: keep the unresolved leaf (and warn), never delete blindly.
            unresolved = full_chain[-1]
            if unresolved not in base_cdroms:
                base_cdroms.append(unresolved)
            warn = (
                f"could not inspect CD-ROM volume {unresolved} on {vm_name!r}; leaving it untouched"
            )
            if warn not in warnings:
                warnings.append(warn)
            # Any inline layers strictly above the unresolved leaf are known overlays.
            for overlay in full_chain[:-1]:
                if overlay not in cdrom_overlays:
                    cdrom_overlays.append(overlay)
            continue

        # Verified chain: last element is the base ISO (kept), anything above it is an overlay.
        leaf_iso = full_chain[-1]
        if leaf_iso not in base_cdroms:
            base_cdroms.append(leaf_iso)
        for overlay in full_chain[:-1]:
            if overlay not in cdrom_overlays:
                cdrom_overlays.append(overlay)

    cdrom_set = set(base_cdroms)

    memory_files: list[Path] = []
    all_disks: list[SnapshotDisk] = []
    for disk in domain_disks:
        expanded = list(disk.chain)
        if expanded:
            tail_chain, _failed, refreshed = resolve_volume_backing_chain(
                runner, expanded[-1], refreshed=refreshed, allow_qemu_img_fallback=False
            )
            for item in tail_chain[1:]:
                if item not in expanded:
                    expanded.append(item)
        all_disks.append(SnapshotDisk(target=disk.target, chain=tuple(expanded)))

    for snap in snap_infos:
        if (
            snap.memory_file is not None
            and snap.memory_file not in cdrom_set
            and snap.memory_file not in memory_files
        ):
            memory_files.append(snap.memory_file)
        for disk in snap.disks:
            expanded = list(disk.chain)
            if expanded:
                tail_chain, _failed, refreshed = resolve_volume_backing_chain(
                    runner, expanded[-1], refreshed=refreshed, allow_qemu_img_fallback=False
                )
                for item in tail_chain[1:]:
                    if item not in expanded:
                        expanded.append(item)
            all_disks.append(SnapshotDisk(target=disk.target, chain=tuple(expanded)))

    known_managed = set(metadata.volumes)
    managed_targets: set[str] = {
        disk.target
        for disk in all_disks
        if disk.target is not None and any(p in known_managed for p in disk.chain)
    }

    managed_paths: list[Path] = []
    extra_paths: list[Path] = []
    seen_managed: set[Path] = set()
    seen_extra: set[Path] = set()

    for path in (*metadata.volumes, *cdrom_overlays):
        if path not in cdrom_set and path not in seen_managed:
            seen_managed.add(path)
            managed_paths.append(path)

    # A disk is managed if its backing chain hits a metadata volume or its target dev is managed.
    for disk in all_disks:
        filtered = tuple(p for p in disk.chain if p not in cdrom_set)
        if not filtered:
            continue
        is_managed = any(p in known_managed for p in filtered) or (
            disk.target is not None and disk.target in managed_targets
        )
        for path in filtered:
            if is_managed:
                if path not in seen_managed:
                    seen_managed.add(path)
                    managed_paths.append(path)
            elif path not in seen_managed and path not in seen_extra:
                seen_extra.add(path)
                extra_paths.append(path)

    # Scan pools for unattached abandoned overlays backed by this VM's disks or CD-ROMs
    # (skipping anything referenced by other VMs) and flag uncertain matches as UNTRACKED.
    known_all = set(managed_paths) | set(extra_paths)
    orphaned = discover_orphaned_overlays(
        runner,
        base_volumes=tuple(known_all | cdrom_set),
        exclude_paths=known_all | cdrom_set | other_paths,
    )
    for path in orphaned:
        if path not in seen_managed and path not in seen_extra:
            seen_extra.add(path)
            extra_paths.append(path)

    return VmVolumePlan(
        managed_volumes=tuple(managed_paths),
        extra_volumes=tuple(extra_paths),
        memory_files=tuple(memory_files),
        cdrom_paths=tuple(base_cdroms),
        warnings=tuple(warnings),
    )


def discover_orphaned_overlays(
    runner: Runner,
    *,
    base_volumes: Sequence[Path],
    exclude_paths: set[Path],
) -> tuple[Path, ...]:
    """Find abandoned qcow2 branch overlays in libvirt pools whose backingStore hits BASE_VOLUMES."""
    if not base_volumes:
        return ()

    # Refresh active pools so newly created post-revert overlays appear in vol-list.
    pool_list_res = virsh(runner, "pool-list", "--name", check=False)
    active_pools = (
        [line.strip() for line in pool_list_res.stdout.splitlines() if line.strip()]
        if pool_list_res.returncode == 0
        else []
    )
    for pool in active_pools:
        virsh(runner, "pool-refresh", pool, check=False)

    pools: list[str] = []
    for vol in base_volumes:
        pool_res = virsh(runner, "vol-pool", str(vol), check=False)
        pool_name = pool_res.stdout.strip() if pool_res.returncode == 0 else ""
        if pool_name and pool_name not in pools:
            pools.append(pool_name)

    if not pools:
        return ()

    stems = {vol.stem for vol in base_volumes}
    candidates: list[Path] = []
    seen_candidates: set[Path] = set()
    for pool in pools:
        vol_list_res = virsh(runner, "vol-list", pool, check=False)
        if vol_list_res.returncode != 0:
            continue
        for line in vol_list_res.stdout.splitlines()[2:]:
            parts = line.split()
            if len(parts) < 2:
                continue
            vol_path = Path(parts[-1])
            if vol_path in exclude_paths or vol_path in seen_candidates:
                continue
            # Only inspect volumes whose name starts with one of this VM's base stems + '.'.
            if any(vol_path.name.startswith(f"{stem}.") for stem in stems):
                seen_candidates.add(vol_path)
                candidates.append(vol_path)

    if not candidates:
        return ()

    # Map each candidate volume to its backingStore path from `virsh vol-dumpxml`.
    backing_by_vol: dict[Path, Path] = {}
    for vol_path in candidates:
        xml_res = virsh(runner, "vol-dumpxml", str(vol_path), check=False)
        if xml_res.returncode != 0:
            continue
        root = _parse_xml_or_none(xml_res.stdout)
        if root is None:
            continue
        backing_path_text = (root.findtext("./backingStore/path") or "").strip()
        if backing_path_text:
            backing_by_vol[vol_path] = Path(backing_path_text)

    # Transitively match any overlay whose backingStore leads back to this VM's volumes.
    chain_members: set[Path] = set(base_volumes)
    orphaned: list[Path] = []
    changed = True
    while changed:
        changed = False
        for vol_path, backing in backing_by_vol.items():
            if vol_path not in chain_members and backing in chain_members:
                chain_members.add(vol_path)
                orphaned.append(vol_path)
                changed = True

    return tuple(orphaned)


def remove_vm(
    runner: Runner,
    vm_name: VmName,
    volumes: Sequence[Path],
    *,
    uefi: bool = False,
) -> tuple[str, ...]:
    """Destroy, undefine (with snapshots, saved state, and NVRAM if UEFI), and delete volumes."""
    state = domain_state(runner, vm_name)
    if state != "shut off":
        virsh(runner, "destroy", str(vm_name))

    undefine_args = ["undefine", str(vm_name), "--snapshots-metadata", "--managed-save"]
    if uefi:
        undefine_args.append("--nvram")
    virsh(runner, *undefine_args)
    return delete_volumes_and_refresh_pools(runner, volumes)


def delete_volumes_and_refresh_pools(
    runner: Runner,
    volumes: Sequence[Path],
) -> tuple[str, ...]:
    """Refresh active pools, delete every volume via ``virsh vol-delete``, and return any errors."""
    if not volumes:
        return ()

    # Refresh active pools first so newly created external snapshot overlays/memory files are known.
    pool_list_res = virsh(runner, "pool-list", "--name", check=False)
    active_pools = (
        [line.strip() for line in pool_list_res.stdout.splitlines() if line.strip()]
        if pool_list_res.returncode == 0
        else []
    )
    for pool in active_pools:
        virsh(runner, "pool-refresh", pool, check=False)

    pools_to_refresh: list[str] = []
    errors: list[str] = []
    for vol_path in volumes:
        pool_res = virsh(runner, "vol-pool", str(vol_path), check=False)
        pool_name = pool_res.stdout.strip() if pool_res.returncode == 0 else ""
        if pool_name and pool_name not in pools_to_refresh:
            pools_to_refresh.append(pool_name)

        del_res = virsh(runner, "vol-delete", str(vol_path), check=False)
        if del_res.returncode != 0:
            stderr_lower = del_res.stderr.lower()
            is_not_found = "not found" in stderr_lower or "no storage vol" in stderr_lower
            if is_not_found and not vol_path.exists():
                continue
            detail = del_res.stderr.strip() or f"exit status {del_res.returncode}"
            errors.append(f"{vol_path}: {detail}")

    for pool_name in pools_to_refresh:
        virsh(runner, "pool-refresh", pool_name, check=False)

    return tuple(errors)


def resolve_vm_ip(
    runner: Runner,
    vm_name: VmName,
    metadata: VmMetadata,
) -> IPv4Address | None:
    """Return VM's static IP from metadata, or query live/DHCP IP via virsh."""
    if metadata.ip is not None:
        return metadata.ip

    domif_res = virsh(runner, "domifaddr", str(vm_name), check=False)
    if domif_res.returncode == 0:
        found = _first_ipv4_from_output(domif_res.stdout)
        if found is not None:
            return found

    xml_res = virsh(runner, "dumpxml", str(vm_name), check=False)
    if xml_res.returncode != 0:
        return None
    macs = set(extract_domain_macs(xml_res.stdout))
    if not macs:
        return None

    leases_res = virsh(runner, "net-dhcp-leases", str(metadata.network), check=False)
    if leases_res.returncode != 0:
        return None
    for line in leases_res.stdout.splitlines():
        lower = line.lower()
        if any(mac in lower for mac in macs):
            found = _first_ipv4_from_output(line)
            if found is not None:
                return found
    return None


# ---------------------------------------------------------------------------
# Internal XML helpers
# ---------------------------------------------------------------------------


def _parse_xml_or_none(xml_text: str) -> ET.Element | None:
    if not xml_text.strip():
        return None
    try:
        return ET.fromstring(xml_text)
    except ET.ParseError:
        return None


def _extract_domain_disks_and_cdroms(
    domain_xml: str,
) -> tuple[tuple[SnapshotDisk, ...], tuple[tuple[Path, ...], ...]]:
    root = _parse_xml_or_none(domain_xml)
    if root is None:
        return ((), ())

    disks: list[SnapshotDisk] = []
    cdrom_chains: list[tuple[Path, ...]] = []

    for disk_el in root.findall("./devices/disk"):
        device_type = disk_el.attrib.get("device", "disk")
        if device_type == "cdrom":
            chain = collect_source_chain(disk_el)
            if chain and chain not in cdrom_chains:
                cdrom_chains.append(chain)
            continue
        target_el = disk_el.find("target")
        target = target_el.attrib.get("dev", "").strip() or None if target_el is not None else None
        chain = collect_source_chain(disk_el)
        if chain:
            disks.append(SnapshotDisk(target=target, chain=chain))

    return (tuple(disks), tuple(cdrom_chains))


def _first_ipv4_from_output(text: str) -> IPv4Address | None:
    for match in _IPV4_CIDR_RE.finditer(text):
        try:
            addr = ipaddress.ip_address(match.group(1))
        except ValueError:
            continue
        if isinstance(addr, IPv4Address):
            return addr
    return None


def _add_text_child(parent: ET.Element, tag: str, text: str) -> None:
    el = ET.SubElement(parent, tag)
    el.text = text


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child_text(parent: ET.Element, local_tag: str) -> str | None:
    for child in parent:
        if _local_name(child.tag) == local_tag and child.text is not None:
            stripped = child.text.strip()
            return stripped if stripped else None
    return None


def _nested_texts(parent: ET.Element, container_tag: str, item_tag: str) -> tuple[str, ...]:
    for child in parent:
        if _local_name(child.tag) == container_tag:
            values: list[str] = []
            for item in child:
                if _local_name(item.tag) == item_tag and item.text is not None:
                    stripped = item.text.strip()
                    if stripped:
                        values.append(stripped)
            return tuple(values)
    return ()
