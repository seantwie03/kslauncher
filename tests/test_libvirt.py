"""Unit tests for libvirt XML metadata, networks, virt-install, volumes, and snapshots."""

import json
from ipaddress import IPv4Address
from pathlib import Path

import pytest

from kslauncher.config import (
    FleetName,
    GroupName,
    NetworkName,
    SnapshotName,
    UserName,
    VmName,
    load_fleet_config,
)
from kslauncher.errors import BadInputError, ExecutionError, MissingPrerequisiteError
from kslauncher.libvirt import (
    ManagedVm,
    VmMetadata,
    build_network_xml,
    build_virt_install_command,
    build_vm_metadata_xml,
    collect_other_domain_dependencies,
    delete_volumes_and_refresh_pools,
    discover_orphaned_overlays,
    domain_uses_uefi,
    ensure_fleet_network,
    extract_domain_disk_volumes,
    group_dns_hosts,
    inspect_vm_volumes,
    parse_network_dns_hosts,
    parse_network_metadata_from_xml,
    parse_vm_metadata_xml,
    remove_vm,
    resolve_vm_ip,
    same_config_path,
    stamp_vm_metadata,
    start_vm,
    stop_vm,
    validate_create_prerequisites,
    wait_for_vms_shut_off,
    wait_for_vms_ssh_ready,
)
from kslauncher.preflight import HostEnv
from kslauncher.process import Result
from kslauncher.snapshots import list_snapshots, parse_snapshot_xml
from tests.fakes import FakeClock, FakeRunner


def test_vm_metadata_xml_round_trip() -> None:
    meta = VmMetadata(
        fleet=FleetName("rhel-lab"),
        source=Path("/srv/rhel-lab/kslauncher.toml"),
        network=NetworkName("lab-example-com"),
        managed_network=NetworkName("lab-example-com"),
        ip=IPv4Address("172.25.250.10"),
        groups=(GroupName("headless_servers"),),
        ssh_users=(UserName("student"), UserName("root")),
        ssh_key=Path("/home/sean/.local/share/kslauncher/keys/rhel-lab/id_ed25519"),
        ssh_key_generated=True,
        ssh_config=True,
        volumes=(
            Path("/var/lib/libvirt/images/servera.qcow2"),
            Path("/var/lib/libvirt/images/servera-1.qcow2"),
        ),
    )
    xml_text = build_vm_metadata_xml(meta)
    assert parse_vm_metadata_xml(xml_text) == meta

    # Also parses when libvirt wraps elements in the urn:kslauncher:1 namespace.
    ns_xml = xml_text.replace(
        "<vm>", '<kslauncher:vm xmlns:kslauncher="urn:kslauncher:1">'
    ).replace("</vm>", "</kslauncher:vm>")
    assert parse_vm_metadata_xml(ns_xml) == meta


def test_network_xml_groups_duplicate_ips_and_embeds_metadata(tmp_path: Path) -> None:
    iso = tmp_path / "rhel.iso"
    iso.write_bytes(b"iso")
    ks = tmp_path / "ks.cfg"
    ks.write_text("# ks\n", encoding="utf-8")
    cfg = tmp_path / "kslauncher.toml"
    cfg.write_text(
        f"""\
fleet = "demo"

[defaults]
install_iso = "{iso.name}"
kickstart = "{ks.name}"
os_variant = "rhel10.0"

[network]
name = "demo-net"
domain = "demo.local"
cidr = "10.10.0.0/24"
dhcp_range = ["10.10.0.100", "10.10.0.200"]

[vms.a]
ip = "10.10.0.10"

[vms.b]
ip = "10.10.0.10"
""",
        encoding="utf-8",
    )
    fleet = load_fleet_config(cfg)
    assert fleet.network is not None
    dns_hosts = group_dns_hosts(
        ((vm.name, vm.ip) for vm in fleet.vms.values()),
        domain=fleet.network.domain,
    )
    assert dns_hosts == {
        IPv4Address("10.10.0.10"): ("a", "a.demo.local", "b", "b.demo.local"),
    }

    net_xml = build_network_xml(fleet, fleet.network, dns_hosts=dns_hosts)
    net_meta = parse_network_metadata_from_xml(net_xml)
    assert net_meta is not None
    assert net_meta.fleet == FleetName("demo")
    assert parse_network_dns_hosts(net_xml) == dns_hosts


def test_ensure_fleet_network_rejects_unmanaged_existing_network(tmp_path: Path) -> None:
    iso = tmp_path / "rhel.iso"
    iso.write_bytes(b"iso")
    ks = tmp_path / "ks.cfg"
    ks.write_text("# ks\n", encoding="utf-8")
    cfg = tmp_path / "kslauncher.toml"
    cfg.write_text(
        f"""\
[defaults]
install_iso = "{iso.name}"
kickstart = "{ks.name}"
os_variant = "rhel10.0"

[network]
name = "existing-net"
cidr = "10.20.0.0/24"

[vms.a]
""",
        encoding="utf-8",
    )
    fleet = load_fleet_config(cfg)
    runner = FakeRunner(
        lambda _argv, _stdin: Result(
            returncode=0, stdout="<network><name>existing-net</name></network>", stderr=""
        )
    )
    with pytest.raises(BadInputError, match="belongs to an unmanaged source"):
        ensure_fleet_network(runner, fleet)


