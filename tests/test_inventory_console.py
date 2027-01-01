"""Unit tests for Ansible inventory emission and VM console selection."""

import json
from ipaddress import IPv4Address
from pathlib import Path

import pytest

from kslauncher.access import AccessPaths
from kslauncher.config import FleetName, GroupName, NetworkName, UserName, VmName
from kslauncher.console import COCKPIT_MACHINES_URL, open_console
from kslauncher.errors import MissingPrerequisiteError, NotFoundError
from kslauncher.inventory import (
    collect_inventory_hosts,
    render_inventory_json,
    render_inventory_yaml,
)
from kslauncher.libvirt import ManagedVm, VmMetadata
from kslauncher.preflight import HostEnv
from kslauncher.process import Result
from tests.fakes import FakeRunner


def _managed_vm(
    name: str,
    *,
    ip: str | None = "172.25.250.10",
    groups: tuple[str, ...] = ("servers",),
    ssh_users: tuple[str, ...] = ("student", "root"),
    ssh_key: Path | None = Path("/keys/id_ed25519"),
) -> ManagedVm:
    return ManagedVm(
        name=VmName(name),
        metadata=VmMetadata(
            fleet=FleetName("rhel-lab"),
            source=Path("/tmp/kslauncher.toml"),
            network=NetworkName("lab-net"),
            managed_network=NetworkName("lab-net"),
            ip=IPv4Address(ip) if ip is not None else None,
            groups=tuple(GroupName(g) for g in groups),
            ssh_users=tuple(UserName(u) for u in ssh_users),
            ssh_key=ssh_key,
            ssh_key_generated=ssh_key is not None,
            ssh_config=True,
            volumes=(Path(f"/var/lib/libvirt/images/{name}.qcow2"),),
        ),
    )


def test_inventory_yaml_and_json_emission(tmp_path: Path) -> None:
    paths = AccessPaths(home=tmp_path / "home", data_dir=tmp_path / "data")
    vms = [
        _managed_vm(
            "workstation",
            ip="172.25.250.9",
            groups=("graphical",),
            ssh_users=("student", "root"),
        ),
        _managed_vm(
            "fedora-box",
            ip="172.25.250.10",
            groups=("headless",),
            ssh_users=("sean",),
            ssh_key=None,
        ),
        _managed_vm(
            "root-only",
            ip="172.25.250.11",
            groups=("headless",),
            ssh_users=(),
            ssh_key=None,
        ),
    ]
    hosts = collect_inventory_hosts(FakeRunner(), FleetName("rhel-lab"), vms, paths=paths)

    yaml_text = render_inventory_yaml(hosts)
    assert yaml_text.startswith("---\nall:\n  hosts:\n")
    assert (
        "    workstation:\n      ansible_host: 172.25.250.9\n      ansible_user: student"
        in yaml_text
    )
    assert (
        "    fedora-box:\n      ansible_host: 172.25.250.10\n      ansible_user: sean" in yaml_text
    )
    assert (
        "    root-only:\n      ansible_host: 172.25.250.11\n      ansible_user: root" in yaml_text
    )
    # A generated key is the caller's own, not the one that the VM's creator recorded.
    own_key = paths.generated_key_path(FleetName("rhel-lab"))
    assert f"ansible_ssh_private_key_file: {own_key}" in yaml_text
    assert "StrictHostKeyChecking=accept-new" in yaml_text
    assert f"UserKnownHostsFile={paths.known_hosts_path(FleetName('rhel-lab'))}" in yaml_text
    assert "  children:\n    graphical:\n      hosts:\n        workstation:" in yaml_text

    parsed = json.loads(render_inventory_json(hosts))
    assert parsed["all"]["hosts"]["workstation"]["ansible_user"] == "student"
    assert parsed["all"]["hosts"]["fedora-box"]["ansible_host"] == "172.25.250.10"
    assert parsed["all"]["hosts"]["fedora-box"]["ansible_user"] == "sean"
    assert parsed["all"]["hosts"]["root-only"]["ansible_user"] == "root"
    assert "ansible_ssh_private_key_file" not in parsed["all"]["hosts"]["fedora-box"]
    assert "fedora-box" in parsed["all"]["children"]["headless"]["hosts"]


