"""External snapshot engine: creation, listing, latest resolution, revert, and deletion."""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from kslauncher.config import SnapshotName, VmName
from kslauncher.errors import BadInputError, ExecutionError, MissingPrerequisiteError, NotFoundError
from kslauncher.preflight import LIBVIRT_URI, virsh
from kslauncher.process import Clock, Runner

_SNAPSHOT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_OFFLINE_SHUTDOWN_TIMEOUT_SECONDS = 300.0
DEFAULT_REVERT_DELAY_SECONDS = 1.1

type VolumeDeleter = Callable[[Runner, Sequence[Path]], tuple[str, ...]]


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
    cdrom_chains: tuple[tuple[Path, ...], ...] = ()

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


@dataclass(frozen=True, slots=True, kw_only=True)
class DomainSnapshotTargets:
    """Hard disks, CD-ROMs, and images pool directory extracted from domain XML."""

    hard_disk_targets: tuple[str, ...]
    cdrom_targets: tuple[str, ...]
    memory_dir: Path | None


@dataclass(frozen=True, slots=True, kw_only=True)
class SnapshotBatchResult:
    """Outcome of a snapshot operation across multiple VMs."""

    succeeded: tuple[VmName, ...]
    failures: tuple[tuple[VmName, str], ...]


# ---------------------------------------------------------------------------
# Snapshot naming, sorting, and XML parsing
# ---------------------------------------------------------------------------


def validate_snapshot_name(raw: str) -> SnapshotName:
    """Validate a user-supplied snapshot name (safe for libvirt and filenames)."""
    if not raw or ".." in raw or not _SNAPSHOT_NAME_RE.fullmatch(raw):
        raise BadInputError(
            f"invalid snapshot name {raw!r}: must start with a letter or digit and contain "
            "only letters, digits, '.', '_', ':', or '-' (no '..')"
        )
    return SnapshotName(raw)


def default_snapshot_name(*, now: datetime | None = None) -> SnapshotName:
    """Generate one timestamped snapshot name shared by all VMs in a fleet."""
    stamp = datetime.now().astimezone() if now is None else now
    return SnapshotName(stamp.strftime("%Y-%m-%dT%H-%M-%S"))


def latest_snapshot(snapshots: Sequence[SnapshotInfo]) -> SnapshotInfo | None:
    """Return the newest snapshot by ``<creationTime>`` (breaking ties by name)."""
    if not snapshots:
        return None
    return max(
        snapshots,
        key=lambda snap: (snap.creation_time if snap.creation_time is not None else -1, snap.name),
    )


def sort_snapshots_by_time(snapshots: Sequence[SnapshotInfo]) -> tuple[SnapshotInfo, ...]:
    """Return snapshots ordered oldest to newest by ``<creationTime>``."""
    return tuple(
        sorted(
            snapshots,
            key=lambda snap: (
                snap.creation_time if snap.creation_time is not None else -1,
                snap.name,
            ),
        )
    )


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


def extract_snapshot_targets(domain_xml: str) -> DomainSnapshotTargets:
    """Extract hard-disk targets, CD-ROM targets, and images directory from domain XML."""
    try:
        root = ET.fromstring(domain_xml)
    except ET.ParseError as exc:
        raise ExecutionError(f"failed to parse domain XML: {exc}") from exc

    hard_disks: list[str] = []
    cdroms: list[str] = []
    memory_dir: Path | None = None

    for disk_el in root.findall("./devices/disk"):
        device = disk_el.attrib.get("device", "disk")
        target_el = disk_el.find("target")
        dev = target_el.attrib.get("dev", "").strip() if target_el is not None else ""
        if not dev:
            continue
        if device == "cdrom":
            if dev not in cdroms:
                cdroms.append(dev)
            continue
        if dev not in hard_disks:
            hard_disks.append(dev)
        if memory_dir is None:
            source_el = disk_el.find("source")
            raw_file = source_el.attrib.get("file", "").strip() if source_el is not None else ""
            if raw_file:
                memory_dir = Path(raw_file).parent

    return DomainSnapshotTargets(
        hard_disk_targets=tuple(hard_disks),
        cdrom_targets=tuple(cdroms),
        memory_dir=memory_dir,
    )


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
    cdrom_chains: list[tuple[Path, ...]] = []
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
            chain = collect_source_chain(disk_el)
            if not chain:
                continue
            if disk_el.attrib.get("device") == "cdrom":
                cdrom_chains.append(chain)
                continue
            target_el = disk_el.find("target")
            target = (
                target_el.attrib.get("dev", "").strip() or None if target_el is not None else None
            )
            disks.append(SnapshotDisk(target=target, chain=chain))

    return SnapshotInfo(
        name=name,
        creation_time=creation_time,
        state=state_text,
        memory_file=memory_file,
        disks=tuple(disks),
        cdrom_chains=tuple(cdrom_chains),
    )