def test_build_virt_install_command_device_order_and_flags(tmp_path: Path) -> None:
    iso = tmp_path / "rhel.iso"
    iso.write_bytes(b"iso")
    extra_iso = tmp_path / "tools.iso"
    extra_iso.write_bytes(b"tools")
    ks = tmp_path / "ks.cfg"
    ks.write_text("# ks\n", encoding="utf-8")
    cfg = tmp_path / "kslauncher.toml"
    cfg.write_text(
        f"""\
[defaults]
install_iso = "{iso.name}"
attach_install_iso = true
isos = ["{extra_iso.name}"]
kickstart = "{ks.name}"
os_variant = "rhel10.0"
disk_bus = "sata"
nic_pci_slot = 8
extra_args = ["inst.text", "console=ttyS0"]
virt_install_args = ["--graphics", "none"]

[vms.servera]
disks = [10, 5]
""",
        encoding="utf-8",
    )
    fleet = load_fleet_config(cfg)
    vm = fleet.vms[VmName("servera")]
    staged = tmp_path / "ks-servera.cfg"
    cmd = build_virt_install_command(vm, staged_kickstart=staged)

    disk_args = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "--disk"]
    assert disk_args == [
        "pool=default,size=10,format=qcow2,bus=sata,discard=unmap,boot_order=1",
        "pool=default,size=5,format=qcow2,bus=sata,discard=unmap,boot_order=2",
        f"{vm.install_iso},device=cdrom,readonly=on",
        f"{vm.isos[0]},device=cdrom,readonly=on",
    ]
    assert "--noautoconsole" in cmd
    assert "--noreboot" in cmd
    assert "network=default,address.type=pci,address.bus=0,address.slot=8" in cmd
    assert "inst.ks=file:ks-servera.cfg inst.text console=ttyS0" in cmd
    assert cmd[-2:] == ["--graphics", "none"]


def test_backing_store_walker_excludes_cdroms_and_flags_extra_volumes() -> None:
    domain_xml = """\
<domain>
    <devices>
        <disk type="file" device="disk">
            <source file="/var/lib/libvirt/images/servera.snap1"/>
            <target dev="sda" bus="sata"/>
            <backingStore type="file">
                <source file="/var/lib/libvirt/images/servera.qcow2"/>
            </backingStore>
        </disk>
        <disk type="file" device="disk">
            <source file="/var/lib/libvirt/images/untracked-extra.qcow2"/>
            <target dev="sdb" bus="sata"/>
        </disk>
        <disk type="file" device="cdrom">
            <source file="/var/lib/libvirt/images/isos/rhel.iso"/>
        </disk>
    </devices>
</domain>
"""
    snap_xml = """\
<domainsnapshot>
    <name>snap1</name>
    <creationTime>1730000000</creationTime>
    <state>running</state>
    <memory snapshot="external" file="/var/lib/libvirt/images/servera.snap1.mem"/>
    <disks>
        <disk name="sda" snapshot="external">
            <source file="/var/lib/libvirt/images/servera.snap1"/>
        </disk>
        <disk name="sda" snapshot="external">
            <source file="/var/lib/libvirt/images/servera.unlinked-snap"/>
        </disk>
        <disk name="sdb" snapshot="external">
            <source file="/var/lib/libvirt/images/untracked-extra.snap1"/>
            <backingStore type="file">
                <source file="/var/lib/libvirt/images/untracked-extra.qcow2"/>
            </backingStore>
        </disk>
        <disk name="sr0" snapshot="no"/>
    </disks>
</domainsnapshot>
"""
    disks = extract_domain_disk_volumes(domain_xml)
    assert disks == (
        Path("/var/lib/libvirt/images/servera.snap1"),
        Path("/var/lib/libvirt/images/servera.qcow2"),
        Path("/var/lib/libvirt/images/untracked-extra.qcow2"),
    )

    snap_info = parse_snapshot_xml(snap_xml, fallback_name=SnapshotName("snap1"))
    assert snap_info.creation_time == 1730000000
    assert snap_info.memory_file == Path("/var/lib/libvirt/images/servera.snap1.mem")
    assert snap_info.disk_paths == (
        Path("/var/lib/libvirt/images/servera.snap1"),
        Path("/var/lib/libvirt/images/servera.unlinked-snap"),
        Path("/var/lib/libvirt/images/untracked-extra.snap1"),
        Path("/var/lib/libvirt/images/untracked-extra.qcow2"),
    )

    meta = VmMetadata(
        fleet=FleetName("rhel-lab"),
        source=Path("/tmp/kslauncher.toml"),
        network=NetworkName("default"),
        managed_network=None,
        ip=None,
        groups=(),
        ssh_users=(),
        ssh_key=None,
        ssh_key_generated=False,
        ssh_config=False,
        volumes=(Path("/var/lib/libvirt/images/servera.qcow2"),),
    )

    def respond(argv: list[str], _stdin: str | None) -> Result:
        sub = argv[3]
        if sub == "dumpxml":
            return Result(returncode=0, stdout=domain_xml, stderr="")
        if sub == "snapshot-list":
            return Result(returncode=0, stdout="snap1\n", stderr="")
        if sub == "snapshot-dumpxml":
            return Result(returncode=0, stdout=snap_xml, stderr="")
        if sub == "vol-dumpxml":
            return Result(
                returncode=0,
                stdout="<volume><target><format type='raw'/></target></volume>",
                stderr="",
            )
        return Result(returncode=0, stdout="", stderr="")

    plan = inspect_vm_volumes(FakeRunner(respond), VmName("servera"), meta)
    assert Path("/var/lib/libvirt/images/servera.unlinked-snap") in plan.managed_volumes
    assert plan.extra_volumes == (
        Path("/var/lib/libvirt/images/untracked-extra.qcow2"),
        Path("/var/lib/libvirt/images/untracked-extra.snap1"),
    )
    assert plan.memory_files == (Path("/var/lib/libvirt/images/servera.snap1.mem"),)
    assert plan.cdrom_paths == (Path("/var/lib/libvirt/images/isos/rhel.iso"),)
    assert Path("/var/lib/libvirt/images/isos/rhel.iso") not in plan.all_deletable


