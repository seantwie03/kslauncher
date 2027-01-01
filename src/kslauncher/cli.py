"""Command-line interface and unified target resolution for kslauncher."""

from __future__ import annotations

import argparse
import os
import shlex
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from dataclasses import replace as dc_replace
from ipaddress import IPv4Address
from pathlib import Path
from typing import TextIO

from kslauncher.access import (
    AccessPaths,
    SshHostEntry,
    cleanup_fleet_access,
    ensure_generated_ssh_key,
    entries_from_fleet,
    fleet_needs_generated_key,
    remove_known_hosts_entries,
    resolve_live_ssh_key_path,
    resolve_vm_ssh_key_path,
    sync_fleet_ssh_config,
)
from kslauncher.completion import SUPPORTED_SHELLS, generate_completion, resolve_shell
from kslauncher.config import (
    FleetConfig,
    FleetName,
    NetworkName,
    VmConfig,
    VmName,
    discover_cwd_fleet_config,
    is_fleet_config_file,
    load_fleet_config,
    select_vms,
)
from kslauncher.console import ConsoleMode, open_console
from kslauncher.errors import (
    BadInputError,
    ExecutionError,
    ExitCode,
    KslauncherError,
    NotFoundError,
)
from kslauncher.guest_ssh import GuestLogin, setup_guest_user
from kslauncher.inventory import (
    collect_inventory_hosts,
    render_inventory_json,
    render_inventory_yaml,
)
from kslauncher.kickstart import (
    kickstart_cache_dir,
    remove_staged_kickstarts,
    render_kickstart,
    stage_kickstart,
    staged_kickstart_path,
)
from kslauncher.libvirt import (
    DEFAULT_BOOT_WAIT_TIMEOUT_SECONDS,
    ManagedVm,
    PortProbe,
    VmMetadata,
    VmVolumePlan,
    build_virt_install_command,
    check_managed_network_ownership,
    collect_other_domain_dependencies,
    delete_volumes_and_refresh_pools,
    domain_dumpxml,
    domain_exists,
    domain_state,
    domain_uses_uefi,
    ensure_fleet_network,
    extract_domain_disk_volumes,
    inspect_vm_volumes,
    list_managed_vms,
    network_dumpxml,
    network_in_use_by_other_vms,
    parse_network_metadata_from_xml,
    read_vm_metadata,
    remove_vm,
    resolve_vm_ip,
    restamp_vm_metadata,
    same_config_path,
    stamp_vm_metadata,
    start_vm,
    stop_vm,
    tcp_port_open,
    teardown_managed_network,
    update_network_dns_after_rm,
    validate_create_prerequisites,
    wait_for_vms_shut_off,
    wait_for_vms_ssh_ready,
)
from kslauncher.preflight import (
    LIBVIRT_URI,
    HostEnv,
    ensure_libvirt_prerequisites,
    format_doctor_report,
    run_doctor,
)
from kslauncher.process import Clock, Runner, SystemClock, run
from kslauncher.snapshots import (
    count_snapshots,
    create_snapshots,
    default_snapshot_name,
    delete_snapshots,
    format_snapshot_list,
    list_snapshots,
    resolve_revert_plan,
    revert_snapshots,
    validate_delete_snapshots,
    validate_snapshot_name,
)


@dataclass(frozen=True, slots=True, kw_only=True)
class CliRuntime:
    """Injectable dependencies for the CLI so tests never touch real host state."""

    runner: Runner = run
    clock: Clock = field(default_factory=SystemClock)
    host: HostEnv = field(default_factory=HostEnv)
    port_probe: PortProbe = tcp_port_open
    cwd: Path = field(default_factory=Path.cwd)
    paths: AccessPaths = field(default_factory=AccessPaths.default)
    cache_dir_for: Callable[[FleetName], Path] = kickstart_cache_dir
    stdin: TextIO = field(default_factory=lambda: sys.stdin)
    stdout: TextIO = field(default_factory=lambda: sys.stdout)
    stderr: TextIO = field(default_factory=lambda: sys.stderr)
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ)


@dataclass(frozen=True, slots=True, kw_only=True)
class _CreatePlan:
    fleet: FleetConfig
    existing_fleet_vms: tuple[ManagedVm, ...]
    adopt_updates: tuple[tuple[VmName, VmMetadata], ...]
    to_create: tuple[VmConfig, ...]
    to_replace: tuple[ManagedVm, ...]
    skipped: tuple[VmName, ...]
    ip_drift_warnings: tuple[str, ...]
    effective_ips: Mapping[VmName, IPv4Address | None]
    ssh_entries: tuple[SshHostEntry, ...]