# ---------------------------------------------------------------------------
# Read queries
# ---------------------------------------------------------------------------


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
    return sort_snapshots_by_time(infos)


def format_snapshot_list(
    vm_snapshots: Sequence[tuple[VmName, Sequence[SnapshotInfo]]],
) -> str:
    """Format snapshot listings across one or more VMs into an aligned table."""
    rows: list[tuple[str, str, str, str]] = [("VM", "SNAPSHOT", "CREATED", "STATE")]
    has_any = False
    for vm_name, snaps in vm_snapshots:
        if not snaps:
            rows.append((str(vm_name), "-", "-", "-"))
            continue
        has_any = True
        for snap in sort_snapshots_by_time(snaps):
            created = (
                datetime.fromtimestamp(snap.creation_time)
                .astimezone()
                .strftime("%Y-%m-%d %H:%M:%S")
                if snap.creation_time is not None
                else "-"
            )
            rows.append((str(vm_name), str(snap.name), created, snap.state or "-"))

    if not has_any and len(vm_snapshots) == 0:
        return "No snapshots found."

    widths = [max(len(row[col]) for row in rows) for col in range(4)]
    return "\n".join(
        "  ".join(row[col].ljust(widths[col]) for col in range(4)).rstrip() for row in rows
    )


# ---------------------------------------------------------------------------
# Command builder and snapshot create / revert / delete
# ---------------------------------------------------------------------------


def build_snapshot_create_command(
    vm_name: VmName,
    snap_name: SnapshotName,
    *,
    state: str,
    targets: DomainSnapshotTargets,
) -> list[str]:
    """Build ``virsh snapshot-create-as`` argv for live or offline external snapshots."""
    cmd = [
        "virsh",
        "--connect",
        LIBVIRT_URI,
        "snapshot-create-as",
        str(vm_name),
        str(snap_name),
        "--atomic",
    ]
    if state == "shut off":
        cmd.append("--disk-only")
    else:
        if targets.memory_dir is None:
            raise ExecutionError(
                f"VM {vm_name!r} has no file-backed hard disk to place its snapshot memory file"
            )
        mem_file = targets.memory_dir / f"{vm_name}-mem.{snap_name}"
        cmd.extend(["--memspec", f"file={mem_file},snapshot=external"])

    for target in targets.hard_disk_targets:
        cmd.extend(["--diskspec", f"{target},snapshot=external"])
    for target in targets.cdrom_targets:
        cmd.extend(["--diskspec", f"{target},snapshot=no"])

    return cmd


def create_snapshots(
    runner: Runner,
    clock: Clock,
    vm_names: Sequence[VmName],
    *,
    snap_name: SnapshotName,
    offline: bool = False,
) -> SnapshotBatchResult:
    """Create external snapshot SNAP_NAME across VM_NAMES in parallel."""
    already_exists: list[str] = []
    targets_by_vm: dict[VmName, DomainSnapshotTargets] = {}
    for vm_name in vm_names:
        if snap_name in list_snapshot_names(runner, vm_name):
            already_exists.append(str(vm_name))
            continue
        xml_text = virsh(runner, "dumpxml", str(vm_name)).stdout
        targets = extract_snapshot_targets(xml_text)
        if not targets.hard_disk_targets:
            raise ExecutionError(f"VM {vm_name!r} has no hard disks to snapshot")
        targets_by_vm[vm_name] = targets

    if already_exists:
        raise BadInputError(
            f"snapshot {snap_name!r} already exists on VM(s): {', '.join(already_exists)}"
        )

    if offline:
        _shut_down_vms_for_offline_snapshot(runner, clock, vm_names)

    def _create_one(vm_name: VmName) -> tuple[VmName, str | None]:
        try:
            state = virsh(runner, "domstate", str(vm_name)).stdout.strip()
            cmd = build_snapshot_create_command(
                vm_name,
                snap_name,
                state=state,
                targets=targets_by_vm[vm_name],
            )
            runner(cmd, capture=True, check=True)
        except Exception as exc:  # noqa: BLE001
            return (vm_name, str(exc))
        return (vm_name, None)

    return _run_parallel(vm_names, _create_one)