def test_resolve_vm_ip_uses_domifaddr_then_dhcp_leases() -> None:
    meta = VmMetadata(
        fleet=FleetName("lab"),
        source=Path("/tmp/kslauncher.toml"),
        network=NetworkName("default"),
        managed_network=None,
        ip=None,
        groups=(),
        ssh_users=(),
        ssh_key=None,
        ssh_key_generated=False,
        ssh_config=False,
        volumes=(),
    )

    domif_runner = FakeRunner(
        lambda argv, _s: (
            Result(
                returncode=0,
                stdout=" Name MAC Protocol Address\n vnet0 52:54:00:aa:bb:cc ipv4 192.168.122.42/24\n",
                stderr="",
            )
            if "domifaddr" in argv
            else Result(returncode=1, stdout="", stderr="")
        )
    )
    assert resolve_vm_ip(domif_runner, VmName("node1"), meta) == IPv4Address("192.168.122.42")

    def lease_respond(argv: list[str], _stdin: str | None) -> Result:
        if "domifaddr" in argv:
            return Result(returncode=1, stdout="", stderr="")
        if "dumpxml" in argv:
            return Result(
                returncode=0,
                stdout="<domain><devices><interface><mac address='52:54:00:11:22:33'/></interface></devices></domain>",
                stderr="",
            )
        if "net-dhcp-leases" in argv:
            return Result(
                returncode=0,
                stdout=" 2026-12-26 52:54:00:11:22:33 ipv4 192.168.122.77/24 node1 -\n",
                stderr="",
            )
        return Result(returncode=1, stdout="", stderr="")

    assert resolve_vm_ip(FakeRunner(lease_respond), VmName("node1"), meta) == IPv4Address(
        "192.168.122.77"
    )


def test_wait_for_vms_shut_off_and_stamp_metadata_error() -> None:
    states = ["running", "running", "shut off", "shut off"]
    idx = 0

    def respond(argv: list[str], _stdin: str | None) -> Result:
        nonlocal idx
        if "domstate" in argv:
            state = states[min(idx, len(states) - 1)]
            idx += 1
            return Result(returncode=0, stdout=f"{state}\n", stderr="")
        return Result(returncode=0, stdout="", stderr="")

    clock = FakeClock()
    wait_for_vms_shut_off(FakeRunner(respond), clock, [VmName("a"), VmName("b")], poll_interval=3.0)
    assert clock.slept == [3.0]

    fail_runner = FakeRunner(lambda _a, _s: Result(returncode=1, stdout="", stderr="xml err"))
    meta = VmMetadata(
        fleet=FleetName("f"),
        source=Path("/tmp/kslauncher.toml"),
        network=NetworkName("default"),
        managed_network=None,
        ip=None,
        groups=(),
        ssh_users=(),
        ssh_key=None,
        ssh_key_generated=False,
        ssh_config=False,
        volumes=(),
    )
    with pytest.raises(ExecutionError, match="clean up 'a' manually"):
        stamp_vm_metadata(fail_runner, VmName("a"), meta)


