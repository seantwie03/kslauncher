"""Unit tests for Phase 2 internal snapshot engine."""

from datetime import UTC, datetime

import pytest

from kslauncher.config import SnapshotName, VmName
from kslauncher.errors import BadInputError, ExecutionError, NotFoundError
from kslauncher.process import Result
from kslauncher.snapshots import (
    SnapshotInfo,
    check_internal_snapshot_compatibility,
    count_snapshots,
    create_snapshots,
    default_snapshot_name,
    delete_snapshots,
    format_snapshot_list,
    latest_snapshot,
    parse_snapshot_xml,
    resolve_revert_plan,
    revert_snapshots,
    sort_snapshots_by_time,
    validate_snapshot_name,
)
from tests.fakes import FakeClock, FakeRunner

QCOW2_UEFI_XML = """\
<domain>
    <os firmware="efi">
        <loader readonly="yes" type="pflash" format="qcow2">/usr/share/edk2/ovmf/OVMF_CODE.qcow2</loader>
        <nvram format="qcow2">/var/lib/libvirt/qemu/nvram/servera_VARS.qcow2</nvram>
    </os>
    <devices>
        <disk type="file" device="cdrom">
            <target dev="sda" bus="sata"/>
            <readonly/>
        </disk>
        <disk type="file" device="cdrom">
            <driver name="qemu" type="raw"/>
            <source file="/var/lib/libvirt/images/isos/rhel-10.0-x86_64-dvd.iso"/>
            <target dev="sdb" bus="sata"/>
            <readonly/>
        </disk>
        <disk type="file" device="disk">
            <driver name="qemu" type="qcow2" discard="unmap"/>
            <source file="/var/lib/libvirt/images/servera.qcow2"/>
            <target dev="sdc" bus="sata"/>
        </disk>
        <disk type="file" device="disk">
            <driver name="qemu" type="qcow2" discard="unmap"/>
            <source file="/var/lib/libvirt/images/servera-1.qcow2"/>
            <target dev="sdd" bus="sata"/>
        </disk>
        <disk type="file" device="disk">
            <driver name="qemu" type="raw"/>
            <source file="/var/lib/libvirt/images/readonly-data.raw"/>
            <target dev="vdb" bus="virtio"/>
            <readonly/>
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


def test_check_internal_snapshot_compatibility_flags_non_qcow2_disks_and_raw_nvram() -> None:
    assert check_internal_snapshot_compatibility(QCOW2_UEFI_XML, VmName("servera")) == ()

    bad_xml = """\
<domain>
    <os>
        <nvram format="raw">/var/lib/libvirt/qemu/nvram/servera_VARS.fd</nvram>
    </os>
    <devices>
        <disk type="file" device="disk">
            <driver name="qemu" type="raw"/>
            <source file="/var/lib/libvirt/images/scratch.raw"/>
            <target dev="vdb" bus="virtio"/>
        </disk>
        <disk type="file" device="disk">
            <source file="/var/lib/libvirt/images/no-driver.img"/>
            <target dev="vdc" bus="virtio"/>
        </disk>
    </devices>