def resolve_revert_plan(
    runner: Runner,
    vm_names: Sequence[VmName],
    *,
    snap_name: SnapshotName | None,
) -> tuple[tuple[VmName, SnapshotName], ...]:
    """Resolve ``(vm_name, target_snapshot)`` for each VM before asking confirmation."""
    plan: list[tuple[VmName, SnapshotName]] = []
    missing: list[str] = []

    for vm_name in vm_names:
        snaps = list_snapshots(runner, vm_name)
        if snap_name is not None:
            if not any(s.name == snap_name for s in snaps):
                missing.append(str(vm_name))
            else:
                plan.append((vm_name, snap_name))
        else:
            newest = latest_snapshot(snaps)
            if newest is None:
                missing.append(str(vm_name))
            else:
                plan.append((vm_name, newest.name))

    if missing:
        if snap_name is not None:
            raise NotFoundError(f"snapshot {snap_name!r} not found on VM(s): {', '.join(missing)}")
        raise NotFoundError(f"no snapshots found on VM(s): {', '.join(missing)}")

    return tuple(plan)


def revert_snapshots(
    runner: Runner,
    clock: Clock,
    plan: Sequence[tuple[VmName, SnapshotName]],
    *,
    revert_delay_seconds: float = DEFAULT_REVERT_DELAY_SECONDS,
) -> SnapshotBatchResult:
    """Revert each VM in PLAN sequentially, spaced >= 1s apart to avoid ISO overlay collisions.

    Continues after a failed VM and reports all failures at the end. Does not
    delete disk files directly so post-snapshot disks and sibling snapshot
    branches remain intact.
    """
    succeeded: list[VmName] = []
    failures: list[tuple[VmName, str]] = []
    for index, (vm_name, snap_name) in enumerate(plan):
        if index > 0 and revert_delay_seconds > 0:
            clock.sleep(revert_delay_seconds)
        try:
            virsh(runner, "snapshot-revert", str(vm_name), str(snap_name))
        except Exception as exc:  # noqa: BLE001
            failures.append((vm_name, str(exc)))
        else:
            succeeded.append(vm_name)

    return SnapshotBatchResult(succeeded=tuple(succeeded), failures=tuple(failures))


def qemu_img_backing_chain(runner: Runner, path: Path) -> tuple[Path, ...] | None:
    """Resolve PATH's backing chain via ``qemu-img info -U --backing-chain --output=json``.

    Returns the ordered chain starting with PATH, or None if ``qemu-img`` is unavailable
    or cannot inspect the image.
    """
    try:
        res = runner(
            ["qemu-img", "info", "-U", "--backing-chain", "--output=json", str(path)],
            capture=True,
            check=False,
        )
    except (MissingPrerequisiteError, ExecutionError):
        return None
    if res.returncode != 0 or not res.stdout.strip():
        return None
    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, list) or not data:
        return None

    chain: list[Path] = []
    seen: set[Path] = set()
    for entry in data:
        if not isinstance(entry, dict):
            return None
        for key in ("filename", "full-backing-filename"):
            raw = entry.get(key)
            if isinstance(raw, str) and raw.strip():
                item = Path(raw.strip())
                if item not in seen:
                    seen.add(item)
                    chain.append(item)
        if "full-backing-filename" not in entry:
            raw_backing = entry.get("backing-filename")
            if isinstance(raw_backing, str) and raw_backing.strip():
                backing = Path(raw_backing.strip())
                if not backing.is_absolute():
                    backing = (path.parent / backing).resolve()
                if backing not in seen:
                    seen.add(backing)
                    chain.append(backing)
    return tuple(chain) if chain else None


