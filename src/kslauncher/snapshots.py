"""Internal snapshot engine: creation, listing, latest resolution, revert, and deletion."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from kslauncher.config import SnapshotName, VmName
from kslauncher.errors import BadInputError, ExecutionError, NotFoundError
from kslauncher.preflight import LIBVIRT_URI, virsh
from kslauncher.process import Clock, Runner

_SNAPSHOT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_OFFLINE_SHUTDOWN_TIMEOUT_SECONDS = 300.0


@dataclass(frozen=True, slots=True, kw_only=True)
class SnapshotDisk:
    """One disk entry (target device + backing chain) recorded in snapshot XML."""

    target: str | None
    chain: tuple[Path, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class SnapshotInfo:
    """Parsed metadata and disk paths for one libvirt snapshot."""

    name: SnapshotName
    creation_time: int | None
    state: str | None
    disks: tuple[SnapshotDisk, ...]
    is_external: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class SnapshotBatchResult:
    """Outcome of a parallel snapshot operation across one or more VMs."""

    succeeded: tuple[VmName, ...]
    failures: tuple[tuple[VmName, str], ...]


def validate_snapshot_name(raw: str) -> SnapshotName:
    """Validate and return a safe libvirt snapshot name."""
    if not _SNAPSHOT_NAME_RE.match(raw):
        raise BadInputError(
            f"invalid snapshot name {raw!r}: must start with an alphanumeric character and "
            "contain only letters, digits, '.', '_', ':', or '-'"
        )
    return SnapshotName(raw)


def default_snapshot_name(*, now: datetime | None = None) -> SnapshotName:
    """Return a shared UTC timestamp snapshot name for fleet-wide snapshot creation."""
    ts = datetime.now().astimezone() if now is None else now
    return SnapshotName(ts.strftime("%Y-%m-%dT%H-%M-%S"))


def collect_source_chain(disk_el: ET.Element) -> tuple[Path, ...]:
    """Walk file ``<source file=...>`` and nested ``<backingStore>`` elements under a ``<disk>``."""
    paths: list[Path] = []
    seen: set[Path] = set()

    def _add_source(el: ET.Element | None) -> None:
        if el is None:
            return
        raw = el.attrib.get("file", "")
        if raw.strip():
            path = Path(raw.strip())
            if path not in seen:
                seen.add(path)
                paths.append(path)

    _add_source(disk_el.find("source"))
    backing = disk_el.find("backingStore")
    while backing is not None:
        _add_source(backing.find("source"))
        backing = backing.find("backingStore")
    return tuple(paths)


def parse_snapshot_xml(xml_text: str, *, fallback_name: SnapshotName) -> SnapshotInfo:
    """Parse ``virsh snapshot-dumpxml`` output into a typed SnapshotInfo."""
    if not xml_text.strip():
        raise ExecutionError(f"empty snapshot XML returned for snapshot {fallback_name!r}")
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ExecutionError(
            f"invalid snapshot XML returned for snapshot {fallback_name!r}: {exc}"
        ) from exc

    name_text = (root.findtext("name") or "").strip()
    name = SnapshotName(name_text) if name_text else fallback_name

    creation_raw = (root.findtext("creationTime") or "").strip()
    try:
        creation_time: int | None = int(creation_raw) if creation_raw else None
    except ValueError:
        creation_time = None

    state_raw = (root.findtext("state") or "").strip()
    state = state_raw or None

    mem_el = root.find("memory")
    is_external = (
        mem_el is not None and mem_el.attrib.get("snapshot", "").strip().lower() == "external"
    )

    disks: list[SnapshotDisk] = []
    for disk_el in root.findall("./disks/disk"):
        if disk_el.attrib.get("snapshot", "").strip().lower() == "external":
            is_external = True
        target = disk_el.attrib.get("name", "").strip() or None
        chain = collect_source_chain(disk_el)
        if chain:
            disks.append(SnapshotDisk(target=target, chain=chain))

    return SnapshotInfo(
        name=name,
        creation_time=creation_time,
        state=state,
        disks=tuple(disks),
        is_external=is_external,
    )


def list_snapshots(runner: Runner, vm_name: VmName) -> tuple[SnapshotInfo, ...]:
    """Return parsed SnapshotInfo records for every snapshot on VM_NAME."""
    list_res = virsh(runner, "snapshot-list", str(vm_name), "--name")
    names = [SnapshotName(line.strip()) for line in list_res.stdout.splitlines() if line.strip()]
    infos: list[SnapshotInfo] = []
    for snap_name in names:
        xml_res = virsh(runner, "snapshot-dumpxml", str(vm_name), str(snap_name))
        infos.append(parse_snapshot_xml(xml_res.stdout, fallback_name=snap_name))
    return tuple(infos)


def count_snapshots(runner: Runner, vm_name: VmName) -> int:
    """Return the number of libvirt snapshots currently defined on VM_NAME."""
    list_res = virsh(runner, "snapshot-list", str(vm_name), "--name")
    return sum(1 for line in list_res.stdout.splitlines() if line.strip())


def sort_snapshots_by_time(snapshots: Sequence[SnapshotInfo]) -> tuple[SnapshotInfo, ...]:
    """Return snapshots ordered oldest-to-newest by ``<creationTime>`` (tie-broken by name)."""
    return tuple(
        sorted(
            snapshots,
            key=lambda s: (s.creation_time if s.creation_time is not None else -1, str(s.name)),
        )
    )


def latest_snapshot(snapshots: Sequence[SnapshotInfo]) -> SnapshotInfo | None:
    """Return the newest snapshot by ``<creationTime>``, or None when SNAPSHOTS is empty."""
    ordered = sort_snapshots_by_time(snapshots)
    return ordered[-1] if ordered else None


def format_snapshot_list(vm_snapshots: Sequence[tuple[VmName, Sequence[SnapshotInfo]]]) -> str:
    """Format per-VM snapshot lists as an aligned table."""
    rows: list[tuple[str, str, str, str]] = [("VM", "SNAPSHOT", "CREATED", "STATE")]
    for vm_name, snaps in vm_snapshots:
        ordered = sort_snapshots_by_time(snaps)
        if not ordered:
            rows.append((str(vm_name), "(none)", "-", "-"))
            continue
        for snap in ordered:
            if snap.creation_time is not None:
                created = datetime.fromtimestamp(snap.creation_time).strftime("%Y-%m-%d %H:%M:%S")
            else:
                created = "-"
            rows.append((str(vm_name), str(snap.name), created, snap.state or "-"))

    widths = [max(len(row[i]) for row in rows) for i in range(4)]
    lines = [
        f"{vm:<{widths[0]}}  {snap:<{widths[1]}}  {created:<{widths[2]}}  {state}".rstrip()
        for vm, snap, created, state in rows
    ]
    return "\n".join(lines)


def check_internal_snapshot_compatibility(domain_xml: str, vm_name: VmName) -> tuple[str, ...]:
    """Return human-readable errors for any writable disk or UEFI NVRAM that is not ``qcow2``."""
    if not domain_xml.strip():
        return ()
    try:
        root = ET.fromstring(domain_xml)
    except ET.ParseError:
        return ()

    issues: list[str] = []
    for disk_el in root.findall("./devices/disk"):
        device_type = disk_el.attrib.get("device", "disk")
        if device_type != "disk":
            continue
        if disk_el.find("readonly") is not None:
            continue
        driver_el = disk_el.find("driver")
        fmt = driver_el.attrib.get("type", "").strip().lower() if driver_el is not None else ""
        if fmt == "qcow2":
            continue
        target_el = disk_el.find("target")
        dev = target_el.attrib.get("dev", "").strip() if target_el is not None else ""
        source_el = disk_el.find("source")
        src = (
            (source_el.attrib.get("file") or source_el.attrib.get("dev") or "").strip()
            if source_el is not None
            else ""
        )
        label = f"{dev} ({src})" if dev and src else (dev or src or "<unknown>")
        issues.append(
            f"{vm_name}: writable disk {label} has format {fmt or 'unknown'!r} "
            "(internal snapshots require 'qcow2')"
        )

    nvram_el = root.find("./os/nvram")
    if nvram_el is not None:
        nvram_fmt = nvram_el.attrib.get("format", "").strip().lower()
        nvram_path = (nvram_el.text or "").strip()
        if (nvram_fmt and nvram_fmt != "qcow2") or (
            not nvram_fmt and nvram_path.lower().endswith((".fd", ".raw"))
        ):
            issues.append(
                f"{vm_name}: UEFI NVRAM {nvram_path or '(unnamed)'} has format "
                f"{nvram_fmt or 'raw'!r} (internal snapshots require 'qcow2' NVRAM)"
            )

    return tuple(issues)


def resolve_revert_plan(
    runner: Runner,
    vm_names: Sequence[VmName],
    *,
    snap_name: SnapshotName | None,
) -> tuple[tuple[VmName, SnapshotName], ...]:
    """Determine which snapshot each VM will revert to; fail fast if missing or external."""
    plan: list[tuple[VmName, SnapshotName]] = []
    missing_vms: list[str] = []
    no_snaps_vms: list[str] = []
    external_targets: list[str] = []

    for vm_name in vm_names:
        snaps = list_snapshots(runner, vm_name)
        chosen: SnapshotInfo | None
        if snap_name is not None:
            chosen = next((s for s in snaps if s.name == snap_name), None)
            if chosen is None:
                missing_vms.append(str(vm_name))
                continue
        else:
            chosen = latest_snapshot(snaps)
            if chosen is None:
                no_snaps_vms.append(str(vm_name))
                continue

        if chosen.is_external:
            external_targets.append(f"{vm_name} ({chosen.name})")
        else:
            plan.append((vm_name, chosen.name))

    if missing_vms:
        raise NotFoundError(f"snapshot {snap_name!r} not found on VM(s): {', '.join(missing_vms)}")
    if no_snaps_vms:
        raise NotFoundError(f"no snapshots found on VM(s): {', '.join(no_snaps_vms)}")
    if external_targets:
        raise BadInputError(
            "cannot revert external snapshot(s) with kslauncher: "
            f"{', '.join(external_targets)}; kslauncher manages internal snapshots only "
            f"(revert manually with `virsh --connect {LIBVIRT_URI} snapshot-revert <vm> <snap>`)"
        )

    return tuple(plan)


def create_snapshots(
    runner: Runner,
    clock: Clock,
    vm_names: Sequence[VmName],
    *,
    snap_name: SnapshotName,
    offline: bool = False,
) -> SnapshotBatchResult:
    """Create internal snapshots named SNAP_NAME across VM_NAMES in parallel.

    Validates that SNAP_NAME does not already exist and that every writable disk
    (and any UEFI NVRAM) is ``qcow2`` across all target VMs before modifying anything.
    When OFFLINE is True, shuts down running VMs gracefully first and leaves them shut off.
    """
    existing_dups: list[str] = []
    format_issues: list[str] = []
    for vm_name in vm_names:
        if any(s.name == snap_name for s in list_snapshots(runner, vm_name)):
            existing_dups.append(str(vm_name))
        xml_text = virsh(runner, "dumpxml", str(vm_name)).stdout
        format_issues.extend(check_internal_snapshot_compatibility(xml_text, vm_name))

    if existing_dups:
        raise BadInputError(
            f"snapshot {snap_name!r} already exists on VM(s): {', '.join(existing_dups)}"
        )
    if format_issues:
        raise BadInputError(
            "cannot create internal snapshot because incompatible storage was found:\n"
            + "\n".join(f"  {issue}" for issue in format_issues)
        )

    if offline:
        _shut_down_vms_for_offline_snapshot(runner, clock, vm_names)

    def _create_one(vm_name: VmName) -> tuple[VmName, str | None]:
        try:
            virsh(runner, "snapshot-create-as", str(vm_name), str(snap_name))
        except Exception as exc:  # noqa: BLE001
            return (vm_name, str(exc))
        return (vm_name, None)

    return _run_parallel(vm_names, _create_one)


def revert_snapshots(
    runner: Runner,
    plan: Sequence[tuple[VmName, SnapshotName]],
) -> SnapshotBatchResult:
    """Revert each VM in PLAN to its target internal snapshot in parallel."""
    plan_by_vm = dict(plan)

    def _revert_one(vm_name: VmName) -> tuple[VmName, str | None]:
        try:
            virsh(runner, "snapshot-revert", str(vm_name), str(plan_by_vm[vm_name]))
        except Exception as exc:  # noqa: BLE001
            return (vm_name, str(exc))
        return (vm_name, None)

    return _run_parallel([vm_name for vm_name, _ in plan], _revert_one)


def validate_delete_snapshots(
    runner: Runner,
    vm_names: Sequence[VmName],
    *,
    snap_name: SnapshotName,
) -> None:
    """Verify SNAP_NAME exists on all VM_NAMES and is not an external snapshot."""
    missing: list[str] = []
    external_targets: list[str] = []
    for vm_name in vm_names:
        snaps = list_snapshots(runner, vm_name)
        match = next((s for s in snaps if s.name == snap_name), None)
        if match is None:
            missing.append(str(vm_name))
        elif match.is_external:
            external_targets.append(f"{vm_name} ({match.name})")

    if missing:
        raise NotFoundError(f"snapshot {snap_name!r} not found on VM(s): {', '.join(missing)}")
    if external_targets:
        raise BadInputError(
            "cannot delete external snapshot(s) with kslauncher: "
            f"{', '.join(external_targets)}; kslauncher manages internal snapshots only "
            f"(delete manually with `virsh --connect {LIBVIRT_URI} snapshot-delete <vm> <snap>`)"
        )


def delete_snapshots(
    runner: Runner,
    vm_names: Sequence[VmName],
    *,
    snap_name: SnapshotName,
    validate: bool = True,
) -> SnapshotBatchResult:
    """Delete internal snapshot SNAP_NAME across VM_NAMES in parallel."""
    if validate:
        validate_delete_snapshots(runner, vm_names, snap_name=snap_name)

    def _delete_one(vm_name: VmName) -> tuple[VmName, str | None]:
        try:
            virsh(runner, "snapshot-delete", str(vm_name), str(snap_name))
        except Exception as exc:  # noqa: BLE001
            return (vm_name, str(exc))
        return (vm_name, None)

    return _run_parallel(vm_names, _delete_one)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _run_parallel(
    vm_names: Sequence[VmName],
    worker: Callable[[VmName], tuple[VmName, str | None]],
) -> SnapshotBatchResult:
    if len(vm_names) <= 1:
        outcomes = [worker(vm) for vm in vm_names]
    else:
        with ThreadPoolExecutor(max_workers=len(vm_names)) as pool:
            outcomes = list(pool.map(worker, vm_names))

    succeeded: list[VmName] = []
    failures: list[tuple[VmName, str]] = []
    for vm_name, error in outcomes:
        if error is None:
            succeeded.append(vm_name)
        else:
            failures.append((vm_name, error))
    return SnapshotBatchResult(succeeded=tuple(succeeded), failures=tuple(failures))


def _shut_down_vms_for_offline_snapshot(
    runner: Runner,
    clock: Clock,
    vm_names: Sequence[VmName],
) -> None:
    # Check ALL VM states before shutting any VM down.
    running: list[VmName] = []
    unsuitable: list[str] = []
    for vm_name in vm_names:
        state = virsh(runner, "domstate", str(vm_name)).stdout.strip()
        if state == "shut off":
            continue
        if state == "running":
            running.append(vm_name)
        else:
            unsuitable.append(f"{vm_name} ({state})")

    if unsuitable:
        raise ExecutionError(
            "cannot run --offline snapshot because VM(s) cannot receive ACPI shutdown: "
            f"{', '.join(unsuitable)}; resume or stop them first"
        )

    for vm_name in running:
        virsh(runner, "shutdown", str(vm_name))

    pending = list(running)
    deadline = clock.now() + _OFFLINE_SHUTDOWN_TIMEOUT_SECONDS
    while pending:
        still_running: list[VmName] = []
        for vm_name in pending:
            if virsh(runner, "domstate", str(vm_name)).stdout.strip() != "shut off":
                still_running.append(vm_name)
        pending = still_running
        if pending:
            if clock.now() >= deadline:
                names = ", ".join(str(name) for name in pending)
                raise ExecutionError(
                    f"timed out waiting for VM(s) to shut off for --offline snapshot: {names}"
                )
            clock.sleep(2.0)