def test_remove_vm_destroys_undefines_with_managed_save_and_refreshes_before_delete(
    tmp_path: Path,
) -> None:
    def respond(argv: list[str], _stdin: str | None) -> Result:
        if "domstate" in argv:
            return Result(returncode=0, stdout="running\n", stderr="")
        if "pool-list" in argv:
            return Result(returncode=0, stdout="default\n", stderr="")
        if "vol-pool" in argv:
            return Result(returncode=0, stdout="default\n", stderr="")
        return Result(returncode=0, stdout="", stderr="")

    runner = FakeRunner(respond)
    errors = remove_vm(runner, VmName("servera"), [Path("/var/lib/libvirt/images/servera.qcow2")])
    assert errors == ()
    subcommands = [call[3] for call in runner.calls]
    assert subcommands == [
        "domstate",
        "destroy",
        "undefine",
        "pool-list",
        "pool-refresh",
        "vol-pool",
        "vol-delete",
        "pool-refresh",
    ]
    assert "--managed-save" in runner.calls[2]

    # Volume "not found" in libvirt when file STILL exists on disk must report an error.
    stray = tmp_path / "stray.qcow2"
    stray.write_bytes(b"data")
    not_found_runner = FakeRunner(
        lambda argv, _s: (
            Result(returncode=1, stdout="", stderr="Storage volume not found")
            if "vol-delete" in argv
            else Result(returncode=0, stdout="default\n" if "pool-list" in argv else "", stderr="")
        )
    )
    vol_errors = delete_volumes_and_refresh_pools(not_found_runner, [stray])
    assert len(vol_errors) == 1
    assert str(stray) in vol_errors[0]


def test_snapshot_errors_raise_and_wait_fails_on_paused_or_timeout() -> None:
    err_runner = FakeRunner(lambda _a, _s: Result(returncode=1, stdout="", stderr="virsh err"))
    with pytest.raises(ExecutionError):
        list_snapshots(err_runner, VmName("servera"))

    paused_runner = FakeRunner(lambda _a, _s: Result(returncode=0, stdout="paused\n", stderr=""))
    with pytest.raises(ExecutionError, match="unexpected state 'paused'"):
        wait_for_vms_shut_off(paused_runner, FakeClock(), [VmName("servera")])

    stuck_runner = FakeRunner(lambda _a, _s: Result(returncode=0, stdout="running\n", stderr=""))
    with pytest.raises(ExecutionError, match="timed out"):
        wait_for_vms_shut_off(
            stuck_runner, FakeClock(), [VmName("servera")], poll_interval=5.0, timeout_seconds=10.0
        )


def test_same_config_path_and_validate_create_prerequisites(tmp_path: Path) -> None:
    real_dir = tmp_path / "var-home"
    real_dir.mkdir()
    link_dir = tmp_path / "home"
    link_dir.symlink_to(real_dir)
    real_cfg = real_dir / "kslauncher.toml"
    iso = real_dir / "rhel.iso"
    iso.write_bytes(b"iso")
    ks = real_dir / "ks.cfg"
    ks.write_text("# ks\n", encoding="utf-8")
    real_cfg.write_text(
        f"""\
[vms.a]
install_iso = "{iso.name}"
kickstart = "{ks.name}"
os_variant = "bogus-os"
storage_pool = "missing-pool"
network = "missing-net"
""",
        encoding="utf-8",
    )
    assert same_config_path(real_cfg, link_dir / "kslauncher.toml")

    fleet = load_fleet_config(real_cfg)

    def respond(argv: list[str], _stdin: str | None) -> Result:
        if argv[0] == "osinfo-query":
            return Result(returncode=1, stdout="Short ID\n--------\n", stderr="")
        return Result(returncode=1, stdout="", stderr="not found")

    with pytest.raises(MissingPrerequisiteError) as exc_info:
        validate_create_prerequisites(
            FakeRunner(respond),
            fleet,
            list(fleet.vms.values()),
            host=HostEnv(which=lambda name: f"/usr/bin/{name}"),
        )
    msg = str(exc_info.value)
    assert "storage pool 'missing-pool' does not exist" in msg
    assert "libvirt network 'missing-net' does not exist" in msg
    assert "unknown os_variant 'bogus-os'" in msg

    # generic and detect=on,... are accepted without osinfo-query failing.
    real_cfg.write_text(
        f"""\
[vms.a]
install_iso = "{iso.name}"
kickstart = "{ks.name}"
os_variant = "generic"

[vms.b]
install_iso = "{iso.name}"
kickstart = "{ks.name}"
os_variant = "detect=on,require=off"
""",
        encoding="utf-8",
    )
    special_fleet = load_fleet_config(real_cfg)

    def ok_pool_net(argv: list[str], _stdin: str | None) -> Result:
        if "pool-info" in argv:
            return Result(returncode=0, stdout="State: running\n", stderr="")
        if "net-info" in argv:
            return Result(returncode=0, stdout="Active: yes\n", stderr="")
        return Result(returncode=1, stdout="", stderr="should not call osinfo-query")

    validate_create_prerequisites(
        FakeRunner(ok_pool_net),
        special_fleet,
        list(special_fleet.vms.values()),
        host=HostEnv(which=lambda name: f"/usr/bin/{name}"),
    )


