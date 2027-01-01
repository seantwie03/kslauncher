"""Ansible inventory generation (hand-written YAML emitter and JSON)."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from ipaddress import IPv4Address
from pathlib import Path

from kslauncher.access import AccessPaths, resolve_live_ssh_key_path
from kslauncher.config import FleetName, GroupName, UserName, VmName
from kslauncher.errors import MissingPrerequisiteError
from kslauncher.libvirt import ManagedVm, resolve_vm_ip
from kslauncher.process import Runner

_PLAIN_YAML_SAFE_RE = re.compile(r"^[A-Za-z0-9_./:-]+$")


@dataclass(frozen=True, slots=True, kw_only=True)
class InventoryHost:
    """Resolved host record for Ansible inventory emission."""

    name: VmName
    ip: IPv4Address
    ansible_user: UserName
    groups: tuple[GroupName, ...]
    ssh_key: Path | None
    known_hosts: Path


def collect_inventory_hosts(
    runner: Runner,
    fleet: FleetName,
    vms: Sequence[ManagedVm],
    *,
    paths: AccessPaths,
) -> tuple[InventoryHost, ...]:
    """Resolve IPs and SSH settings for VMS, exiting 2 if a DHCP VM has no active IP."""
    known_hosts = paths.known_hosts_path(fleet)
    hosts: list[InventoryHost] = []
    for vm in vms:
        ip = resolve_vm_ip(runner, vm.name, vm.metadata)
        if ip is None:
            raise MissingPrerequisiteError(
                f"VM {vm.name!r} has no static IP and no active DHCP lease; "
                "start the VM first or set ip in kslauncher.toml"
            )
        ansible_user = vm.metadata.ssh_users[0] if vm.metadata.ssh_users else UserName("root")
        hosts.append(
            InventoryHost(
                name=vm.name,
                ip=ip,
                ansible_user=ansible_user,
                groups=vm.metadata.groups,
                ssh_key=resolve_live_ssh_key_path(
                    fleet,
                    ssh_key=vm.metadata.ssh_key,
                    ssh_key_generated=vm.metadata.ssh_key_generated,
                    paths=paths,
                ),
                known_hosts=known_hosts,
            )
        )
    return tuple(hosts)


def _host_vars(host: InventoryHost) -> dict[str, str]:
    values: dict[str, str] = {
        "ansible_host": str(host.ip),
        "ansible_user": str(host.ansible_user),
    }
    if host.ssh_key is not None:
        values["ansible_ssh_private_key_file"] = str(host.ssh_key)
    values["ansible_ssh_common_args"] = (
        f"-o StrictHostKeyChecking=accept-new -o UserKnownHostsFile={host.known_hosts}"
    )
    return values


def build_inventory_dict(hosts: Sequence[InventoryHost]) -> dict[str, object]:
    """Build the standard Ansible inventory structure for JSON or YAML emission."""
    all_hosts: dict[str, dict[str, str]] = {}
    children: dict[str, dict[str, dict[str, None]]] = {}

    for host in hosts:
        all_hosts[str(host.name)] = _host_vars(host)
        for group in host.groups:
            group_entry = children.setdefault(str(group), {"hosts": {}})
            group_entry["hosts"][str(host.name)] = None

    all_section: dict[str, object] = {"hosts": all_hosts}
    if children:
        all_section["children"] = children
    return {"all": all_section}


def render_inventory_json(hosts: Sequence[InventoryHost]) -> str:
    """Render inventory as formatted JSON."""
    return json.dumps(build_inventory_dict(hosts), indent=2) + "\n"


def render_inventory_yaml(hosts: Sequence[InventoryHost]) -> str:
    """Render inventory as clean 2-space indented YAML without PyYAML."""
    lines: list[str] = ["---", "all:", "  hosts:"]
    groups: dict[str, list[str]] = {}

    for host in hosts:
        lines.append(f"    {host.name}:")
        for key, value in _host_vars(host).items():
            formatted = (
                _yaml_quoted(value) if key == "ansible_ssh_common_args" else _yaml_scalar(value)
            )
            lines.append(f"      {key}: {formatted}")
        for group in host.groups:
            groups.setdefault(str(group), []).append(str(host.name))

    if groups:
        lines.append("  children:")
        for group_name, members in groups.items():
            lines.append(f"    {group_name}:")
            lines.append("      hosts:")
            for member in members:
                lines.append(f"        {member}:")

    return "\n".join(lines) + "\n"


def _yaml_scalar(value: str) -> str:
    if _PLAIN_YAML_SAFE_RE.fullmatch(value):
        return value
    return _yaml_quoted(value)


def _yaml_quoted(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'
