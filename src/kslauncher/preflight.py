"""Environment checks for ``kslauncher doctor`` and early pre-flight validation."""

from __future__ import annotations

import grp
import os
import pwd
import shutil
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from kslauncher.errors import MissingPrerequisiteError
from kslauncher.process import Result, Runner

LIBVIRT_URI = "qemu:///system"


def virsh(
    runner: Runner,
    *args: str | Path,
    capture: bool = True,
    check: bool = True,
) -> Result:
    """Invoke ``virsh --connect qemu:///system`` with ARGS."""
    return runner(["virsh", "--connect", LIBVIRT_URI, *args], capture=capture, check=check)


CheckStatus = Literal["ok", "warn", "fail"]


@dataclass(frozen=True, slots=True, kw_only=True)
class CheckResult:
    """Outcome of a single ``kslauncher doctor`` check."""

    name: str
    status: CheckStatus
    detail: str
    hint: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class HostEnv:
    """Injectable host environment hooks so doctor checks stay unit-testable."""

    which: Callable[[str], str | None] = shutil.which
    euid: Callable[[], int] = os.geteuid
    uid: Callable[[], int] = os.getuid
    groups: Callable[[], Sequence[int]] = os.getgroups
    username_for_uid: Callable[[int], str] = lambda uid: pwd.getpwuid(uid).pw_name
    primary_gid_for_uid: Callable[[int], int] = lambda uid: pwd.getpwuid(uid).pw_gid
    group_info: Callable[[str], tuple[int, Sequence[str]] | None] = lambda name: _lookup_group(name)
    is_ostree: Callable[[], bool] = lambda: Path("/run/ostree-booted").exists()
    cockpit_machines_installed: Callable[[], bool] = lambda: Path(
        "/usr/share/cockpit/machines"
    ).is_dir()


def _lookup_group(name: str) -> tuple[int, Sequence[str]] | None:
    try:
        entry = grp.getgrnam(name)
    except KeyError:
        return None
    return (entry.gr_gid, tuple(entry.gr_mem))


def run_doctor(runner: Runner, *, host: HostEnv | None = None) -> tuple[CheckResult, ...]:
    """Run all host environment checks and return structured results."""
    env = HostEnv() if host is None else host
    is_atomic = env.is_ostree()
    results: list[CheckResult] = []

    virsh_path = env.which("virsh")
    if virsh_path:
        results.append(CheckResult(name="virsh", status="ok", detail=virsh_path))
    else:
        results.append(
            CheckResult(
                name="virsh",
                status="fail",
                detail="not found on PATH",
                hint=_pkg_hint("libvirt-client", is_atomic=is_atomic),
            )
        )

    virt_install_path = env.which("virt-install")
    if virt_install_path:
        results.append(CheckResult(name="virt-install", status="ok", detail=virt_install_path))
    else:
        results.append(
            CheckResult(
                name="virt-install",
                status="fail",
                detail="not found on PATH",
                hint=_pkg_hint("virt-install", is_atomic=is_atomic),
            )
        )

    osinfo_query_path = env.which("osinfo-query")
    if osinfo_query_path:
        results.append(CheckResult(name="osinfo-query", status="ok", detail=osinfo_query_path))
    else:
        results.append(
            CheckResult(
                name="osinfo-query",
                status="fail",
                detail="not found on PATH",
                hint=_pkg_hint("libosinfo", is_atomic=is_atomic),
            )
        )

    results.append(_check_libvirt_group(env))

    if virsh_path:
        results.append(_check_libvirt_access(runner, is_atomic=is_atomic))
        results.append(_check_default_pool(runner))
    else:
        results.append(
            CheckResult(
                name="qemu:///system",
                status="fail",
                detail="skipped (virsh not installed)",
            )
        )
        results.append(
            CheckResult(
                name="default storage pool",
                status="fail",
                detail="skipped (virsh not installed)",
            )
        )

    ssh_keygen_path = env.which("ssh-keygen")
    if ssh_keygen_path:
        results.append(CheckResult(name="ssh-keygen", status="ok", detail=ssh_keygen_path))
    else:
        results.append(
            CheckResult(
                name="ssh-keygen",
                status="warn",
                detail="not found on PATH (needed for ssh_key = 'generate')",
                hint=_pkg_hint("openssh", is_atomic=is_atomic),
            )
        )

    virt_viewer_path = env.which("virt-viewer")
    if virt_viewer_path:
        results.append(CheckResult(name="virt-viewer", status="ok", detail=virt_viewer_path))
    else:
        results.append(
            CheckResult(
                name="virt-viewer",
                status="warn",
                detail="not found on PATH (optional graphical console)",
                hint=_pkg_hint("virt-viewer", is_atomic=is_atomic),
            )
        )

    results.append(_check_cockpit(runner, env, is_atomic=is_atomic))
    return tuple(results)


def ensure_libvirt_prerequisites(
    runner: Runner,
    *,
    require_virt_install: bool = False,
    host: HostEnv | None = None,
) -> None:
    """Fail fast if core libvirt tooling or ``qemu:///system`` access is unavailable."""
    env = HostEnv() if host is None else host
    is_atomic = env.is_ostree()
    if env.which("virsh") is None:
        raise MissingPrerequisiteError(
            f"virsh is not installed ({_pkg_hint('libvirt-client', is_atomic=is_atomic)})"
        )
    if require_virt_install and env.which("virt-install") is None:
        raise MissingPrerequisiteError(
            f"virt-install is not installed ({_pkg_hint('virt-install', is_atomic=is_atomic)})"
        )
    if require_virt_install and env.which("osinfo-query") is None:
        raise MissingPrerequisiteError(
            f"osinfo-query is not installed ({_pkg_hint('libosinfo', is_atomic=is_atomic)})"
        )
    access = _check_libvirt_access(runner, is_atomic=is_atomic)
    if access.status == "fail":
        hint = f"\n{access.hint}" if access.hint else ""
        raise MissingPrerequisiteError(f"cannot connect to {LIBVIRT_URI}: {access.detail}{hint}")