def resolve_volume_backing_chain(
    runner: Runner,
    start_path: Path,
    *,
    refreshed: bool,
    allow_qemu_img_fallback: bool = False,
) -> tuple[tuple[Path, ...], bool, bool]:
    """Walk ``virsh vol-dumpxml`` ``<backingStore><path>`` links to the leaf volume.

    Returns ``(chain, lookup_failed, pools_were_refreshed)``.
    """
    chain: list[Path] = [start_path]
    seen: set[Path] = {start_path}
    current = start_path
    did_refresh = refreshed

    while True:
        res = virsh(runner, "vol-dumpxml", str(current), check=False)
        if res.returncode != 0 and not did_refresh:
            did_refresh = True
            pool_list_res = virsh(runner, "pool-list", "--name", check=False)
            if pool_list_res.returncode == 0:
                for pool in pool_list_res.stdout.splitlines():
                    if pool.strip():
                        virsh(runner, "pool-refresh", pool.strip(), check=False)
            res = virsh(runner, "vol-dumpxml", str(current), check=False)

        if res.returncode != 0:
            if allow_qemu_img_fallback:
                q_chain = qemu_img_backing_chain(runner, current)
                if q_chain is not None:
                    for item in q_chain:
                        if item not in seen:
                            seen.add(item)
                            chain.append(item)
                    return (tuple(chain), False, did_refresh)
            return (tuple(chain), True, did_refresh)

        try:
            root = ET.fromstring(res.stdout) if res.stdout.strip() else None
        except ET.ParseError:
            root = None
        if root is None:
            return (tuple(chain), True, did_refresh)

        backing_text = (root.findtext("./backingStore/path") or "").strip()
        if not backing_text:
            return (tuple(chain), False, did_refresh)

        backing_path = Path(backing_text)
        if backing_path in seen:
            return (tuple(chain), False, did_refresh)
        seen.add(backing_path)
        chain.append(backing_path)
        current = backing_path


def _extract_cdrom_chains_from_domain_xml(domain_xml: str) -> tuple[tuple[Path, ...], ...]:
    if not domain_xml.strip():
        return ()
    try:
        root = ET.fromstring(domain_xml)
    except ET.ParseError:
        return ()
    chains: list[tuple[Path, ...]] = []
    for disk_el in root.findall("./devices/disk"):
        if disk_el.attrib.get("device", "disk") != "cdrom":
            continue
        chain = collect_source_chain(disk_el)
        if chain and chain not in chains:
            chains.append(chain)
    return tuple(chains)


def _expand_cdrom_chains(
    runner: Runner,
    raw_chains: Sequence[tuple[Path, ...]],
    *,
    refreshed: bool,
) -> tuple[tuple[tuple[Path, ...], ...], bool]:
    expanded: list[tuple[Path, ...]] = []
    did_refresh = refreshed
    for raw in raw_chains:
        full = list(raw)
        tail, _failed, did_refresh = resolve_volume_backing_chain(
            runner,
            raw[-1],
            refreshed=did_refresh,
            allow_qemu_img_fallback=True,
        )
        for item in tail[1:]:
            if item not in full:
                full.append(item)
        expanded.append(tuple(full))
    return (tuple(expanded), did_refresh)