</domain>
"""
    issues = check_internal_snapshot_compatibility(bad_xml, VmName("servera"))
    assert len(issues) == 3
    assert "vdb (/var/lib/libvirt/images/scratch.raw)" in issues[0]
    assert "'raw'" in issues[0]
    assert "vdc (/var/lib/libvirt/images/no-driver.img)" in issues[1]
    assert "'unknown'" in issues[1]
    assert "UEFI NVRAM" in issues[2]


def test_timestamp_sorting_and_uneven_vm_latest_resolution() -> None:
    s1 = SnapshotInfo(
        name=SnapshotName("b-older"),
        creation_time=1700000100,
        state="running",
        disks=(),
    )
    s2 = SnapshotInfo(
        name=SnapshotName("a-newest"),
        creation_time=1700000500,
        state="shutoff",
        disks=(),
    )
    s3 = SnapshotInfo(
        name=SnapshotName("middle"),
        creation_time=1700000300,
        state="running",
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

    with pytest.raises(NotFoundError, match=r"snapshot 'lvm' not found on VM\(s\): serverb"):
        resolve_revert_plan(
            FakeRunner(respond),
            [VmName("servera"), VmName("serverb")],
            snap_name=SnapshotName("lvm"),
        )


def test_create_snapshots_plain_command_offline_and_partial_failure() -> None:
    states = {"servera": "running", "serverb": "running"}
    create_calls: list[list[str]] = []

    def respond(argv: list[str], _stdin: str | None) -> Result:
        sub = argv[3]
        vm = argv[4]
        if sub == "snapshot-list":
            return Result(returncode=0, stdout="", stderr="")
        if sub == "dumpxml":
            return Result(returncode=0, stdout=QCOW2_UEFI_XML, stderr="")
        if sub == "domstate":
            return Result(returncode=0, stdout=f"{states[vm]}\n", stderr="")
        if sub == "shutdown":
            states[vm] = "shut off"
            return Result(returncode=0, stdout="", stderr="")
        if sub == "snapshot-create-as":
            create_calls.append(argv)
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
    assert len(create_calls) == 2
    for call in create_calls:
        assert "--memspec" not in call
        assert "--diskspec" not in call
        assert "--disk-only" not in call
        assert call[3:] == ["snapshot-create-as", call[4], "before-lab"]


def test_create_snapshots_rejects_raw_disk_before_shutting_down_or_creating() -> None:
    raw_disk_xml = """\
<domain><devices>
    <disk type="file" device="disk">
        <driver name="qemu" type="raw"/>
        <source file="/var/lib/libvirt/images/raw-extra.img"/>
        <target dev="vdb" bus="virtio"/>
    </disk>