def build_parser() -> argparse.ArgumentParser:
    """Construct the top-level argparse CLI parser."""
    parser = argparse.ArgumentParser(
        prog="kslauncher",
        description="Create, inspect, and tear down KVM/libvirt VMs from Kickstart files.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="Check host libvirt, storage, and console prerequisites.")

    p_validate = sub.add_parser("validate", help="Validate fleet config and Kickstart templates.")
    p_validate.add_argument("vms", nargs="*", metavar="vm", help="Optional VM names to check.")
    p_validate.add_argument("--fleet", help="Fleet *kslauncher.toml path or fleet name.")

    p_render = sub.add_parser("render", help="Print the final Kickstart for a VM to stdout.")
    p_render.add_argument("vm", help="VM name to render.")
    p_render.add_argument("--fleet", help="Fleet *kslauncher.toml path or fleet name.")

    p_create = sub.add_parser("create", help="Define VMs and start Kickstart installations.")
    p_create.add_argument("vms", nargs="*", metavar="vm", help="Optional VM names to create.")
    p_create.add_argument("--fleet", help="Fleet *kslauncher.toml path or fleet name.")
    p_create.add_argument(
        "--replace",
        action="store_true",
        help="Remove and recreate targeted VMs already belonging to this fleet.",
    )
    p_create.add_argument(
        "--wait",
        action="store_true",
        help="Wait until every newly created VM shuts off after installation.",
    )
    p_create.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and print planned commands without modifying libvirt or disk.",
    )
    p_create.add_argument(
        "-y", "--yes", action="store_true", help="Skip confirmation prompts (for --replace)."
    )

    p_ps = sub.add_parser("ps", help="List kslauncher-managed VMs.")
    p_ps.add_argument("vms", nargs="*", metavar="vm", help="Optional VM names to filter.")
    p_ps.add_argument("--fleet", help="Fleet *kslauncher.toml path or fleet name.")
    p_ps.add_argument(
        "-a", "--all", action="store_true", dest="show_all", help="List VMs across all fleets."
    )

    p_start = sub.add_parser("start", help="Start kslauncher-managed VMs.")
    p_start.add_argument("vms", nargs="*", metavar="vm", help="Optional VM names to start.")
    p_start.add_argument("--fleet", help="Fleet *kslauncher.toml path or fleet name.")
    p_start.add_argument(
        "--wait",
        action="store_true",
        help="Wait until every targeted VM accepts SSH connections on port 22.",
    )

    p_setup_ssh = sub.add_parser(
        "setup-ssh", help="Give yourself SSH access to running VMs, such as another user's."
    )
    p_setup_ssh.add_argument("vms", nargs="*", metavar="vm", help="Optional VM names to set up.")
    p_setup_ssh.add_argument("--fleet", help="Fleet *kslauncher.toml path or fleet name.")

    p_stop = sub.add_parser("stop", help="Shut down kslauncher-managed VMs.")
    p_stop.add_argument("vms", nargs="*", metavar="vm", help="Optional VM names to stop.")
    p_stop.add_argument("--fleet", help="Fleet *kslauncher.toml path or fleet name.")
    p_stop.add_argument(
        "--force",
        action="store_true",
        help="Force power off immediately (virsh destroy) instead of ACPI shutdown.",
    )
    p_stop.add_argument(
        "--wait",
        action="store_true",
        help="Wait until every targeted VM is shut off.",
    )

    p_rm = sub.add_parser("rm", help="Destroy and undefine VMs and delete their storage.")
    p_rm.add_argument("vms", nargs="*", metavar="vm", help="Optional VM names to remove.")
    p_rm.add_argument("--fleet", help="Fleet *kslauncher.toml path or fleet name.")
    p_rm.add_argument(
        "--keep-network",
        action="store_true",
        help="Keep any fleet-owned libvirt network even if no VMs remain.",
    )
    p_rm.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt.")

    p_inv = sub.add_parser("inventory", help="Emit an Ansible inventory for a fleet.")
    p_inv.add_argument("vms", nargs="*", metavar="vm", help="Optional VM names to include.")
    p_inv.add_argument("--fleet", help="Fleet *kslauncher.toml path or fleet name.")
    p_inv.add_argument(
        "--json", action="store_true", dest="as_json", help="Emit JSON instead of YAML."
    )

    p_console = sub.add_parser("console", help="Connect to a VM console.")
    p_console.add_argument("vm", help="VM domain name.")
    p_console.add_argument(
        "--mode",
        choices=("auto", "viewer", "cockpit", "serial"),
        default="auto",
        help="Console backend (default: auto).",
    )

    p_snap = sub.add_parser("snap", help="Create, list, revert, and delete internal snapshots.")
    snap_sub = p_snap.add_subparsers(dest="snap_command", required=True)

    p_snap_create = snap_sub.add_parser(
        "create", help="Create internal snapshots across target VMs in parallel."
    )
    p_snap_create.add_argument("vms", nargs="*", metavar="vm", help="Optional VM names.")
    p_snap_create.add_argument("--fleet", help="Fleet *kslauncher.toml path or fleet name.")
    p_snap_create.add_argument("--snap", help="Snapshot name (defaults to a shared timestamp).")
    p_snap_create.add_argument(
        "--offline",
        action="store_true",
        help=(
            "Shut down running VMs gracefully first, take disk-and-NVRAM-only snapshots "
            "(no RAM saved), and leave VMs shut off."
        ),
    )

    p_snap_list = snap_sub.add_parser("list", help="List snapshots per VM.")
    p_snap_list.add_argument("vms", nargs="*", metavar="vm", help="Optional VM names.")
    p_snap_list.add_argument("--fleet", help="Fleet *kslauncher.toml path or fleet name.")

    p_snap_revert = snap_sub.add_parser(
        "revert",
        help="Revert target VMs in parallel to a named snapshot or each VM's latest snapshot.",
    )
    p_snap_revert.add_argument("vms", nargs="*", metavar="vm", help="Optional VM names.")
    p_snap_revert.add_argument("--fleet", help="Fleet *kslauncher.toml path or fleet name.")
    p_snap_revert.add_argument(
        "--snap", help="Snapshot name to revert to (defaults to each VM's latest snapshot)."
    )
    p_snap_revert.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt.")

    p_snap_rm = snap_sub.add_parser(
        "rm", help="Delete a named snapshot across target VMs in parallel."
    )
    p_snap_rm.add_argument("vms", nargs="*", metavar="vm", help="Optional VM names.")
    p_snap_rm.add_argument("--fleet", help="Fleet *kslauncher.toml path or fleet name.")
    p_snap_rm.add_argument("--snap", required=True, help="Snapshot name to delete.")
    p_snap_rm.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt.")

    p_completion = sub.add_parser(
        "completion",
        help="Generate a shell completion script for bash, zsh, or fish.",
    )
    p_completion.add_argument(
        "shell",
        nargs="?",
        choices=SUPPORTED_SHELLS,
        help="Target shell (defaults to $SHELL).",
    )

    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    runtime: CliRuntime | None = None,
) -> int:
    """Run the kslauncher CLI and return its process exit code."""
    rt = CliRuntime() if runtime is None else runtime
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code
        if isinstance(code, int):
            return ExitCode.BAD_INPUT if code == 2 else code
        return int(ExitCode.BAD_INPUT)

    try:
        return _dispatch(args, rt, parser)
    except KslauncherError as exc:
        print(f"error: {exc}", file=rt.stderr)
        return int(exc.exit_code)
    except OSError as exc:
        print(f"error: {exc}", file=rt.stderr)
        return int(ExitCode.EXECUTION_FAILED)
    except KeyboardInterrupt:
        print("interrupted", file=rt.stderr)
        return int(ExitCode.INTERRUPTED)


def _dispatch(args: argparse.Namespace, rt: CliRuntime, parser: argparse.ArgumentParser) -> int:
    cmd: str = args.command
    if cmd == "doctor":
        return _cmd_doctor(rt)
    if cmd == "completion":
        return _cmd_completion(rt, parser=parser, shell_arg=args.shell)
    if cmd == "validate":
        return _cmd_validate(rt, fleet_arg=args.fleet, vm_names=args.vms)
    if cmd == "render":
        return _cmd_render(rt, fleet_arg=args.fleet, vm_name=args.vm)
    if cmd == "create":
        return _cmd_create(
            rt,
            fleet_arg=args.fleet,
            vm_names=args.vms,
            replace=args.replace,
            wait=args.wait,
            dry_run=args.dry_run,
            yes=args.yes,
        )
    if cmd == "ps":
        return _cmd_ps(rt, fleet_arg=args.fleet, vm_names=args.vms, show_all=args.show_all)
    if cmd == "start":
        return _cmd_start(rt, fleet_arg=args.fleet, vm_names=args.vms, wait=args.wait)
    if cmd == "setup-ssh":
        return _cmd_setup_ssh(rt, fleet_arg=args.fleet, vm_names=args.vms)
    if cmd == "stop":
        return _cmd_stop(
            rt, fleet_arg=args.fleet, vm_names=args.vms, force=args.force, wait=args.wait
        )
    if cmd == "rm":
        return _cmd_rm(
            rt,
            fleet_arg=args.fleet,
            vm_names=args.vms,
            keep_network=args.keep_network,
            yes=args.yes,
        )
    if cmd == "inventory":
        return _cmd_inventory(rt, fleet_arg=args.fleet, vm_names=args.vms, as_json=args.as_json)
    if cmd == "console":
        mode: ConsoleMode = args.mode
        return _cmd_console(rt, vm_name=args.vm, mode=mode)
    if cmd == "snap":
        snap_cmd: str = args.snap_command
        if snap_cmd == "create":
            return _cmd_snap_create(
                rt,
                fleet_arg=args.fleet,
                vm_names=args.vms,
                snap_arg=args.snap,
                offline=args.offline,
            )
        if snap_cmd == "list":
            return _cmd_snap_list(rt, fleet_arg=args.fleet, vm_names=args.vms)
        if snap_cmd == "revert":
            return _cmd_snap_revert(
                rt,
                fleet_arg=args.fleet,
                vm_names=args.vms,
                snap_arg=args.snap,
                yes=args.yes,
            )
        if snap_cmd == "rm":
            return _cmd_snap_rm(
                rt,
                fleet_arg=args.fleet,
                vm_names=args.vms,
                snap_arg=args.snap,
                yes=args.yes,
            )
        raise BadInputError(f"unknown snap command: {snap_cmd}")
    raise BadInputError(f"unknown command: {cmd}")