def format_doctor_report(results: Sequence[CheckResult]) -> str:
    """Format doctor results into an aligned human-readable report."""
    lines: list[str] = []
    for item in results:
        tag = {"ok": "OK  ", "warn": "WARN", "fail": "FAIL"}[item.status]
        lines.append(f"[{tag}] {item.name}: {item.detail}")
        if item.hint:
            lines.append(f"       hint: {item.hint}")
    return "\n".join(lines)


def _check_libvirt_group(env: HostEnv) -> CheckResult:
    if env.euid() == 0:
        return CheckResult(name="libvirt group", status="ok", detail="running as root (skipped)")

    group = env.group_info("libvirt")
    if group is None:
        return CheckResult(
            name="libvirt group",
            status="fail",
            detail="group 'libvirt' does not exist on this host",
            hint=_pkg_hint("libvirt", is_atomic=env.is_ostree()),
        )

    gid, members = group
    uid = env.uid()
    username = env.username_for_uid(uid)
    in_session = gid in env.groups() or env.primary_gid_for_uid(uid) == gid
    in_etc_group = username in members or env.primary_gid_for_uid(uid) == gid

    if in_session:
        return CheckResult(name="libvirt group", status="ok", detail=f"{username} is in libvirt")
    if in_etc_group:
        return CheckResult(
            name="libvirt group",
            status="fail",
            detail=f"{username} is listed in libvirt, but this login session does not have it yet",
            hint="log out and log back in (or run `newgrp libvirt` in this shell)",
        )
    return CheckResult(
        name="libvirt group",
        status="fail",
        detail=f"{username} is not in the libvirt group",
        hint=f"run `sudo usermod -aG libvirt {username}` then log out and log back in",
    )


def _check_libvirt_access(runner: Runner, *, is_atomic: bool) -> CheckResult:
    res = runner(["virsh", "--connect", LIBVIRT_URI, "uri"], capture=True, check=False)
    if res.returncode == 0:
        uri = res.stdout.strip() or LIBVIRT_URI
        return CheckResult(name="qemu:///system", status="ok", detail=f"connected ({uri})")
    detail = res.stderr.strip().splitlines()[-1] if res.stderr.strip() else "connection failed"
    hint = (
        "ensure libvirtd/virtqemud is active and you are in the libvirt group"
        if not is_atomic
        else "ensure libvirtd/virtqemud is enabled in your bootc image and you are in libvirt"
    )
    return CheckResult(name="qemu:///system", status="fail", detail=detail, hint=hint)


def _check_default_pool(runner: Runner) -> CheckResult:
    res = runner(
        ["virsh", "--connect", LIBVIRT_URI, "pool-info", "default"],
        capture=True,
        check=False,
    )
    if res.returncode != 0:
        return CheckResult(
            name="default storage pool",
            status="fail",
            detail="storage pool 'default' not found",
            hint=(
                "run `virsh --connect qemu:///system pool-define-as default dir "
                "--target /var/lib/libvirt/images && virsh --connect qemu:///system "
                "pool-autostart default && virsh --connect qemu:///system pool-start default`"
            ),
        )
    state = ""
    for line in res.stdout.splitlines():
        if line.lower().startswith("state:"):
            state = line.split(":", 1)[1].strip().lower()
            break
    if state == "running":
        return CheckResult(name="default storage pool", status="ok", detail="active")
    return CheckResult(
        name="default storage pool",
        status="fail",
        detail=f"pool 'default' is not running (state: {state or 'unknown'})",
        hint="run `virsh --connect qemu:///system pool-start default`",
    )


def _check_cockpit(runner: Runner, env: HostEnv, *, is_atomic: bool) -> CheckResult:
    has_machines = env.cockpit_machines_installed()
    res = runner(["systemctl", "is-active", "cockpit.socket"], capture=True, check=False)
    active = res.returncode == 0 and res.stdout.strip() == "active"

    if has_machines and active:
        return CheckResult(
            name="cockpit-machines",
            status="ok",
            detail="installed and cockpit.socket is active",
        )
    if not has_machines and not active:
        return CheckResult(
            name="cockpit-machines",
            status="warn",
            detail="not installed and cockpit.socket inactive (optional console fallback)",
            hint=_pkg_hint("cockpit-machines", is_atomic=is_atomic),
        )
    if not has_machines:
        return CheckResult(
            name="cockpit-machines",
            status="warn",
            detail="cockpit.socket active, but cockpit-machines is not installed",
            hint=_pkg_hint("cockpit-machines", is_atomic=is_atomic),
        )
    return CheckResult(
        name="cockpit-machines",
        status="warn",
        detail="installed, but cockpit.socket is not active",
        hint="run `sudo systemctl enable --now cockpit.socket`",
    )


def _pkg_hint(package: str, *, is_atomic: bool) -> str:
    if is_atomic:
        return f"add {package} to your bootc image or install via rpm-ostree"
    return f"install with `sudo dnf install {package}`"
