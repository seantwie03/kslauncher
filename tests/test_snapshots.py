"""Unit tests for Phase 2 external snapshot engine."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from kslauncher.config import SnapshotName, VmName
from kslauncher.errors import BadInputError, ExecutionError, NotFoundError
from kslauncher.process import Result
from kslauncher.snapshots import (
    SnapshotInfo,
    build_snapshot_create_command,
    create_snapshots,
    default_snapshot_name,
    delete_snapshots,
    extract_snapshot_targets,
    format_snapshot_list,
    latest_snapshot,
    resolve_revert_plan,
    revert_snapshots,
    sort_snapshots_by_time,
    validate_snapshot_name,
)
from tests.fakes import FakeClock, FakeRunner

MULTI_DISK_CDROM_XML = """\
<domain>
    <devices>
        <disk type="file" device="cdrom">
            <target dev="sda" bus="sata"/>
        </disk>
        <disk type="file" device="cdrom">
            <source file="/var/lib/libvirt/images/isos/rhel-10.0-x86_64-dvd.iso"/>
            <target dev="sdb" bus="sata"/>
        </disk>
        <disk type="file" device="disk">
            <source file="/var/lib/libvirt/images/servera.qcow2"/>
            <target dev="sdc" bus="sata"/>
        </disk>
        <disk type="file" device="disk">
            <source file="/var/lib/libvirt/images/servera-1.qcow2"/>
            <target dev="sdd" bus="sata"/>
        </disk>
    </devices>
