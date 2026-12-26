"""VM console launcher supporting virt-viewer, Cockpit, and virsh serial console."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Literal, assert_never

from kslauncher.config import VmName
from kslauncher.errors import MissingPrerequisiteError, NotFoundError
from kslauncher.libvirt import domain_dumpxml, domain_exists, domain_has_graphics
from kslauncher.preflight import LIBVIRT_URI, HostEnv
from kslauncher.process import Runner

ConsoleMode = Literal["auto", "viewer", "cockpit", "serial"]

COCKPIT_MACHINES_URL = "https://localhost:9090/machines"


def open_console(
    runner: Runner,
    vm_name: VmName,
    *,
    mode: ConsoleMode = "auto",
    host: HostEnv | None = None,
    environ: Mapping[str, str] | None = None,
) -> None:
    """Connect to VM_NAME's console using MODE."""
    if not domain_exists(runner, vm_name):
        raise NotFoundError(f"VM {vm_name!r} not found in {LIBVIRT_URI}")

    env = HostEnv() if host is None else host
    proc_env = os.environ if environ is None else environ

    match mode:
        case "viewer":
            _run_viewer(runner, vm_name, env, proc_env)
        case "cockpit":
            _run_cockpit(runner, env)
        case "serial":
            _run_serial(runner, vm_name)
        case "auto":
            _run_auto(runner, vm_name, env, proc_env)
        case _ as unreachable:
            assert_never(unreachable)


def _run_auto(
    runner: Runner,
    vm_name: VmName,
    host: HostEnv,
    environ: Mapping[str, str],
) -> None:
    has_gui_session = bool(environ.get("DISPLAY") or environ.get("WAYLAND_DISPLAY"))
    has_graphics = domain_has_graphics(domain_dumpxml(runner, vm_name))

    if has_graphics and has_gui_session:
        if host.which("virt-viewer") is not None:
            _run_viewer(runner, vm_name, host, environ)
            return
        if _cockpit_ready(runner, host) and host.which("xdg-open") is not None:
            runner(["xdg-open", COCKPIT_MACHINES_URL], capture=False, check=True)
            return

    _run_serial(runner, vm_name)


def _run_viewer(
    runner: Runner,
    vm_name: VmName,
    host: HostEnv,
    environ: Mapping[str, str],
) -> None:
    if not (environ.get("DISPLAY") or environ.get("WAYLAND_DISPLAY")):
        raise MissingPrerequisiteError(
            "no graphical session found (DISPLAY and WAYLAND_DISPLAY are unset); "
            "pass --mode serial or run from a desktop session"
        )
    if host.which("virt-viewer") is None:
        raise MissingPrerequisiteError(
            "virt-viewer is not installed; install it or pass --mode cockpit / --mode serial"
        )
    runner(["virt-viewer", "--connect", LIBVIRT_URI, str(vm_name)], detach=True)


def _run_cockpit(runner: Runner, host: HostEnv) -> None:
    if not host.cockpit_machines_installed():
        raise MissingPrerequisiteError("cockpit-machines is not installed")
    if not _cockpit_socket_active(runner):
        raise MissingPrerequisiteError(
            "cockpit.socket is not active; start it with `sudo systemctl enable --now cockpit.socket`"
        )
    if host.which("xdg-open") is None:
        raise MissingPrerequisiteError("xdg-open is not installed")
    runner(["xdg-open", COCKPIT_MACHINES_URL], capture=False, check=True)


def _run_serial(runner: Runner, vm_name: VmName) -> None:
    runner(["virsh", "--connect", LIBVIRT_URI, "console", str(vm_name)], capture=False, check=True)


def _cockpit_ready(runner: Runner, host: HostEnv) -> bool:
    return host.cockpit_machines_installed() and _cockpit_socket_active(runner)


def _cockpit_socket_active(runner: Runner) -> bool:
    res = runner(["systemctl", "is-active", "cockpit.socket"], capture=True, check=False)
    return res.returncode == 0 and res.stdout.strip() == "active"