def test_start_vm_stop_vm_and_wait_for_ssh_ready() -> None:
    states = {"a": "shut off", "b": "running", "c": "paused"}

    def respond(argv: list[str], _stdin: str | None) -> Result:
        sub = argv[3]
        vm = argv[4]
        if sub == "domstate":
            return Result(returncode=0, stdout=f"{states[vm]}\n", stderr="")
        if sub in {"start", "resume"}:
            states[vm] = "running"
        elif sub in {"shutdown", "destroy"}:
            states[vm] = "shut off"
        return Result(returncode=0, stdout="", stderr="")

    runner = FakeRunner(respond)
    assert start_vm(runner, VmName("a")) is True
    assert start_vm(runner, VmName("b")) is False
    assert start_vm(runner, VmName("c")) is True
    assert [c[3:5] for c in runner.calls if c[3] != "domstate"] == [
        ["start", "a"],
        ["resume", "c"],
    ]

    assert stop_vm(runner, VmName("a"), force=False) is True
    assert stop_vm(runner, VmName("a"), force=False) is False
    assert stop_vm(runner, VmName("b"), force=True) is True
    assert [c[3:5] for c in runner.calls[-5:] if c[3] != "domstate"] == [
        ["shutdown", "a"],
        ["destroy", "b"],
    ]

    # wait_for_vms_ssh_ready succeeds once port 22 opens
    vm = ManagedVm(
        name=VmName("c"),
        metadata=VmMetadata(
            fleet=FleetName("f"),
            source=Path("/tmp/kslauncher.toml"),
            network=NetworkName("default"),
            managed_network=None,
            ip=IPv4Address("172.25.250.10"),
            groups=(),
            ssh_users=(),
            ssh_key=None,
            ssh_key_generated=False,
            ssh_config=False,
            volumes=(),
        ),
    )
    probes = [False, True]
    probe_idx = 0

    def fake_probe(_host: str, _port: int, _timeout: float) -> bool:
        nonlocal probe_idx
        val = probes[min(probe_idx, len(probes) - 1)]
        probe_idx += 1
        return val

    clock = FakeClock()
    wait_for_vms_ssh_ready(runner, clock, [vm], port_probe=fake_probe, poll_interval=2.0)
    assert clock.slept == [2.0]

    # Timeout raises ExecutionError
    with pytest.raises(ExecutionError, match="timed out.*waiting for SSH"):
        wait_for_vms_ssh_ready(
            runner,
            FakeClock(),
            [vm],
            port_probe=lambda _h, _p, _t: False,
            poll_interval=5.0,
            timeout_seconds=10.0,
        )

    # VM shutting off while waiting fails fast
    states["c"] = "shut off"
    with pytest.raises(ExecutionError, match="state 'shut off' while waiting for SSH"):
        wait_for_vms_ssh_ready(runner, FakeClock(), [vm], port_probe=lambda _h, _p, _t: False)


def test_uefi_boot_flag_metadata_detection_and_nvram_undefine(tmp_path: Path) -> None:
    iso = tmp_path / "rhel.iso"
    iso.write_bytes(b"iso")
    ks = tmp_path / "ks.cfg"
    ks.write_text("# ks\n", encoding="utf-8")
    cfg = tmp_path / "kslauncher.toml"
    cfg.write_text(
        f"""\
[vms.uefivm]
install_iso = "{iso.name}"
kickstart = "{ks.name}"
os_variant = "rhel10.0"
boot = "uefi"
""",
        encoding="utf-8",
    )
    fleet = load_fleet_config(cfg)
    vm = fleet.vms[VmName("uefivm")]
    assert vm.boot == "uefi"
    cmd = build_virt_install_command(vm, staged_kickstart=tmp_path / "ks.cfg")
    idx = cmd.index("--boot")
    assert cmd[idx + 1] == "uefi"

    assert domain_uses_uefi('<domain><os firmware="efi"><type>hvm</type></os></domain>') is True
    assert (
        domain_uses_uefi(
            "<domain><os><nvram>/var/lib/libvirt/qemu/nvram/a.fd</nvram></os></domain>"
        )
        is True
    )
    assert domain_uses_uefi("<domain><os><type>hvm</type></os></domain>") is False

    meta = VmMetadata(
        fleet=FleetName("f"),
        source=cfg,
        network=NetworkName("default"),
        managed_network=None,
        ip=None,
        groups=(),
        ssh_users=(),
        ssh_key=None,
        ssh_key_generated=False,
        ssh_config=False,
        volumes=(),
        boot="uefi",
    )
    assert parse_vm_metadata_xml(build_vm_metadata_xml(meta)) == meta

    runner = FakeRunner(
        lambda argv, _s: Result(
            returncode=0, stdout="shut off\n" if "domstate" in argv else "", stderr=""
        )
    )
    remove_vm(runner, VmName("uefivm"), [], uefi=True)
    assert "--nvram" in runner.calls[1]