# ---------------------------------------------------------------------------
# Unified target resolution
# ---------------------------------------------------------------------------


def _resolve_config_fleet(
    rt: CliRuntime,
    *,
    fleet_arg: str | None,
    check_paths: bool = True,
) -> FleetConfig:
    """Resolve a fleet config for config-file commands (``validate``, ``render``, ``create``)."""
    if fleet_arg is None:
        config_path = discover_cwd_fleet_config(rt.cwd)
        return load_fleet_config(config_path, check_paths=check_paths)

    candidate = Path(fleet_arg)
    if not candidate.is_absolute():
        candidate = rt.cwd / candidate
    if candidate.is_file():
        return load_fleet_config(candidate, check_paths=check_paths)

    if is_fleet_config_file(candidate) or os.sep in fleet_arg:
        raise NotFoundError(f"config file not found: {fleet_arg}")

    managed = list_managed_vms(rt.runner, fleet=FleetName(fleet_arg))
    if not managed:
        raise NotFoundError(
            f"fleet {fleet_arg!r} not found (no matching file and no managed VMs in libvirt)"
        )
    return load_fleet_config(managed[0].metadata.source, check_paths=check_paths)


def _resolve_live_fleet(
    rt: CliRuntime,
    *,
    fleet_arg: str | None,
    vm_names: Sequence[str],
    allow_empty: bool = False,
) -> tuple[FleetName, tuple[ManagedVm, ...], tuple[ManagedVm, ...]]:
    """Resolve ``(fleet_name, all_fleet_vms, selected_vms)`` from libvirt metadata."""
    fleet_name: FleetName
    expected_source: Path | None = None
    from_explicit_name = False

    if fleet_arg is None:
        cfg_path = discover_cwd_fleet_config(rt.cwd)
        loaded = load_fleet_config(cfg_path, check_paths=False)
        fleet_name = loaded.name
        expected_source = loaded.source
    else:
        candidate = Path(fleet_arg)
        if not candidate.is_absolute():
            candidate = rt.cwd / candidate
        if candidate.is_file():
            loaded = load_fleet_config(candidate, check_paths=False)
            fleet_name = loaded.name
            expected_source = loaded.source
        elif is_fleet_config_file(candidate) or os.sep in fleet_arg:
            raise NotFoundError(f"config file not found: {fleet_arg}")
        else:
            fleet_name = FleetName(fleet_arg)
            from_explicit_name = True

    all_vms = list_managed_vms(rt.runner, fleet=fleet_name)
    if expected_source is not None:
        foreign = [
            vm for vm in all_vms if not same_config_path(vm.metadata.source, expected_source)
        ]
        if foreign:
            owner_source = foreign[0].metadata.source
            if not owner_source.exists():
                raise BadInputError(
                    f"fleet {fleet_name!r} in libvirt points to missing config {owner_source}, "
                    f"not {expected_source}; run `kslauncher create` to adopt the moved project, "
                    f"or pass --fleet {fleet_name} explicitly"
                )
            raise BadInputError(
                f"fleet {fleet_name!r} in libvirt belongs to {owner_source}, not {expected_source}; "
                f"pass --fleet {fleet_name} explicitly if you intend to target that fleet"
            )

    if not all_vms and (not allow_empty or from_explicit_name):
        hint = " (run `kslauncher create` first)" if expected_source is not None else ""
        raise NotFoundError(f"no managed VMs found for fleet {fleet_name!r}{hint}")

    selected = _filter_managed_vms(all_vms, vm_names, scope_label=f"fleet {fleet_name!r}")
    return (fleet_name, all_vms, selected)


def _filter_managed_vms(
    vms: Sequence[ManagedVm],
    requested: Sequence[str],
    *,
    scope_label: str,
) -> tuple[ManagedVm, ...]:
    if not requested:
        return tuple(vms)
    by_name = {vm.name: vm for vm in vms}
    selected: list[ManagedVm] = []
    seen: set[VmName] = set()
    missing: list[str] = []
    for raw_name in requested:
        vm_name = VmName(raw_name)
        vm = by_name.get(vm_name)
        if vm is None:
            missing.append(raw_name)
        elif vm_name not in seen:
            seen.add(vm_name)
            selected.append(vm)
    if missing:
        available = ", ".join(str(vm.name) for vm in vms) or "none"
        raise NotFoundError(
            f"VM(s) not in {scope_label}: {', '.join(missing)} (available: {available})"
        )
    return tuple(selected)


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def _cmd_doctor(rt: CliRuntime) -> int:
    results = run_doctor(rt.runner, host=rt.host)
    print(format_doctor_report(results), file=rt.stdout)
    if any(item.status == "fail" for item in results):
        return int(ExitCode.MISSING_PREREQUISITE)
    return int(ExitCode.SUCCESS)


def _cmd_completion(
    rt: CliRuntime,
    *,
    parser: argparse.ArgumentParser,
    shell_arg: str | None,
) -> int:
    shell = resolve_shell(shell_arg, environ=rt.environ)
    rt.stdout.write(generate_completion(parser, shell))
    return int(ExitCode.SUCCESS)


def _cmd_validate(rt: CliRuntime, *, fleet_arg: str | None, vm_names: Sequence[str]) -> int:
    ensure_libvirt_prerequisites(rt.runner, require_virt_install=True, host=rt.host)
    fleet = _resolve_config_fleet(rt, fleet_arg=fleet_arg, check_paths=True)
    targets = select_vms(fleet, vm_names)
    validate_create_prerequisites(rt.runner, fleet, targets, host=rt.host)
    gen_key = rt.paths.generated_key_path(fleet.name)
    for vm in targets:
        render_kickstart(fleet, vm, generated_key_path=gen_key, allow_placeholders=True)
    print(f"Fleet {fleet.name!r} is valid ({len(targets)} VM(s) checked).", file=rt.stdout)
    return int(ExitCode.SUCCESS)