def check_snap_delete_shared_iso_safety(
    runner: Runner,
    vm_names: Sequence[VmName],
    *,
    snap_name: SnapshotName,
) -> None:
    """Refuse ``snap rm`` before mutating libvirt if a target has a CD-ROM revert overlay on an active ISO.

    When a VM has a temporary CD-ROM revert overlay on top of an ISO and any VM
    using that ISO is running (including the targets themselves), ``virsh
    snapshot-delete`` can fail or relabel the shared ISO underneath running VMs.
    """
    refreshed = False
    target_cdroms: dict[VmName, tuple[tuple[Path, ...], ...]] = {}
    overlay_targets_by_iso: dict[Path, set[VmName]] = {}

    for vm_name in vm_names:
        xml_text = virsh(runner, "dumpxml", str(vm_name)).stdout
        raw_chains = _extract_cdrom_chains_from_domain_xml(xml_text)
        full_chains, refreshed = _expand_cdrom_chains(runner, raw_chains, refreshed=refreshed)
        target_cdroms[vm_name] = full_chains
        for chain in full_chains:
            if len(chain) > 1:
                base_iso = chain[-1]
                overlay_targets_by_iso.setdefault(base_iso, set()).add(vm_name)

    if not overlay_targets_by_iso:
        return

    # Check every active/running domain (targets + all other libvirt domains) for those ISOs.
    all_domains: list[VmName] = []
    seen_domains: set[VmName] = set()
    list_res = virsh(runner, "list", "--all", "--name")
    for line in list_res.stdout.splitlines():
        name = line.strip()
        if name:
            vm = VmName(name)
            if vm not in seen_domains:
                seen_domains.add(vm)
                all_domains.append(vm)
    for vm in vm_names:
        if vm not in seen_domains:
            seen_domains.add(vm)
            all_domains.append(vm)

    running_by_iso: dict[Path, set[VmName]] = {}
    for dom in all_domains:
        state_res = virsh(runner, "domstate", str(dom), check=False)
        if state_res.returncode != 0:
            continue
        state = state_res.stdout.strip()
        if state == "shut off":
            continue
        if dom in target_cdroms:
            chains = target_cdroms[dom]
        else:
            xml_res = virsh(runner, "dumpxml", str(dom), check=False)
            if xml_res.returncode != 0:
                continue
            raw_chains = _extract_cdrom_chains_from_domain_xml(xml_res.stdout)
            chains, refreshed = _expand_cdrom_chains(runner, raw_chains, refreshed=refreshed)
        dom_paths = {path for chain in chains for path in chain}
        for iso in overlay_targets_by_iso:
            if iso in dom_paths:
                running_by_iso.setdefault(iso, set()).add(dom)

    if not running_by_iso:
        return

    all_running = sorted({str(vm) for vms in running_by_iso.values() for vm in vms})
    details: list[str] = []
    for iso, running_vms in sorted(running_by_iso.items(), key=lambda kv: str(kv[0])):
        t_names = ", ".join(sorted(str(v) for v in overlay_targets_by_iso[iso]))
        r_names = ", ".join(sorted(str(v) for v in running_vms))
        details.append(
            f"  {iso} (temporary CD-ROM revert overlay on {t_names}; running VM(s): {r_names})"
        )
    raise BadInputError(
        f"cannot delete snapshot {snap_name!r} while VM(s) using a shared ISO are running "
        "and a target VM has a temporary CD-ROM revert overlay:\n"
        + "\n".join(details)
        + f"\nshut down these VM(s) first and retry: {', '.join(all_running)}"
    )


def delete_snapshots(
    runner: Runner,
    vm_names: Sequence[VmName],
    *,
    snap_name: SnapshotName,
    delete_volumes_fn: VolumeDeleter,
    check_shared_iso: bool = True,
) -> SnapshotBatchResult:
    """Delete SNAP_NAME one VM at a time, cleaning up any leftover memory file.

    Refuses before deleting anything if a target VM's CD-ROM is currently a
    temporary revert overlay on top of an ISO that any running VM (including
    the targets) is using. Continues after ordinary per-VM failures.
    """
    missing: list[str] = []
    mem_by_vm: dict[VmName, Path | None] = {}
    for vm_name in vm_names:
        snaps = list_snapshots(runner, vm_name)
        match = next((s for s in snaps if s.name == snap_name), None)
        if match is None:
            missing.append(str(vm_name))
        else:
            mem_by_vm[vm_name] = match.memory_file

    if missing:
        raise NotFoundError(f"snapshot {snap_name!r} not found on VM(s): {', '.join(missing)}")

    if check_shared_iso:
        check_snap_delete_shared_iso_safety(runner, vm_names, snap_name=snap_name)

    succeeded: list[VmName] = []
    failures: list[tuple[VmName, str]] = []
    for vm_name in vm_names:
        try:
            virsh(runner, "snapshot-delete", str(vm_name), str(snap_name))
            mem_file = mem_by_vm[vm_name]
            if mem_file is not None and mem_file.exists():
                vol_errors = delete_volumes_fn(runner, [mem_file])
                if vol_errors:
                    failures.append(
                        (
                            vm_name,
                            "snapshot deleted, but failed to delete memory file: "
                            + "; ".join(vol_errors),
                        )
                    )
                    continue
        except Exception as exc:  # noqa: BLE001
            failures.append((vm_name, str(exc)))
        else:
            succeeded.append(vm_name)

    return SnapshotBatchResult(succeeded=tuple(succeeded), failures=tuple(failures))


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