def test_discover_orphaned_overlays_finds_abandoned_post_revert_chains() -> None:
    base = Path("/var/lib/libvirt/images/servera.qcow2")
    orphan1 = Path("/var/lib/libvirt/images/servera.1793706953")
    orphan2 = Path("/var/lib/libvirt/images/servera.1795564174")
    unrelated = Path("/var/lib/libvirt/images/other.qcow2")

    vol_list = (
        " Name                 Path\n"
        "--------------------------------------------------\n"
        f" servera.qcow2        {base}\n"
        f" servera.1793706953   {orphan1}\n"
        f" servera.1795564174   {orphan2}\n"
        f" other.qcow2          {unrelated}\n"
    )
    vol_xmls = {
        str(orphan1): f"<volume><backingStore><path>{base}</path></backingStore></volume>",
        str(orphan2): f"<volume><backingStore><path>{orphan1}</path></backingStore></volume>",
    }

    def respond(argv: list[str], _stdin: str | None) -> Result:
        sub = argv[3]
        if sub == "pool-list":
            return Result(returncode=0, stdout="default\n", stderr="")
        if sub == "vol-pool":
            return Result(returncode=0, stdout="default\n", stderr="")
        if sub == "vol-list":
            return Result(returncode=0, stdout=vol_list, stderr="")
        if sub == "vol-dumpxml":
            xml = vol_xmls.get(argv[4], "")
            return Result(returncode=0 if xml else 1, stdout=xml, stderr="")
        return Result(returncode=0, stdout="", stderr="")

    found = discover_orphaned_overlays(
        FakeRunner(respond),
        base_volumes=[base],
        exclude_paths={base},
    )
    assert found == (orphan1, orphan2)


def test_inspect_vm_volumes_deletes_cdrom_revert_overlay_but_preserves_base_iso() -> None:
    overlay = Path("/var/lib/libvirt/images/isos/rhel-10.0-x86_64-dvd.1798301388")
    base_iso = Path("/var/lib/libvirt/images/isos/rhel-10.0-x86_64-dvd.iso")
    domain_xml = f"""\
<domain>
    <devices>
        <disk type="file" device="disk">
            <source file="/var/lib/libvirt/images/servera.qcow2"/>
            <target dev="sdc" bus="sata"/>
        </disk>
        <disk type="file" device="cdrom">
            <source file="{overlay}"/>
            <target dev="sdb" bus="sata"/>
        </disk>
    </devices>
</domain>
"""
    vol_xml = (
        f"<volume><target><format type='qcow2'/></target>"
        f"<backingStore><path>{base_iso}</path></backingStore></volume>"
    )
    meta = VmMetadata(
        fleet=FleetName("rhel-lab"),
        source=Path("/tmp/kslauncher.toml"),
        network=NetworkName("default"),
        managed_network=None,
        ip=None,
        groups=(),
        ssh_users=(),
        ssh_key=None,
        ssh_key_generated=False,
        ssh_config=False,
        volumes=(Path("/var/lib/libvirt/images/servera.qcow2"),),
    )

    def respond(argv: list[str], _stdin: str | None) -> Result:
        sub = argv[3]
        if sub == "dumpxml":
            return Result(returncode=0, stdout=domain_xml, stderr="")
        if sub == "snapshot-list":
            return Result(returncode=0, stdout="", stderr="")
        if sub == "vol-dumpxml":
            if argv[4] == str(overlay):
                return Result(returncode=0, stdout=vol_xml, stderr="")
            if argv[4] == str(base_iso):
                return Result(
                    returncode=0,
                    stdout="<volume><target><format type='raw'/></target></volume>",
                    stderr="",
                )
        return Result(returncode=1, stdout="", stderr="")

    plan = inspect_vm_volumes(FakeRunner(respond), VmName("servera"), meta)
    assert overlay in plan.managed_volumes
    assert overlay not in plan.extra_volumes
    assert base_iso in plan.cdrom_paths
    assert base_iso not in plan.all_deletable
    assert plan.warnings == ()