def _cmd_render(rt: CliRuntime, *, fleet_arg: str | None, vm_name: str) -> int:
    fleet = _resolve_config_fleet(rt, fleet_arg=fleet_arg, check_paths=True)
    vm = select_vms(fleet, [vm_name])[0]
    rendered = render_kickstart(
        fleet,
        vm,
        generated_key_path=rt.paths.generated_key_path(fleet.name),
        allow_placeholders=True,
    )
    if rendered.used_placeholder_key:
        print(
            "note: using placeholder SSH key (real key is generated on 'kslauncher create')",
            file=rt.stderr,
        )
    rt.stdout.write(rendered.text)
    return int(ExitCode.SUCCESS)


def _cmd_create(
    rt: CliRuntime,
    *,
    fleet_arg: str | None,
    vm_names: Sequence[str],
    replace: bool,
    wait: bool,
    dry_run: bool,
    yes: bool,
) -> int:
    plan = _plan_create(rt, fleet_arg=fleet_arg, vm_names=vm_names, replace=replace)

    for warning in plan.ip_drift_warnings:
        print(f"warning: {warning}", file=rt.stderr)
    for vm_name in plan.skipped:
        print(
            f"skipping {vm_name}: already exists in fleet {plan.fleet.name!r} "
            "(use --replace to rebuild)",
            file=rt.stdout,
        )

    cache_dir = rt.cache_dir_for(plan.fleet.name)
    if dry_run:
        _print_create_dry_run(rt, plan=plan, cache_dir=cache_dir)
        return int(ExitCode.SUCCESS)

    _execute_create(rt, plan=plan, cache_dir=cache_dir, wait=wait, yes=yes)
    return int(ExitCode.SUCCESS)


def _plan_create(
    rt: CliRuntime,
    *,
    fleet_arg: str | None,
    vm_names: Sequence[str],
    replace: bool,
) -> _CreatePlan:
    ensure_libvirt_prerequisites(rt.runner, require_virt_install=True, host=rt.host)
    fleet = _resolve_config_fleet(rt, fleet_arg=fleet_arg, check_paths=True)
    targets = select_vms(fleet, vm_names)

    # Validate host storage pools, pre-existing networks, os_variant, and templates before mutations.
    validate_create_prerequisites(rt.runner, fleet, targets, host=rt.host)
    gen_key = rt.paths.generated_key_path(fleet.name)
    for vm in targets:
        render_kickstart(fleet, vm, generated_key_path=gen_key, allow_placeholders=True)

    existing_fleet_vms = list_managed_vms(rt.runner, fleet=fleet.name)
    to_adopt: list[ManagedVm] = []
    for existing in existing_fleet_vms:
        if same_config_path(existing.metadata.source, fleet.source):
            continue
        if existing.metadata.source.exists():
            raise BadInputError(
                f"fleet name {fleet.name!r} is already used by VM {existing.name!r} from "
                f"{existing.metadata.source}; set fleet = '...' in {fleet.source}"
            )
        to_adopt.append(existing)

    adopt_updates: list[tuple[VmName, VmMetadata]] = []
    if to_adopt:
        missing_from_config = [
            str(vm.name) for vm in existing_fleet_vms if vm.name not in fleet.vms
        ]
        if missing_from_config:
            raise BadInputError(
                f"cannot adopt moved fleet {fleet.name!r}: live VM(s) missing from "
                f"{fleet.source}: {', '.join(missing_from_config)}"
            )
        if replace:
            raise BadInputError(
                f"fleet {fleet.name!r} needs to adopt the moved config path first; "
                "run plain `kslauncher create` before using `--replace`"
            )
        for existing in to_adopt:
            configured_vm = fleet.vms[existing.name]
            new_meta = _build_adopted_metadata(
                existing.metadata,
                fleet=fleet,
                configured_vm=configured_vm,
                paths=rt.paths,
            )
            adopt_updates.append((existing.name, new_meta))

    if fleet.network is not None:
        check_managed_network_ownership(rt.runner, fleet.name, fleet.network.name)

    existing_by_name = {vm.name: vm for vm in existing_fleet_vms}
    to_create: list[VmConfig] = []
    to_replace: list[ManagedVm] = []
    skipped: list[VmName] = []
    ip_drift_warnings: list[str] = []

    for vm in targets:
        if not domain_exists(rt.runner, vm.name):
            to_create.append(vm)
            continue
        meta = read_vm_metadata(rt.runner, vm.name)
        if meta is None:
            raise BadInputError(
                f"VM {vm.name!r} already exists in libvirt (unmanaged libvirt domain) "
                f"and is not tagged with fleet {fleet.name!r}"
            )
        if meta.fleet != fleet.name:
            if not meta.source.exists():
                raise BadInputError(
                    f"VM {vm.name!r} already exists in libvirt under fleet {meta.fleet!r} "
                    f"whose config {meta.source} is missing; set fleet = {str(meta.fleet)!r} "
                    f"in {fleet.source} to adopt the moved fleet"
                )
            raise BadInputError(
                f"VM {vm.name!r} already exists in libvirt (fleet {meta.fleet!r}) "
                f"and is not tagged with fleet {fleet.name!r}"
            )
        if replace:
            to_replace.append(ManagedVm(name=vm.name, metadata=meta))
            to_create.append(vm)
        else:
            skipped.append(vm.name)
            if vm.ip != meta.ip:
                ip_drift_warnings.append(
                    f"{vm.name} IP changed in config ({meta.ip} -> {vm.ip}); use --replace to apply"
                )

    # Preserve live metadata IPs for existing VMs that are not being replaced.
    replacing_names = {vm.name for vm in to_replace}
    effective_ips: dict[VmName, IPv4Address | None] = {}
    ssh_entries: list[SshHostEntry] = []
    for vm in fleet.vms.values():
        live_vm = existing_by_name.get(vm.name)
        if live_vm is not None and vm.name not in replacing_names:
            eff_ip = live_vm.metadata.ip
        else:
            eff_ip = vm.ip
        effective_ips[vm.name] = eff_ip
        key_path, _ = resolve_vm_ssh_key_path(vm, fleet.name, paths=rt.paths)
        ssh_entries.append(
            SshHostEntry(
                name=vm.name,
                ip=eff_ip,
                ssh_users=vm.ssh_users,
                ssh_key=key_path,
                ssh_config=vm.ssh_config,
            )
        )

    return _CreatePlan(
        fleet=fleet,
        existing_fleet_vms=existing_fleet_vms,
        adopt_updates=tuple(adopt_updates),
        to_create=tuple(to_create),
        to_replace=tuple(to_replace),
        skipped=tuple(skipped),
        ip_drift_warnings=tuple(ip_drift_warnings),
        effective_ips=effective_ips,
        ssh_entries=tuple(ssh_entries),
    )