def test_inventory_dhcp_vm_without_ip_raises_missing_prerequisite(tmp_path: Path) -> None:
    paths = AccessPaths(home=tmp_path / "home", data_dir=tmp_path / "data")
    vm = _managed_vm("dhcpnode", ip=None)
    runner = FakeRunner(lambda _argv, _stdin: Result(returncode=1, stdout="", stderr=""))
    with pytest.raises(MissingPrerequisiteError, match="no static IP and no active DHCP lease"):
        collect_inventory_hosts(runner, FleetName("rhel-lab"), [vm], paths=paths)


def test_console_auto_prefers_viewer_then_cockpit_then_serial() -> None:
    graphical_xml = "<domain><devices><graphics type='spice'/></devices></domain>"
    headless_xml = "<domain><devices><console type='pty'/></devices></domain>"

    def respond_graphical(argv: list[str], _stdin: str | None) -> Result:
        if "dumpxml" in argv:
            return Result(returncode=0, stdout=graphical_xml, stderr="")
        if "is-active" in argv:
            return Result(returncode=0, stdout="active\n", stderr="")
        return Result(returncode=0, stdout="", stderr="")

    # 1) Graphical VM + GUI session + virt-viewer -> detached virt-viewer
    runner = FakeRunner(respond_graphical)
    host_viewer = HostEnv(which=lambda name: f"/usr/bin/{name}")
    open_console(
        runner,
        VmName("ws"),
        mode="auto",
        host=host_viewer,
        environ={"DISPLAY": ":0"},
    )
    assert runner.calls[-1] == ["virt-viewer", "--connect", "qemu:///system", "ws"]
    assert runner.detached[-1] is True

    # 2) Graphical VM + GUI session + no virt-viewer + Cockpit active -> xdg-open Cockpit
    runner2 = FakeRunner(respond_graphical)
    host_cockpit = HostEnv(
        which=lambda name: "/usr/bin/xdg-open" if name == "xdg-open" else None,
        cockpit_machines_installed=lambda: True,
    )
    open_console(
        runner2,
        VmName("ws"),
        mode="auto",
        host=host_cockpit,
        environ={"WAYLAND_DISPLAY": "wayland-0"},
    )
    assert runner2.calls[-1] == ["xdg-open", COCKPIT_MACHINES_URL]

    # 3) Graphical VM over SSH (no DISPLAY/WAYLAND_DISPLAY) -> virsh console
    runner3 = FakeRunner(respond_graphical)
    open_console(runner3, VmName("ws"), mode="auto", host=host_viewer, environ={})
    assert runner3.calls[-1] == ["virsh", "--connect", "qemu:///system", "console", "ws"]

    # 4) Headless VM (no <graphics>) even with GUI session -> virsh console
    def respond_headless(argv: list[str], _stdin: str | None) -> Result:
        if "dumpxml" in argv:
            return Result(returncode=0, stdout=headless_xml, stderr="")
        return Result(returncode=0, stdout="", stderr="")

    runner4 = FakeRunner(respond_headless)
    open_console(
        runner4,
        VmName("srv"),
        mode="auto",
        host=host_viewer,
        environ={"DISPLAY": ":0"},
    )
    assert runner4.calls[-1] == ["virsh", "--connect", "qemu:///system", "console", "srv"]


def test_console_explicit_modes_and_errors() -> None:
    missing_runner = FakeRunner(lambda _argv, _stdin: Result(returncode=1, stdout="", stderr=""))
    with pytest.raises(NotFoundError, match="not found"):
        open_console(missing_runner, VmName("ghost"), mode="serial")

    ok_runner = FakeRunner()
    no_tools = HostEnv(which=lambda _n: None, cockpit_machines_installed=lambda: False)
    with pytest.raises(MissingPrerequisiteError, match="no graphical session found"):
        open_console(
            ok_runner,
            VmName("srv"),
            mode="viewer",
            host=HostEnv(which=lambda name: f"/usr/bin/{name}"),
            environ={},
        )
    assert not any(call[0] == "virt-viewer" for call in ok_runner.calls)

    with pytest.raises(MissingPrerequisiteError, match="virt-viewer is not installed"):
        open_console(
            ok_runner,
            VmName("srv"),
            mode="viewer",
            host=no_tools,
            environ={"DISPLAY": ":0"},
        )
    with pytest.raises(MissingPrerequisiteError, match="cockpit-machines is not installed"):
        open_console(ok_runner, VmName("srv"), mode="cockpit", host=no_tools)

    open_console(ok_runner, VmName("srv"), mode="serial", host=no_tools)
    assert ok_runner.calls[-1] == ["virsh", "--connect", "qemu:///system", "console", "srv"]