</devices></domain>
"""
    mutating_calls: list[str] = []

    def respond(argv: list[str], _stdin: str | None) -> Result:
        sub = argv[3]
        vm = argv[4]
        if sub == "snapshot-list":
            return Result(returncode=0, stdout="", stderr="")
        if sub == "dumpxml":
            return Result(
                returncode=0,
                stdout=raw_disk_xml if vm == "serverb" else QCOW2_UEFI_XML,
                stderr="",
            )
        if sub in {"shutdown", "snapshot-create-as"}:
            mutating_calls.append(sub)
        return Result(returncode=0, stdout="", stderr="")

    with pytest.raises(BadInputError, match=r"serverb: writable disk vdb.*raw-extra\.img.*'raw'"):
        create_snapshots(
            FakeRunner(respond),
            FakeClock(),
            [VmName("servera"), VmName("serverb")],
            snap_name=SnapshotName("s1"),
            offline=True,
        )
    assert mutating_calls == []


def test_create_snapshots_offline_checks_all_states_before_shutting_any_down() -> None:
    states = {"servera": "running", "serverb": "paused"}
    shutdowns: list[str] = []

    def respond(argv: list[str], _stdin: str | None) -> Result:
        sub = argv[3]
        vm = argv[4]
        if sub == "snapshot-list":
            return Result(returncode=0, stdout="", stderr="")
        if sub == "dumpxml":
            return Result(returncode=0, stdout=QCOW2_UEFI_XML, stderr="")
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


def test_revert_and_delete_snapshots_parallel_and_partial_failures() -> None:
    snap_xml = (
        "<domainsnapshot><name>s1</name><creationTime>1700000100</creationTime></domainsnapshot>"
    )
    reverted: list[str] = []
    deleted: list[str] = []

    def respond(argv: list[str], _stdin: str | None) -> Result:
        sub = argv[3]
        vm = argv[4]
        if sub == "snapshot-list":
            return Result(returncode=0, stdout="s1\n", stderr="")
        if sub == "snapshot-dumpxml":
            return Result(returncode=0, stdout=snap_xml, stderr="")
        if sub == "snapshot-revert":
            reverted.append(vm)
            if vm == "serverb":
                return Result(returncode=1, stdout="", stderr="revert failed for serverb")
            return Result(returncode=0, stdout="", stderr="")
        if sub == "snapshot-delete":
            deleted.append(vm)
            if vm == "serverc":
                return Result(returncode=1, stdout="", stderr="delete failed for serverc")
            return Result(returncode=0, stdout="", stderr="")
        return Result(returncode=0, stdout="", stderr="")

    runner = FakeRunner(respond)

    rev = revert_snapshots(
        runner,
        [
            (VmName("servera"), SnapshotName("s1")),
            (VmName("serverb"), SnapshotName("s1")),
            (VmName("serverc"), SnapshotName("s1")),
        ],
    )
    assert set(reverted) == {"servera", "serverb", "serverc"}
    assert rev.succeeded == (VmName("servera"), VmName("serverc"))
    assert len(rev.failures) == 1
    assert rev.failures[0][0] == VmName("serverb")

    rm = delete_snapshots(
        runner,
        [VmName("servera"), VmName("serverb"), VmName("serverc")],
        snap_name=SnapshotName("s1"),
    )
    assert set(deleted) == {"servera", "serverb", "serverc"}
    assert rm.succeeded == (VmName("servera"), VmName("serverb"))
    assert len(rm.failures) == 1
    assert rm.failures[0][0] == VmName("serverc")

    formatted = format_snapshot_list(
        [
            (
                VmName("servera"),
                [
                    SnapshotInfo(
                        name=SnapshotName("s1"),
                        creation_time=1700000100,
                        state="running",
                        disks=(),
                    )
                ],
            ),
            (VmName("serverb"), []),
        ]
    )
    assert "VM" in formatted and "s1" in formatted and "serverb" in formatted


def test_snapshot_xml_errors_count_errors_and_external_snapshot_revert_refusal() -> None:
    with pytest.raises(ExecutionError, match="empty snapshot XML"):
        parse_snapshot_xml("   ", fallback_name=SnapshotName("s1"))
    with pytest.raises(ExecutionError, match="invalid snapshot XML"):
        parse_snapshot_xml("<domainsnapshot><broken", fallback_name=SnapshotName("s1"))

    err_runner = FakeRunner(lambda _a, _s: Result(returncode=1, stdout="", stderr="virsh err"))
    with pytest.raises(ExecutionError):
        count_snapshots(err_runner, VmName("servera"))

    ext_xml = """\
<domainsnapshot>
    <name>ext1</name>
    <creationTime>1700000500</creationTime>
    <memory snapshot="external" file="/var/lib/libvirt/images/servera.mem"/>
    <disks>
        <disk name="sda" snapshot="external">
            <source file="/var/lib/libvirt/images/servera.ext1"/>
        </disk>
    </disks>
</domainsnapshot>
"""
    ext_info = parse_snapshot_xml(ext_xml, fallback_name=SnapshotName("ext1"))
    assert ext_info.is_external is True

    delete_calls: list[str] = []

    def respond(argv: list[str], _stdin: str | None) -> Result:
        sub = argv[3]
        if sub == "snapshot-list":
            return Result(returncode=0, stdout="ext1\n", stderr="")
        if sub == "snapshot-dumpxml":
            return Result(returncode=0, stdout=ext_xml, stderr="")
        if sub == "snapshot-delete":
            delete_calls.append(argv[4])
        return Result(returncode=0, stdout="", stderr="")

    runner = FakeRunner(respond)
    with pytest.raises(
        BadInputError, match=r"cannot revert external snapshot\(s\).*servera \(ext1\)"
    ):
        resolve_revert_plan(runner, [VmName("servera")], snap_name=None)

    with pytest.raises(
        BadInputError, match=r"cannot delete external snapshot\(s\).*servera \(ext1\)"
    ):
        delete_snapshots(runner, [VmName("servera")], snap_name=SnapshotName("ext1"))
    assert delete_calls == []