def _build_adopted_metadata(
    old_meta: VmMetadata,
    *,
    fleet: FleetConfig,
    configured_vm: VmConfig,
    paths: AccessPaths,
) -> VmMetadata:
    """Update only ``source`` (plus ``ssh_key`` if the old key file is gone and the new one exists)."""
    new_ssh_key = old_meta.ssh_key
    new_ssh_key_generated = old_meta.ssh_key_generated
    if old_meta.ssh_key is not None and not old_meta.ssh_key.exists():
        configured_key, configured_generated = resolve_vm_ssh_key_path(
            configured_vm, fleet.name, paths=paths
        )
        if configured_key is not None and configured_key.exists():
            new_ssh_key = configured_key
            new_ssh_key_generated = configured_generated
    return dc_replace(
        old_meta,
        source=fleet.source,
        ssh_key=new_ssh_key,
        ssh_key_generated=new_ssh_key_generated,
    )


def _execute_create(
    rt: CliRuntime,
    *,
    plan: _CreatePlan,
    cache_dir: Path,
    wait: bool,
    yes: bool,
) -> None:
    fleet = plan.fleet
    for vm_name, adopted_meta in plan.adopt_updates:
        restamp_vm_metadata(rt.runner, vm_name, adopted_meta)
        print(f"adopted {vm_name} (updated metadata source to {fleet.source})", file=rt.stdout)

    if plan.to_replace:
        proceeded = _execute_rm(
            rt,
            fleet_name=fleet.name,
            all_fleet_vms=plan.existing_fleet_vms,
            targets=plan.to_replace,
            keep_network=True,
            yes=yes,
            preserve_fleet_access_for_replace=True,
        )
        if not proceeded:
            return

    rt.paths.known_hosts_path(fleet.name).parent.mkdir(parents=True, exist_ok=True)
    if fleet_needs_generated_key(fleet):
        ensure_generated_ssh_key(rt.runner, fleet.name, paths=rt.paths)

    if fleet.network is not None:
        ensure_fleet_network(rt.runner, fleet, effective_ips=plan.effective_ips)

    gen_key = rt.paths.generated_key_path(fleet.name)
    created_names: list[VmName] = []
    managed_net_name = fleet.network.name if fleet.network is not None else None
    for vm in plan.to_create:
        rendered = render_kickstart(fleet, vm, generated_key_path=gen_key, allow_placeholders=False)
        staged = stage_kickstart(fleet, vm, rendered=rendered, cache_dir=cache_dir)
        cmd = build_virt_install_command(vm, staged_kickstart=staged)
        rt.runner(cmd, capture=True, check=True)

        volumes = extract_domain_disk_volumes(domain_dumpxml(rt.runner, vm.name))
        ssh_key_path, ssh_key_generated = resolve_vm_ssh_key_path(vm, fleet.name, paths=rt.paths)
        meta = VmMetadata(
            fleet=fleet.name,
            source=fleet.source,
            network=vm.network,
            managed_network=managed_net_name if vm.network == managed_net_name else None,
            ip=vm.ip,
            groups=vm.groups,
            ssh_users=vm.ssh_users,
            ssh_key=ssh_key_path,
            ssh_key_generated=ssh_key_generated,
            ssh_config=vm.ssh_config,
            volumes=volumes,
            boot=vm.boot,
        )
        stamp_vm_metadata(rt.runner, vm.name, meta)
        created_names.append(vm.name)
        print(f"created {vm.name} (Kickstart install started)", file=rt.stdout)

    sync_fleet_ssh_config(fleet.name, plan.ssh_entries, paths=rt.paths)

    if wait and created_names:
        names_str = ", ".join(str(name) for name in created_names)
        print(f"waiting for install(s) to finish: {names_str}", file=rt.stdout)
        wait_for_vms_shut_off(rt.runner, rt.clock, created_names)
        print("install(s) finished; VMs are shut off.", file=rt.stdout)


def _cmd_ps(
    rt: CliRuntime,
    *,
    fleet_arg: str | None,
    vm_names: Sequence[str],
    show_all: bool,
) -> int:
    ensure_libvirt_prerequisites(rt.runner, host=rt.host)
    if show_all and fleet_arg is not None:
        raise BadInputError("cannot combine --all with --fleet")

    if show_all:
        vms = _filter_managed_vms(list_managed_vms(rt.runner), vm_names, scope_label="managed VMs")
    else:
        _, _, vms = _resolve_live_fleet(
            rt, fleet_arg=fleet_arg, vm_names=vm_names, allow_empty=True
        )

    if not vms:
        print("No managed VMs found.", file=rt.stdout)
        return int(ExitCode.SUCCESS)

    rows: list[tuple[str, str, str, str, str]] = [("NAME", "FLEET", "STATE", "IP", "SNAPSHOTS")]
    for vm in vms:
        state = domain_state(rt.runner, vm.name)
        ip = resolve_vm_ip(rt.runner, vm.name, vm.metadata)
        snaps = count_snapshots(rt.runner, vm.name)
        rows.append(
            (
                str(vm.name),
                str(vm.metadata.fleet),
                state,
                str(ip) if ip is not None else "-",
                str(snaps),
            )
        )

    widths = [max(len(row[col]) for row in rows) for col in range(5)]
    for row in rows:
        line = "  ".join(row[col].ljust(widths[col]) for col in range(5)).rstrip()
        print(line, file=rt.stdout)
    return int(ExitCode.SUCCESS)


def _cmd_start(
    rt: CliRuntime,
    *,
    fleet_arg: str | None,
    vm_names: Sequence[str],
    wait: bool,
) -> int:
    ensure_libvirt_prerequisites(rt.runner, host=rt.host)
    _, _, targets = _resolve_live_fleet(
        rt, fleet_arg=fleet_arg, vm_names=vm_names, allow_empty=False
    )
    for vm in targets:
        if start_vm(rt.runner, vm.name):
            print(f"started {vm.name}", file=rt.stdout)
        else:
            print(f"{vm.name}: already running", file=rt.stdout)

    if wait:
        names = ", ".join(str(vm.name) for vm in targets)
        print(f"waiting for SSH (port 22) on: {names}", file=rt.stdout)
        wait_for_vms_ssh_ready(
            rt.runner,
            rt.clock,
            targets,
            port_probe=rt.port_probe,
        )
        print("SSH is reachable on all targeted VMs.", file=rt.stdout)

    return int(ExitCode.SUCCESS)