</domain>
"""


def test_validate_and_default_snapshot_name() -> None:
    assert validate_snapshot_name("before-lvm-lab") == SnapshotName("before-lvm-lab")
    assert validate_snapshot_name("2026-12-26T10:05:00") == SnapshotName("2026-12-26T10:05:00")

    for bad in ("", "../escape", "bad name", "a/b", "-leading"):
        with pytest.raises(BadInputError, match="invalid snapshot name"):
            validate_snapshot_name(bad)

    fixed = datetime(2026, 12, 26, 10, 5, 30, tzinfo=UTC)
    assert default_snapshot_name(now=fixed) == SnapshotName("2026-12-26T10-05-30")


def test_extract_targets_and_live_vs_offline_command_generation() -> None:
    targets = extract_snapshot_targets(MULTI_DISK_CDROM_XML)
    assert targets.hard_disk_targets == ("sdc", "sdd")
    assert targets.cdrom_targets == ("sda", "sdb")
    assert targets.memory_dir == Path("/var/lib/libvirt/images")

    live_cmd = build_snapshot_create_command(
        VmName("servera"),
        SnapshotName("fresh"),
        state="running",
        targets=targets,
    )
    assert "--atomic" in live_cmd
    assert "--disk-only" not in live_cmd
    assert "--memspec" in live_cmd
    assert "file=/var/lib/libvirt/images/servera-mem.fresh,snapshot=external" in live_cmd
    assert "sdc,snapshot=external" in live_cmd
    assert "sdd,snapshot=external" in live_cmd
    assert "sda,snapshot=no" in live_cmd
    assert "sdb,snapshot=no" in live_cmd

    offline_cmd = build_snapshot_create_command(
        VmName("servera"),
        SnapshotName("fresh"),
        state="shut off",
        targets=targets,
    )
    assert "--disk-only" in offline_cmd
    assert "--atomic" in offline_cmd
    assert "--memspec" not in offline_cmd
    assert "sda,snapshot=no" in offline_cmd
    assert "sdb,snapshot=no" in offline_cmd


def test_timestamp_sorting_and_uneven_vm_latest_resolution() -> None:
    s1 = SnapshotInfo(
        name=SnapshotName("b-older"),
        creation_time=1700000100,
        state="running",
        memory_file=None,
        disks=(),
    )
    s2 = SnapshotInfo(
        name=SnapshotName("a-newest"),
        creation_time=1700000500,
        state="shutoff",
        memory_file=None,
        disks=(),
    )
    s3 = SnapshotInfo(
        name=SnapshotName("middle"),
        creation_time=1700000300,
        state="running",
        memory_file=None,
        disks=(),
    )
    assert [s.name for s in sort_snapshots_by_time([s2, s1, s3])] == [
        SnapshotName("b-older"),
        SnapshotName("middle"),
        SnapshotName("a-newest"),
    ]
    assert latest_snapshot([s1, s2, s3]) == s2
    assert latest_snapshot([]) is None

    snaps_xml: dict[str, dict[str, str]] = {
        "servera": {
            "base": "<domainsnapshot><name>base</name><creationTime>100</creationTime></domainsnapshot>",
            "lvm": "<domainsnapshot><name>lvm</name><creationTime>300</creationTime></domainsnapshot>",
        },
        "serverb": {
            "base": "<domainsnapshot><name>base</name><creationTime>200</creationTime></domainsnapshot>",
        },
    }

    def respond(argv: list[str], _stdin: str | None) -> Result:
        sub = argv[3]
        vm = argv[4]
        if sub == "snapshot-list":
            return Result(returncode=0, stdout="\n".join(snaps_xml[vm]) + "\n", stderr="")
        if sub == "snapshot-dumpxml":
            return Result(returncode=0, stdout=snaps_xml[vm][argv[5]], stderr="")
        return Result(returncode=0, stdout="", stderr="")

    plan = resolve_revert_plan(
        FakeRunner(respond), [VmName("servera"), VmName("serverb")], snap_name=None
    )
    assert plan == (
        (VmName("servera"), SnapshotName("lvm")),
        (VmName("serverb"), SnapshotName("base")),
    )

    with pytest.raises(NotFoundError, match="snapshot 'lvm' not found on VM\\(s\\): serverb"):
        resolve_revert_plan(
            FakeRunner(respond),
            [VmName("servera"), VmName("serverb")],
            snap_name=SnapshotName("lvm"),
        )


def test_create_snapshots_offline_and_partial_failure() -> None:
    states = {"servera": "running", "serverb": "running"}

    def respond(argv: list[str], _stdin: str | None) -> Result:
        sub = argv[3]
        vm = argv[4]
        if sub == "snapshot-list":
            return Result(returncode=0, stdout="", stderr="")
        if sub == "dumpxml":
            return Result(returncode=0, stdout=MULTI_DISK_CDROM_XML, stderr="")
        if sub == "domstate":
            return Result(returncode=0, stdout=f"{states[vm]}\n", stderr="")
        if sub == "shutdown":
            states[vm] = "shut off"
            return Result(returncode=0, stdout="", stderr="")
        if sub == "snapshot-create-as":
            assert "--disk-only" in argv
            if vm == "serverb":
                return Result(returncode=1, stdout="", stderr="disk full")
            return Result(returncode=0, stdout="", stderr="")
        return Result(returncode=0, stdout="", stderr="")

    result = create_snapshots(
        FakeRunner(respond),
        FakeClock(),
        [VmName("servera"), VmName("serverb")],
        snap_name=SnapshotName("before-lab"),
        offline=True,
    )
    assert result.succeeded == (VmName("servera"),)
    assert len(result.failures) == 1
    assert result.failures[0][0] == VmName("serverb")
    assert "disk full" in result.failures[0][1]


def test_create_snapshots_offline_checks_all_states_before_shutting_any_down() -> None:
    states = {"servera": "running", "serverb": "paused"}
    shutdowns: list[str] = []

    def respond(argv: list[str], _stdin: str | None) -> Result:
        sub = argv[3]
        vm = argv[4]
        if sub == "snapshot-list":
            return Result(returncode=0, stdout="", stderr="")
        if sub == "dumpxml":
            return Result(returncode=0, stdout=MULTI_DISK_CDROM_XML, stderr="")
        if sub == "domstate":
            return Result(returncode=0, stdout=f"{states[vm]}\n", stderr="")
        if sub == "shutdown":
            shutdowns.append(vm)
            states[vm] = "shut off"
            return Result(returncode=0, stdout="", stderr="")
        return Result(returncode=0, stdout="", stderr="")

    with pytest.raises(ExecutionError, match="serverb.*paused"):
        create_snapshots(
            FakeRunner(respond),
            FakeClock(),
            [VmName("servera"), VmName("serverb")],
            snap_name=SnapshotName("before-lab"),
            offline=True,
        )
    assert shutdowns == []
    assert states["servera"] == "running"


def test_revert_preserves_post_snapshot_disk_and_branching_snapshots_and_delete_cleans_mem(
    tmp_path: Path,
) -> None:
    mem_file = tmp_path / "servera-mem.s1"
    mem_file.write_bytes(b"mem")
    snap_xml = f"""\
<domainsnapshot>
    <name>s1</name>
    <creationTime>1700000100</creationTime>
    <state>running</state>
    <memory snapshot="external" file="{mem_file}"/>
    <disks>
        <disk name="sda" snapshot="external">
            <source file="/var/lib/libvirt/images/servera.s1"/>
        </disk>
    </disks>
    <domain>
        <devices>
            <disk type="file" device="cdrom">
                <source file="/var/lib/libvirt/images/isos/rhel.1700000100"/>
                <backingStore type="file">
                    <source file="/var/lib/libvirt/images/isos/rhel.iso"/>
                </backingStore>
            </disk>
        </devices>
    </domain>