def test_inspect_vm_volumes_multi_hop_cdrom_chain_and_lookup_failure_warning() -> None:
    overlay2 = Path("/var/lib/libvirt/images/isos/dvd.1798301400")
    overlay1 = Path("/var/lib/libvirt/images/isos/dvd.1798301388")
    base_no_ext = Path("/var/lib/libvirt/images/isos/rhel10-install-media")
    unpooled_cdrom = Path("/mnt/external/custom-media")

    domain_xml = f"""\
<domain>
    <devices>
        <disk type="file" device="disk">
            <source file="/var/lib/libvirt/images/servera.qcow2"/>
            <target dev="sda" bus="sata"/>
        </disk>
        <disk type="file" device="cdrom">
            <source file="{overlay2}"/>
            <target dev="sdb" bus="sata"/>
        </disk>
        <disk type="file" device="cdrom">
            <source file="{unpooled_cdrom}"/>
            <target dev="sdc" bus="sata"/>
        </disk>
    </devices>
</domain>
"""
    vol_xmls = {
        str(overlay2): (
            f"<volume><target><format type='qcow2'/></target>"
            f"<backingStore><path>{overlay1}</path></backingStore></volume>"
        ),
        str(overlay1): (
            f"<volume><target><format type='qcow2'/></target>"
            f"<backingStore><path>{base_no_ext}</path></backingStore></volume>"
        ),
        str(base_no_ext): "<volume><target><format type='raw'/></target></volume>",
        "/var/lib/libvirt/images/servera.qcow2": "<volume><target><format type='qcow2'/></target></volume>",
    }
    meta = VmMetadata(
        fleet=FleetName("rhel-lab"),
        source=Path("/tmp/kslauncher.toml"),
        network=NetworkName("default"),
        managed_network=None,
        ip=None,
        groups=(),
        ssh_users=(),
        ssh_key=None,
        ssh_key_generated=False,
        ssh_config=False,
        volumes=(Path("/var/lib/libvirt/images/servera.qcow2"),),
    )

    def respond(argv: list[str], _stdin: str | None) -> Result:
        sub = argv[3]
        if sub == "dumpxml":
            return Result(returncode=0, stdout=domain_xml, stderr="")
        if sub == "snapshot-list":
            return Result(returncode=0, stdout="", stderr="")
        if sub == "vol-dumpxml":
            xml = vol_xmls.get(argv[4], "")
            return Result(
                returncode=0 if xml else 1, stdout=xml, stderr="not found" if not xml else ""
            )
        return Result(returncode=0, stdout="", stderr="")

    plan = inspect_vm_volumes(FakeRunner(respond), VmName("servera"), meta)
    assert overlay2 in plan.managed_volumes
    assert overlay1 in plan.managed_volumes
    assert base_no_ext in plan.cdrom_paths
    assert base_no_ext not in plan.all_deletable
    assert unpooled_cdrom in plan.cdrom_paths
    assert unpooled_cdrom not in plan.all_deletable
    assert any(str(unpooled_cdrom) in w for w in plan.warnings)