def _cmd_setup_ssh(rt: CliRuntime, *, fleet_arg: str | None, vm_names: Sequence[str]) -> int:
    ensure_libvirt_prerequisites(rt.runner, host=rt.host)
    fleet = _resolve_config_fleet(rt, fleet_arg=fleet_arg, check_paths=False)
    _, all_vms, targets = _resolve_live_fleet(
        rt, fleet_arg=fleet_arg, vm_names=vm_names, allow_empty=False
    )
    unknown = [str(vm.name) for vm in targets if vm.name not in fleet.vms]
    if unknown:
        raise BadInputError(f"VM(s) not in {fleet.source}: {', '.join(unknown)}")
    incomplete = [
        str(vm.name)
        for vm in targets
        if fleet.vms[vm.name].ssh_key is None or not fleet.vms[vm.name].ssh_users
    ]
    if incomplete:
        raise BadInputError(
            f"setup-ssh needs ssh_key and ssh_users for {', '.join(incomplete)}; "
            f"add them in {fleet.source}, under [defaults] or the VM:\n"
            '    ssh_key = "generate"\n'
            '    ssh_users = ["<user>", "root"]'
        )

    known_hosts = rt.paths.known_hosts_path(fleet.name)
    known_hosts.parent.mkdir(parents=True, exist_ok=True)
    if fleet_needs_generated_key(fleet):
        ensure_generated_ssh_key(rt.runner, fleet.name, paths=rt.paths)
    live_ips = {vm.name: vm.metadata.ip for vm in all_vms}
    entries = [
        dc_replace(entry, ip=live_ips.get(entry.name, entry.ip))
        for entry in entries_from_fleet(fleet, paths=rt.paths)
    ]
    sync_fleet_ssh_config(fleet.name, entries, paths=rt.paths)

    failures: list[str] = []
    for vm in targets:
        try:
            _setup_vm_ssh(rt, fleet=fleet, vm=vm, known_hosts=known_hosts)
        except ExecutionError as exc:
            failures.append(str(exc))
    if failures:
        raise ExecutionError("\n".join(failures))
    return int(ExitCode.SUCCESS)


def _setup_vm_ssh(rt: CliRuntime, *, fleet: FleetConfig, vm: ManagedVm, known_hosts: Path) -> None:
    """Add the caller's key for each of the VM's ``ssh_users`` and check the logins."""
    state = domain_state(rt.runner, vm.name)
    if state != "running":
        raise ExecutionError(
            f"{vm.name}: is {state}; run `kslauncher start {vm.name} --wait`, then setup-ssh again"
        )
    ip = resolve_vm_ip(rt.runner, vm.name, vm.metadata)
    if ip is None:
        raise ExecutionError(f"{vm.name}: has no IP address yet; try again in a moment")
    config = fleet.vms[vm.name]
    private_key, _ = resolve_vm_ssh_key_path(config, fleet.name, paths=rt.paths)
    assert private_key is not None  # _cmd_setup_ssh checked ssh_key
    login = GuestLogin(
        vm_name=vm.name,
        ip=ip,
        private_key=private_key,
        public_key=private_key.with_name(f"{private_key.name}.pub"),
        known_hosts=known_hosts,
    )
    for user in config.ssh_users:
        added = setup_guest_user(rt.runner, rt.clock, login, user)
        outcome = "added your SSH key" if added else "already have access"
        print(f"{vm.name}: {user}: {outcome}", file=rt.stdout)


def _cmd_stop(
    rt: CliRuntime,
    *,
    fleet_arg: str | None,
    vm_names: Sequence[str],
    force: bool,
    wait: bool,
) -> int:
    ensure_libvirt_prerequisites(rt.runner, host=rt.host)
    _, _, targets = _resolve_live_fleet(
        rt, fleet_arg=fleet_arg, vm_names=vm_names, allow_empty=False
    )
    for vm in targets:
        if stop_vm(rt.runner, vm.name, force=force):
            verb = "stopped" if force else "stopping"
            print(f"{verb} {vm.name}", file=rt.stdout)
        else:
            print(f"{vm.name}: already shut off", file=rt.stdout)

    if wait:
        pending = [vm.name for vm in targets if domain_state(rt.runner, vm.name) != "shut off"]
        if pending:
            names = ", ".join(str(name) for name in pending)
            print(f"waiting for VM(s) to shut off: {names}", file=rt.stdout)
            wait_for_vms_shut_off(
                rt.runner,
                rt.clock,
                pending,
                poll_interval=2.0,
                timeout_seconds=DEFAULT_BOOT_WAIT_TIMEOUT_SECONDS,
            )
            print("VM(s) shut off.", file=rt.stdout)

    return int(ExitCode.SUCCESS)


def _cmd_rm(
    rt: CliRuntime,
    *,
    fleet_arg: str | None,
    vm_names: Sequence[str],
    keep_network: bool,
    yes: bool,
) -> int:
    ensure_libvirt_prerequisites(rt.runner, host=rt.host)
    fleet_name, all_fleet_vms, targets = _resolve_live_fleet(
        rt, fleet_arg=fleet_arg, vm_names=vm_names, allow_empty=False
    )
    _execute_rm(
        rt,
        fleet_name=fleet_name,
        all_fleet_vms=all_fleet_vms,
        targets=targets,
        keep_network=keep_network,
        yes=yes,
        preserve_fleet_access_for_replace=False,
    )
    return int(ExitCode.SUCCESS)


def _cmd_inventory(
    rt: CliRuntime,
    *,
    fleet_arg: str | None,
    vm_names: Sequence[str],
    as_json: bool,
) -> int:
    ensure_libvirt_prerequisites(rt.runner, host=rt.host)
    fleet_name, _, targets = _resolve_live_fleet(
        rt, fleet_arg=fleet_arg, vm_names=vm_names, allow_empty=False
    )
    hosts = collect_inventory_hosts(rt.runner, fleet_name, targets, paths=rt.paths)
    output = render_inventory_json(hosts) if as_json else render_inventory_yaml(hosts)
    rt.stdout.write(output)
    return int(ExitCode.SUCCESS)


def _cmd_console(rt: CliRuntime, *, vm_name: str, mode: ConsoleMode) -> int:
    ensure_libvirt_prerequisites(rt.runner, host=rt.host)
    open_console(
        rt.runner,
        VmName(vm_name),
        mode=mode,
        host=rt.host,
        environ=rt.environ,
    )
    return int(ExitCode.SUCCESS)


def _cmd_snap_create(
    rt: CliRuntime,
    *,
    fleet_arg: str | None,
    vm_names: Sequence[str],
    snap_arg: str | None,
    offline: bool,
) -> int:
    ensure_libvirt_prerequisites(rt.runner, host=rt.host)
    _, _, targets = _resolve_live_fleet(
        rt, fleet_arg=fleet_arg, vm_names=vm_names, allow_empty=False
    )
    snap_name = (
        validate_snapshot_name(snap_arg) if snap_arg is not None else default_snapshot_name()
    )
    result = create_snapshots(
        rt.runner,
        rt.clock,
        [vm.name for vm in targets],
        snap_name=snap_name,
        offline=offline,
    )
    for vm_name in result.succeeded:
        print(f"created snapshot {snap_name!r} on {vm_name}", file=rt.stdout)
    if result.failures:
        lines = [
            f"failed to create snapshot {snap_name!r} on {len(result.failures)} VM(s):",
            *(f"    {vm_name}: {err}" for vm_name, err in result.failures),
        ]
        raise ExecutionError("\n".join(lines))
    return int(ExitCode.SUCCESS)


def _cmd_snap_list(
    rt: CliRuntime,
    *,
    fleet_arg: str | None,
    vm_names: Sequence[str],
) -> int:
    ensure_libvirt_prerequisites(rt.runner, host=rt.host)
    _, _, targets = _resolve_live_fleet(
        rt, fleet_arg=fleet_arg, vm_names=vm_names, allow_empty=False
    )
    vm_snaps = [(vm.name, list_snapshots(rt.runner, vm.name)) for vm in targets]
    print(format_snapshot_list(vm_snaps), file=rt.stdout)
    return int(ExitCode.SUCCESS)