</domainsnapshot>
"""
    post_snap_disk = tmp_path / "my-data.qcow2"
    post_snap_disk.write_bytes(b"user-data")
    vol_deletes: list[str] = []

    def respond(argv: list[str], _stdin: str | None) -> Result:
        sub = argv[3]
        if sub == "vol-delete":
            vol_deletes.append(argv[4])
            return Result(returncode=0, stdout="", stderr="")
        if sub == "snapshot-revert":
            return Result(returncode=0, stdout="", stderr="")
        if sub == "snapshot-list":
            return Result(returncode=0, stdout="s1\n", stderr="")
        if sub == "snapshot-dumpxml":
            return Result(returncode=0, stdout=snap_xml, stderr="")
        if sub == "snapshot-delete":
            return Result(returncode=0, stdout="", stderr="")
        return Result(returncode=0, stdout="", stderr="")

    runner = FakeRunner(respond)
    clock = FakeClock()

    # Revert must not delete any disk/CD-ROM files itself (so post-snapshot disks and
    # branching snapshots survive).
    rev = revert_snapshots(
        runner,
        clock,
        [(VmName("servera"), SnapshotName("s1"))],
    )
    assert rev.succeeded == (VmName("servera"),)
    assert rev.failures == ()
    assert vol_deletes == []
    assert post_snap_disk.exists()
    assert clock.slept == []  # single VM needs no inter-VM delay

    deleted_paths: list[Path] = []

    def fake_delete(_runner: object, paths: object) -> tuple[str, ...]:
        assert isinstance(paths, list)
        for p in paths:
            assert isinstance(p, Path)
            deleted_paths.append(p)
        return ()

    rm = delete_snapshots(
        runner,
        [VmName("servera")],
        snap_name=SnapshotName("s1"),
        delete_volumes_fn=fake_delete,
    )
    assert rm.succeeded == (VmName("servera"),)
    assert deleted_paths == [mem_file]

    formatted = format_snapshot_list(
        [
            (
                VmName("servera"),
                [
                    SnapshotInfo(
                        name=SnapshotName("s1"),
                        creation_time=1700000100,
                        state="running",
                        memory_file=None,
                        disks=(),
                    )
                ],
            ),
            (VmName("serverb"), []),
        ]
    )
    assert "VM" in formatted and "s1" in formatted and "serverb" in formatted


def test_revert_serializes_shared_iso_and_reports_all_failures() -> None:
    clock = FakeClock(start=1700000000.0)
    seen_overlays: set[str] = set()
    revert_timestamps: list[int] = []

    def respond(argv: list[str], _stdin: str | None) -> Result:
        sub = argv[3]
        vm = argv[4]
        if sub == "snapshot-revert":
            ts = int(clock.now())
            revert_timestamps.append(ts)
            overlay = f"/var/lib/libvirt/images/isos/rhel.{ts}"
            if overlay in seen_overlays:
                return Result(returncode=1, stdout="", stderr=f"collision on {overlay}")
            seen_overlays.add(overlay)
            if vm in {"serverb", "serverd"}:
                return Result(returncode=1, stdout="", stderr=f"revert failed for {vm}")
            return Result(returncode=0, stdout="", stderr="")
        return Result(returncode=0, stdout="", stderr="")

    result = revert_snapshots(
        FakeRunner(respond),
        clock,
        [
            (VmName("servera"), SnapshotName("s1")),
            (VmName("serverb"), SnapshotName("s1")),
            (VmName("serverc"), SnapshotName("s1")),
            (VmName("serverd"), SnapshotName("s1")),
        ],
    )
    # All 4 VMs attempted sequentially across distinct seconds; failures don't short-circuit.
    assert len(set(revert_timestamps)) == 4
    assert len(clock.slept) == 3
    assert all(delay >= 1.0 for delay in clock.slept)
    assert result.succeeded == (VmName("servera"), VmName("serverc"))
    assert [vm for vm, _ in result.failures] == [VmName("serverb"), VmName("serverd")]
    assert "revert failed for serverb" in result.failures[0][1]
    assert "revert failed for serverd" in result.failures[1][1]


def test_delete_snapshots_sequential_continues_after_failures() -> None:
    snap_xml = "<domainsnapshot><name>s1</name><creationTime>100</creationTime></domainsnapshot>"
    deleted_order: list[str] = []

    def respond(argv: list[str], _stdin: str | None) -> Result:
        sub = argv[3]
        if sub == "snapshot-list":
            return Result(returncode=0, stdout="s1\n", stderr="")
        if sub == "snapshot-dumpxml":
            return Result(returncode=0, stdout=snap_xml, stderr="")
        if sub == "dumpxml":
            return Result(returncode=0, stdout=MULTI_DISK_CDROM_XML, stderr="")
        if sub == "vol-dumpxml":
            return Result(
                returncode=0,
                stdout="<volume><target><format type='raw'/></target></volume>",
                stderr="",
            )
        if sub == "snapshot-delete":
            vm = argv[4]
            deleted_order.append(vm)
            if vm == "serverb":
                return Result(returncode=1, stdout="", stderr="merge error on serverb")
            return Result(returncode=0, stdout="", stderr="")
        return Result(returncode=0, stdout="", stderr="")

    result = delete_snapshots(
        FakeRunner(respond),
        [VmName("servera"), VmName("serverb"), VmName("serverc")],
        snap_name=SnapshotName("s1"),
        delete_volumes_fn=lambda _r, _p: (),
    )
    assert deleted_order == ["servera", "serverb", "serverc"]
    assert result.succeeded == (VmName("servera"), VmName("serverc"))
    assert len(result.failures) == 1
    assert result.failures[0][0] == VmName("serverb")
    assert "merge error on serverb" in result.failures[0][1]


def test_delete_snapshots_after_revert_shared_iso_running_vs_shut_off() -> None:
    iso = "/var/lib/libvirt/images/isos/rhel.iso"
    overlay_a = "/var/lib/libvirt/images/isos/rhel.1700000100"
    snap_xml = "<domainsnapshot><name>s1</name><creationTime>100</creationTime></domainsnapshot>"

    states = {"servera": "running", "serverb": "running"}
    domain_xmls = {
        "servera": (
            f"<domain><devices><disk type='file' device='cdrom'>"
            f"<source file='{overlay_a}'/><target dev='sr0' bus='sata'/>"
            f"</disk></devices></domain>"
        ),
        "serverb": (
            f"<domain><devices><disk type='file' device='cdrom'>"
            f"<source file='{iso}'/><target dev='sr0' bus='sata'/>"
            f"</disk></devices></domain>"
        ),
    }
    vol_xmls = {
        overlay_a: f"<volume><backingStore><path>{iso}</path></backingStore></volume>",
        iso: "<volume><target><format type='raw'/></target></volume>",
    }
    delete_calls: list[str] = []

    def respond(argv: list[str], _stdin: str | None) -> Result:
        sub = argv[3]
        if sub == "list":
            return Result(returncode=0, stdout="servera\nserverb\n", stderr="")
        if sub == "domstate":
            return Result(returncode=0, stdout=f"{states[argv[4]]}\n", stderr="")
        if sub == "dumpxml":
            return Result(returncode=0, stdout=domain_xmls[argv[4]], stderr="")
        if sub == "vol-dumpxml":
            xml = vol_xmls.get(argv[4], "")
            return Result(returncode=0 if xml else 1, stdout=xml, stderr="")
        if sub == "snapshot-list":
            return Result(returncode=0, stdout="s1\n", stderr="")
        if sub == "snapshot-dumpxml":
            return Result(returncode=0, stdout=snap_xml, stderr="")
        if sub == "snapshot-delete":
            delete_calls.append(argv[4])
            return Result(returncode=0, stdout="", stderr="")
        return Result(returncode=0, stdout="", stderr="")

    runner = FakeRunner(respond)

    # Case 1: Both VMs running -> refuses before calling snapshot-delete and lists both VMs.
    with pytest.raises(BadInputError, match=r"shut down these VM\(s\) first.*servera, serverb"):
        delete_snapshots(
            runner,
            [VmName("servera"), VmName("serverb")],
            snap_name=SnapshotName("s1"),
            delete_volumes_fn=lambda _r, _p: (),
        )
    assert delete_calls == []

    # Case 2: Target servera is shut off, but serverb is still running using the shared ISO.
    states["servera"] = "shut off"
    with pytest.raises(BadInputError, match=r"shut down these VM\(s\) first.*serverb"):
        delete_snapshots(
            runner,
            [VmName("servera")],
            snap_name=SnapshotName("s1"),
            delete_volumes_fn=lambda _r, _p: (),
        )
    assert delete_calls == []

    # Case 3: Both VMs shut off -> snapshot-delete runs sequentially and succeeds.
    states["serverb"] = "shut off"
    res = delete_snapshots(
        runner,
        [VmName("servera"), VmName("serverb")],
        snap_name=SnapshotName("s1"),
        delete_volumes_fn=lambda _r, _p: (),
    )
    assert res.succeeded == (VmName("servera"), VmName("serverb"))
    assert res.failures == ()
    assert delete_calls == ["servera", "serverb"]
