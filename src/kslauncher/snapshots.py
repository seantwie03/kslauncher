"""Snapshot XML reading and metadata extraction (Phase 1 read-only support)."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

from kslauncher.config import SnapshotName, VmName
from kslauncher.errors import ExecutionError
from kslauncher.preflight import virsh
from kslauncher.process import Runner


@dataclass(frozen=True, slots=True, kw_only=True)
class SnapshotDisk:
    """One disk entry (target device + backing chain) recorded in snapshot XML."""

    target: str | None
    chain: tuple[Path, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class SnapshotInfo:
    """Parsed metadata and external file paths for one libvirt snapshot."""

    name: SnapshotName
    creation_time: int | None
    state: str | None
    memory_file: Path | None
    disks: tuple[SnapshotDisk, ...]

    @property
    def disk_paths(self) -> tuple[Path, ...]:
        seen: set[Path] = set()
        ordered: list[Path] = []
        for disk in self.disks:
            for path in disk.chain:
                if path not in seen:
                    seen.add(path)
                    ordered.append(path)
        return tuple(ordered)


def collect_source_chain(element: ET.Element) -> tuple[Path, ...]:
    """Walk ``<source file='...'>`` and nested ``<backingStore>`` from top overlay to base."""
    paths: list[Path] = []
    seen: set[Path] = set()
    current: ET.Element | None = element
    while current is not None:
        source_el = current.find("source")
        if source_el is not None:
            raw_file = source_el.attrib.get("file", "").strip()
            if raw_file:
                path = Path(raw_file)
                if path not in seen:
                    seen.add(path)
                    paths.append(path)
        current = current.find("backingStore")
    return tuple(paths)


def list_snapshot_names(runner: Runner, vm_name: VmName) -> tuple[SnapshotName, ...]:
    """Return all snapshot names defined for VM_NAME (fails on virsh error)."""
    res = virsh(runner, "snapshot-list", str(vm_name), "--name", check=True)
    return tuple(SnapshotName(line.strip()) for line in res.stdout.splitlines() if line.strip())


def count_snapshots(runner: Runner, vm_name: VmName) -> int:
    """Return the number of snapshots currently attached to VM_NAME."""
    return len(list_snapshot_names(runner, vm_name))


def list_snapshots(runner: Runner, vm_name: VmName) -> tuple[SnapshotInfo, ...]:
    """Read full XML details for every snapshot of VM_NAME (fails on virsh/XML error)."""
    infos: list[SnapshotInfo] = []
    for snap_name in list_snapshot_names(runner, vm_name):
        res = virsh(runner, "snapshot-dumpxml", str(vm_name), str(snap_name), check=True)
        infos.append(parse_snapshot_xml(res.stdout, fallback_name=snap_name))
    return tuple(infos)


def parse_snapshot_xml(xml_text: str, *, fallback_name: SnapshotName) -> SnapshotInfo:
    """Parse ``virsh snapshot-dumpxml`` output into a SnapshotInfo."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ExecutionError(f"failed to parse snapshot XML for {fallback_name!r}: {exc}") from exc

    name_text = (root.findtext("name") or "").strip()
    name = SnapshotName(name_text) if name_text else fallback_name

    creation_time: int | None = None
    raw_time = (root.findtext("creationTime") or "").strip()
    if raw_time.isdigit():
        creation_time = int(raw_time)

    state_text = (root.findtext("state") or "").strip() or None

    memory_file: Path | None = None
    memory_el = root.find("memory")
    if memory_el is not None:
        raw_mem = memory_el.attrib.get("file", "").strip()
        if raw_mem:
            memory_file = Path(raw_mem)

    disks: list[SnapshotDisk] = []
    disks_el = root.find("disks")
    if disks_el is not None:
        for disk_el in disks_el.findall("disk"):
            if disk_el.attrib.get("snapshot") == "no":
                continue
            target = disk_el.attrib.get("name", "").strip() or None
            chain = collect_source_chain(disk_el)
            if chain:
                disks.append(SnapshotDisk(target=target, chain=chain))

    domain_el = root.find("domain")
    if domain_el is not None:
        for disk_el in domain_el.findall("./devices/disk"):
            if disk_el.attrib.get("device") == "cdrom":
                continue
            target_el = disk_el.find("target")
            target = (
                target_el.attrib.get("dev", "").strip() or None if target_el is not None else None
            )
            chain = collect_source_chain(disk_el)
            if chain:
                disks.append(SnapshotDisk(target=target, chain=chain))

    return SnapshotInfo(
        name=name,
        creation_time=creation_time,
        state=state_text,
        memory_file=memory_file,
        disks=tuple(disks),
    )