def _cmd_snap_revert(
    rt: CliRuntime,
    *,
    fleet_arg: str | None,
    vm_names: Sequence[str],
    snap_arg: str | None,
    yes: bool,
) -> int:
    ensure_libvirt_prerequisites(rt.runner, host=rt.host)
    _, _, targets = _resolve_live_fleet(
        rt, fleet_arg=fleet_arg, vm_names=vm_names, allow_empty=False
    )
    requested_snap = validate_snapshot_name(snap_arg) if snap_arg is not None else None
    plan = resolve_revert_plan(rt.runner, [vm.name for vm in targets], snap_name=requested_snap)

    summary_lines = [
        "The following VMs will be reverted (changes since each snapshot will be discarded):",
        *(f"  {vm_name} -> {snap_name}" for vm_name, snap_name in plan),
    ]
    if not _confirm("\n".join(summary_lines), yes=yes, stdin=rt.stdin, stdout=rt.stdout):
        print("Aborted.", file=rt.stdout)
        return int(ExitCode.SUCCESS)

    result = revert_snapshots(rt.runner, plan)
    plan_map = dict(plan)
    for vm_name in result.succeeded:
        print(f"reverted {vm_name} -> {plan_map[vm_name]}", file=rt.stdout)
    if result.failures:
        lines = [
            f"failed to revert {len(result.failures)} VM(s):",
            *(f"    {vm_name}: {err}" for vm_name, err in result.failures),
        ]
        raise ExecutionError("\n".join(lines))
    return int(ExitCode.SUCCESS)


def _cmd_snap_rm(
    rt: CliRuntime,
    *,
    fleet_arg: str | None,
    vm_names: Sequence[str],
    snap_arg: str,
    yes: bool,
) -> int:
    ensure_libvirt_prerequisites(rt.runner, host=rt.host)
    _, _, targets = _resolve_live_fleet(
        rt, fleet_arg=fleet_arg, vm_names=vm_names, allow_empty=False
    )
    snap_name = validate_snapshot_name(snap_arg)
    target_names = [vm.name for vm in targets]

    # Verify snapshot exists on all target VMs and is internal before prompting.
    validate_delete_snapshots(rt.runner, target_names, snap_name=snap_name)

    summary_lines = [
        f"Snapshot {snap_name!r} will be deleted from the following VM(s):",
        *(f"  - {vm_name}" for vm_name in target_names),
    ]
    if not _confirm("\n".join(summary_lines), yes=yes, stdin=rt.stdin, stdout=rt.stdout):
        print("Aborted.", file=rt.stdout)
        return int(ExitCode.SUCCESS)

    result = delete_snapshots(rt.runner, target_names, snap_name=snap_name, validate=False)
    for vm_name in result.succeeded:
        print(f"deleted snapshot {snap_name!r} on {vm_name}", file=rt.stdout)
    if result.failures:
        lines = [
            f"failed to delete snapshot {snap_name!r} on {len(result.failures)} VM(s):",
            *(f"    {vm_name}: {err}" for vm_name, err in result.failures),
        ]
        raise ExecutionError("\n".join(lines))
    return int(ExitCode.SUCCESS)


# ---------------------------------------------------------------------------
# Helpers for create --dry-run, rm summary/execution, and prompts
# ---------------------------------------------------------------------------


def _print_create_dry_run(rt: CliRuntime, *, plan: _CreatePlan, cache_dir: Path) -> None:
    fleet = plan.fleet
    print(f"Dry run for fleet {fleet.name!r} ({fleet.source}):", file=rt.stdout)
    if fleet.network is not None:
        print(
            f"  network: ensure managed network {fleet.network.name!r} ({fleet.network.cidr})",
            file=rt.stdout,
        )
    if plan.adopt_updates:
        names = ", ".join(str(vm_name) for vm_name, _ in plan.adopt_updates)
        print(f"  adopt: would update metadata source path on VM(s): {names}", file=rt.stdout)
    if plan.to_replace:
        names = ", ".join(str(vm.name) for vm in plan.to_replace)
        print(f"  replace: would remove existing VM(s): {names}", file=rt.stdout)
    for vm in plan.to_create:
        staged = staged_kickstart_path(fleet.name, vm.name, cache_dir=cache_dir)
        cmd = build_virt_install_command(vm, staged_kickstart=staged)
        print(f"  create {vm.name}: {shlex.join(cmd)}", file=rt.stdout)