def test_collect_other_domain_dependencies_resolves_shutoff_clone_and_stops_on_unreadable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = Path("/var/lib/libvirt/images/servera.qcow2")
    clone = Path("/var/lib/libvirt/images/servera.clone.qcow2")
    orphan = Path("/var/lib/libvirt/images/servera.1799999999")

    # Shut-off clone_vm's dumpxml omits <backingStore>; only vol-dumpxml reveals base.
    clone_dumpxml = f"""\
<domain><devices>
    <disk type="file" device="disk">
        <source file="{clone}"/>
        <target dev="sda" bus="sata"/>
    </disk>
</devices></domain>
"""
    servera_dumpxml = f"""\
<domain><devices>
    <disk type="file" device="disk">
        <source file="{base}"/>
        <target dev="sda" bus="sata"/>
    </disk>
</devices></domain>
"""
    vol_xmls = {
        str(clone): f"<volume><backingStore><path>{base}</path></backingStore></volume>",
        str(base): "<volume><target><format type='qcow2'/></target></volume>",
        str(orphan): f"<volume><backingStore><path>{base}</path></backingStore></volume>",
    }
    vol_list = (
        " Name                 Path\n"
        "--------------------------------------------------\n"
        f" servera.qcow2        {base}\n"
        f" servera.clone.qcow2  {clone}\n"
        f" servera.1799999999   {orphan}\n"
    )
    extra_domains: dict[str, str] = {}
    extra_snaps: dict[str, dict[str, str]] = {}
    qemu_img_outputs: dict[str, str] = {}

    def respond(argv: list[str], _stdin: str | None) -> Result:
        if argv[0] == "qemu-img":
            out = qemu_img_outputs.get(argv[-1], "")
            return Result(returncode=0 if out else 1, stdout=out, stderr="" if out else "denied")
        sub = argv[3]
        if sub == "list":
            names = ["servera", "clone_vm", *extra_domains]
            return Result(returncode=0, stdout="\n".join(names) + "\n", stderr="")
        if sub == "dumpxml":
            name = argv[4]
            if name == "clone_vm":
                return Result(returncode=0, stdout=clone_dumpxml, stderr="")
            if name in extra_domains:
                return Result(returncode=0, stdout=extra_domains[name], stderr="")
            return Result(returncode=0, stdout=servera_dumpxml, stderr="")
        if sub == "snapshot-list":
            snaps = extra_snaps.get(argv[4], {})
            return Result(returncode=0, stdout="\n".join(snaps) + "\n", stderr="")
        if sub == "snapshot-dumpxml":
            xml = extra_snaps.get(argv[4], {}).get(argv[5], "")
            return Result(returncode=0 if xml else 1, stdout=xml, stderr="")
        if sub == "pool-list":
            return Result(returncode=0, stdout="default\n", stderr="")
        if sub == "vol-pool":
            return Result(returncode=0, stdout="default\n", stderr="")
        if sub == "vol-list":
            return Result(returncode=0, stdout=vol_list, stderr="")
        if sub == "vol-dumpxml":
            xml = vol_xmls.get(argv[4], "")
            return Result(
                returncode=0 if xml else 1, stdout=xml, stderr="not found" if not xml else ""
            )
        return Result(returncode=0, stdout="", stderr="")

    runner = FakeRunner(respond)
    deps = collect_other_domain_dependencies(runner, excluding={VmName("servera")})
    assert deps[clone] == {VmName("clone_vm")}
    assert deps[base] == {VmName("clone_vm")}

    # Unattached orphan is flagged as UNTRACKED (extra_volumes), while clone_vm's disk is skipped.
    meta = VmMetadata(
        fleet=FleetName("rhel-lab"),
        source=Path("/tmp/kslauncher.toml"),
        network=NetworkName("default"),
        managed_network=None,
        ip=None,
        groups=(),
        ssh_users=(),
        ssh_key=None,
        ssh_key_generated=False,
        ssh_config=False,
        volumes=(base,),
    )
    plan = inspect_vm_volumes(runner, VmName("servera"), meta, other_domain_deps=deps)
    assert clone not in plan.all_deletable
    assert orphan in plan.extra_volumes
    assert orphan not in plan.managed_volumes

    # 1) Another VM with a stale snapshot path (nonexistent) and a missing disk (nonexistent)
    #    is skipped cleanly without blocking.
    stale_snap_path = tmp_path / "stale-vm.1798304501"
    missing_disk_path = tmp_path / "missing-disk.qcow2"
    extra_domains["stale_vm"] = f"""\
<domain><devices>
    <disk type="file" device="disk">
        <source file="{missing_disk_path}"/>
        <target dev="sda" bus="sata"/>
    </disk>
</devices></domain>
"""
    extra_snaps["stale_vm"] = {
        "s1": f"""\
<domainsnapshot>
    <name>s1</name>
    <creationTime>1700000100</creationTime>
    <disks>
        <disk name="sda" snapshot="external">
            <source file="{stale_snap_path}"/>
        </disk>
    </disks>
</domainsnapshot>
"""
    }
    deps_with_missing = collect_other_domain_dependencies(runner, excluding={VmName("servera")})
    assert deps_with_missing[base] == {VmName("clone_vm")}

    # 2) Another VM with a disk outside any libvirt storage pool falls back to
    #    `qemu-img info -U --backing-chain --output=json`.
    unpooled_dir = tmp_path / "unpooled"
    unpooled_dir.mkdir()
    unpooled_disk = unpooled_dir / "ext-clone.qcow2"
    unpooled_disk.write_bytes(b"qcow2")
    extra_domains["unpooled_vm"] = f"""\
<domain><devices>
    <disk type="file" device="disk">
        <source file="{unpooled_disk}"/>
        <target dev="sda" bus="sata"/>
    </disk>
</devices></domain>
"""
    qemu_img_outputs[str(unpooled_disk)] = json.dumps(
        [
            {"filename": str(unpooled_disk), "full-backing-filename": str(base)},
            {"filename": str(base)},
        ]
    )
    deps_with_unpooled = collect_other_domain_dependencies(runner, excluding={VmName("servera")})
    assert VmName("unpooled_vm") in deps_with_unpooled[unpooled_disk]
    assert VmName("unpooled_vm") in deps_with_unpooled[base]

    # 3) Existing disk outside any pool that qemu-img cannot inspect raises ExecutionError
    #    and suggests adding its parent directory as a storage pool.
    qemu_img_outputs.clear()
    with pytest.raises(
        ExecutionError,
        match=rf"cannot inspect backing chain.*unpooled_vm.*add {unpooled_dir} as a storage pool",
    ):
        collect_other_domain_dependencies(runner, excluding={VmName("servera")})

    # 4) PermissionError on stat() (NOT FileNotFoundError) must NOT skip the path.
    del extra_domains["unpooled_vm"]
    secret_disk = tmp_path / "restricted" / "disk.qcow2"
    extra_domains["secret_vm"] = f"""\
<domain><devices>
    <disk type="file" device="disk">
        <source file="{secret_disk}"/>
        <target dev="sda" bus="sata"/>
    </disk>
</devices></domain>
"""
    real_stat = Path.stat

    def fake_stat(self: Path, *, follow_symlinks: bool = True) -> object:
        if self == secret_disk:
            raise PermissionError(13, "Permission denied", str(self))
        return real_stat(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", fake_stat)
    with pytest.raises(
        ExecutionError,
        match=rf"cannot inspect backing chain.*secret_vm.*add {secret_disk.parent} as a storage pool",
    ):
        collect_other_domain_dependencies(runner, excluding={VmName("servera")})