def _execute_rm(
    rt: CliRuntime,
    *,
    fleet_name: FleetName,
    all_fleet_vms: Sequence[ManagedVm],
    targets: Sequence[ManagedVm],
    keep_network: bool,
    yes: bool,
    preserve_fleet_access_for_replace: bool,
) -> bool:
    target_names = {vm.name for vm in targets}
    remaining = [vm for vm in all_fleet_vms if vm.name not in target_names]

    other_deps = collect_other_domain_dependencies(rt.runner, excluding=target_names)

    plans: dict[VmName, tuple[int, VmVolumePlan, bool]] = {}
    external_snaps_by_vm: dict[VmName, tuple[str, ...]] = {}
    for vm in targets:
        snaps = list_snapshots(rt.runner, vm.name)
        plan = inspect_vm_volumes(rt.runner, vm.name, vm.metadata, snapshots=snaps)
        uefi = vm.metadata.boot == "uefi" or domain_uses_uefi(domain_dumpxml(rt.runner, vm.name))
        plans[vm.name] = (len(snaps), plan, uefi)
        ext_names = tuple(str(s.name) for s in snaps if s.is_external)
        if ext_names:
            external_snaps_by_vm[vm.name] = ext_names

    shared_conflicts: list[str] = []
    seen_conflicts: set[tuple[VmName, Path]] = set()
    for vm in targets:
        _, plan, _ = plans[vm.name]
        for vol in plan.all_deletable:
            dependents = other_deps.get(vol)
            if dependents and (vm.name, vol) not in seen_conflicts:
                seen_conflicts.add((vm.name, vol))
                dep_names = ", ".join(sorted(str(d) for d in dependents))
                shared_conflicts.append(f"  {vm.name}: {vol} (used by {dep_names})")
    if shared_conflicts:
        raise BadInputError(
            "cannot remove target VM(s) because another VM depends on their storage:\n"
            + "\n".join(shared_conflicts)
        )

    managed_networks = _managed_networks_for_vms(rt.runner, fleet_name, targets)
    networks_to_remove: list[NetworkName] = []
    networks_to_update: list[NetworkName] = []
    for net_name in managed_networks:
        if not keep_network and not network_in_use_by_other_vms(
            rt.runner, net_name, excluding=target_names
        ):
            networks_to_remove.append(net_name)
        else:
            networks_to_update.append(net_name)

    cache_dir = rt.cache_dir_for(fleet_name)
    staged_files = [
        p
        for vm in targets
        if (p := staged_kickstart_path(fleet_name, vm.name, cache_dir=cache_dir)).exists()
    ]

    summary = _format_rm_summary(
        fleet_name=fleet_name,
        targets=targets,
        plans={name: (count, plan) for name, (count, plan, _uefi) in plans.items()},
        external_snaps_by_vm=external_snaps_by_vm,
        networks_to_remove=networks_to_remove,
        staged_files=staged_files,
        deleting_fleet_access=not remaining and not preserve_fleet_access_for_replace,
        paths=rt.paths,
    )
    if not _confirm(summary, yes=yes, stdin=rt.stdin, stdout=rt.stdout):
        print("Aborted.", file=rt.stdout)
        return False

    for vm_name, ext_names in external_snaps_by_vm.items():
        print(
            f"warning: {vm_name} has external snapshot(s) ({', '.join(ext_names)}) created "
            "outside kslauncher; check storage pools for leftover memory or CD-ROM overlay files",
            file=rt.stderr,
        )

    # Undefine every target VM first, then delete deduplicated volumes once so two targets
    # in the same `rm` sharing a backing file or overlay clean up cleanly.
    all_volumes: list[Path] = []
    seen_volumes: set[Path] = set()
    for vm in targets:
        _, plan, uefi = plans[vm.name]
        remove_vm(rt.runner, vm.name, (), uefi=uefi)
        for vol in plan.all_deletable:
            if vol not in seen_volumes:
                seen_volumes.add(vol)
                all_volumes.append(vol)
        print(f"removed {vm.name}", file=rt.stdout)

    volume_errors = list(delete_volumes_and_refresh_pools(rt.runner, all_volumes))

    remove_staged_kickstarts(fleet_name, tuple(vm.name for vm in targets), cache_dir=cache_dir)

    for net_name in networks_to_remove:
        teardown_managed_network(rt.runner, net_name)
        print(f"removed managed network {net_name}", file=rt.stdout)
    for net_name in networks_to_update:
        update_network_dns_after_rm(rt.runner, net_name, remaining_vms=remaining)
        if keep_network and not remaining and not preserve_fleet_access_for_replace:
            print(
                f"kept managed network {net_name!r}; remove later with: "
                f"virsh --connect {LIBVIRT_URI} net-destroy {net_name} && "
                f"virsh --connect {LIBVIRT_URI} net-undefine {net_name}",
                file=rt.stdout,
            )

    removed_known_hosts_targets: list[str] = []
    for vm in targets:
        removed_known_hosts_targets.append(str(vm.name))
        if vm.metadata.ip is not None:
            removed_known_hosts_targets.append(str(vm.metadata.ip))

    if preserve_fleet_access_for_replace:
        remove_known_hosts_entries(
            rt.runner, rt.paths.known_hosts_path(fleet_name), removed_known_hosts_targets
        )
    else:
        remaining_entries = [
            SshHostEntry(
                name=vm.name,
                ip=vm.metadata.ip,
                ssh_users=vm.metadata.ssh_users,
                ssh_key=resolve_live_ssh_key_path(
                    fleet_name,
                    ssh_key=vm.metadata.ssh_key,
                    ssh_key_generated=vm.metadata.ssh_key_generated,
                    paths=rt.paths,
                ),
                ssh_config=vm.metadata.ssh_config,
            )
            for vm in remaining
        ]
        cleanup_fleet_access(
            rt.runner,
            fleet_name,
            removed_targets=removed_known_hosts_targets,
            remaining_entries=remaining_entries,
            paths=rt.paths,
        )

    if volume_errors:
        lines = [
            "some storage volumes could not be deleted (other resources were cleaned up):",
            *(f"    {err}" for err in volume_errors),
        ]
        raise ExecutionError("\n".join(lines))

    return True


def _managed_networks_for_vms(
    runner: Runner,
    fleet_name: FleetName,
    vms: Sequence[ManagedVm],
) -> tuple[NetworkName, ...]:
    nets: list[NetworkName] = []
    for vm in vms:
        net_name = vm.metadata.managed_network
        if net_name is None or net_name in nets:
            continue
        xml_text = network_dumpxml(runner, net_name)
        if xml_text is None:
            continue
        net_meta = parse_network_metadata_from_xml(xml_text)
        if net_meta is not None and net_meta.fleet == fleet_name:
            nets.append(net_name)
    return tuple(nets)


def _format_rm_summary(
    *,
    fleet_name: FleetName,
    targets: Sequence[ManagedVm],
    plans: Mapping[VmName, tuple[int, VmVolumePlan]],
    external_snaps_by_vm: Mapping[VmName, Sequence[str]],
    networks_to_remove: Sequence[NetworkName],
    staged_files: Sequence[Path],
    deleting_fleet_access: bool,
    paths: AccessPaths,
) -> str:
    lines: list[str] = [f"The following resources in fleet {fleet_name!r} will be deleted:"]
    lines.append("  VMs:")
    for vm in targets:
        snap_count, plan = plans[vm.name]
        snap_note = f"{snap_count} snapshot(s)"
        lines.append(f"    - {vm.name} ({snap_note})")
        ext_names = external_snaps_by_vm.get(vm.name, ())
        if ext_names:
            lines.append(
                f"        warning: external snapshot(s) ({', '.join(ext_names)}) detected; "
                "external memory or CD-ROM overlay files may need manual cleanup"
            )
        for vol in plan.managed_volumes:
            lines.append(f"        disk: {vol}")
        for extra in plan.extra_volumes:
            lines.append(f"        disk (UNTRACKED / attached outside kslauncher): {extra}")
        for dev in plan.host_devices:
            lines.append(f"        block device (detached, not deleted): {dev}")
        for cdrom in plan.cdrom_paths:
            lines.append(f"        cdrom (detached, not deleted): {cdrom}")

    if networks_to_remove:
        lines.append("  Managed networks:")
        for net_name in networks_to_remove:
            lines.append(f"    - {net_name}")

    if staged_files:
        lines.append("  Staged kickstarts:")
        for path in staged_files:
            lines.append(f"    - {path}")

    if deleting_fleet_access:
        access_files = [
            p
            for p in (
                paths.fleet_ssh_config(fleet_name),
                paths.known_hosts_path(fleet_name),
                paths.generated_key_path(fleet_name),
                paths.generated_pub_path(fleet_name),
            )
            if p.exists()
        ]
        if access_files:
            lines.append("  SSH files (last VM in fleet):")
            for path in access_files:
                lines.append(f"    - {path}")
    else:
        lines.append(
            f"  SSH files: update {paths.fleet_ssh_config(fleet_name)} and "
            f"prune {paths.known_hosts_path(fleet_name)}"
        )

    return "\n".join(lines)


def _confirm(summary: str, *, yes: bool, stdin: TextIO, stdout: TextIO) -> bool:
    print(summary, file=stdout)
    if yes:
        return True
    if not stdin.isatty():
        raise BadInputError("confirmation required; pass -y/--yes when running without a terminal")
    stdout.write("Proceed? [y/N] ")
    stdout.flush()
    answer = stdin.readline().strip().lower()
    return answer in {"y", "yes"}
