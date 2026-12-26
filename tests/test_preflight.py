"""Unit tests for preflight checks and kslauncher doctor."""

import pytest

from kslauncher.errors import MissingPrerequisiteError
from kslauncher.preflight import (
    HostEnv,
    ensure_libvirt_prerequisites,
    format_doctor_report,
    run_doctor,
)
from kslauncher.process import Result
from tests.fakes import FakeRunner


def _healthy_host(*, euid: int = 1000, is_ostree: bool = False) -> HostEnv:
    return HostEnv(
        which=lambda name: f"/usr/bin/{name}",
        euid=lambda: euid,
        uid=lambda: euid,
        groups=lambda: (1000, 999),
        username_for_uid=lambda _uid: "sean",
        primary_gid_for_uid=lambda _uid: 1000,
        group_info=lambda name: (999, ("sean",)) if name == "libvirt" else None,
        is_ostree=lambda: is_ostree,
        cockpit_machines_installed=lambda: True,
    )


def _healthy_runner() -> FakeRunner:
    def respond(argv: list[str], _stdin: str | None) -> Result:
        if "uri" in argv:
            return Result(returncode=0, stdout="qemu:///system\n", stderr="")
        if "pool-info" in argv:
            return Result(returncode=0, stdout="Name: default\nState: running\n", stderr="")
        if "is-active" in argv:
            return Result(returncode=0, stdout="active\n", stderr="")
        return Result(returncode=0, stdout="", stderr="")

    return FakeRunner(respond)


def test_doctor_all_healthy() -> None:
    results = run_doctor(_healthy_runner(), host=_healthy_host())
    assert all(item.status == "ok" for item in results)
    report = format_doctor_report(results)
    assert "[OK  ] virsh: /usr/bin/virsh" in report
    assert "[OK  ] default storage pool: active" in report


def test_doctor_skips_libvirt_group_as_root() -> None:
    results = run_doctor(_healthy_runner(), host=_healthy_host(euid=0))
    group_check = next(item for item in results if item.name == "libvirt group")
    assert group_check.status == "ok"
    assert "skipped" in group_check.detail


def test_doctor_reports_session_missing_libvirt_group() -> None:
    host = HostEnv(
        which=lambda name: f"/usr/bin/{name}",
        euid=lambda: 1000,
        uid=lambda: 1000,
        groups=lambda: (1000,),
        username_for_uid=lambda _uid: "sean",
        primary_gid_for_uid=lambda _uid: 1000,
        group_info=lambda _name: (999, ("sean",)),
        is_ostree=lambda: False,
        cockpit_machines_installed=lambda: False,
    )
    results = run_doctor(_healthy_runner(), host=host)
    group_check = next(item for item in results if item.name == "libvirt group")
    assert group_check.status == "fail"
    assert "does not have it yet" in group_check.detail
    assert group_check.hint is not None and "log out and log back in" in group_check.hint


def test_doctor_reports_missing_tools_and_atomic_hints() -> None:
    host = HostEnv(
        which=lambda _name: None,
        euid=lambda: 1000,
        uid=lambda: 1000,
        groups=lambda: (1000,),
        username_for_uid=lambda _uid: "sean",
        primary_gid_for_uid=lambda _uid: 1000,
        group_info=lambda _name: None,
        is_ostree=lambda: True,
        cockpit_machines_installed=lambda: False,
    )
    runner = FakeRunner(lambda _argv, _stdin: Result(returncode=3, stdout="inactive\n", stderr=""))
    results = run_doctor(runner, host=host)
    by_name = {item.name: item for item in results}
    assert by_name["virsh"].status == "fail"
    assert by_name["virsh"].hint is not None and "bootc" in by_name["virsh"].hint
    assert by_name["virt-install"].status == "fail"
    assert by_name["osinfo-query"].status == "fail"
    assert by_name["osinfo-query"].hint is not None and "libosinfo" in by_name["osinfo-query"].hint
    assert by_name["qemu:///system"].status == "fail"
    assert by_name["ssh-keygen"].status == "warn"
    assert by_name["virt-viewer"].status == "warn"
    assert by_name["cockpit-machines"].status == "warn"


def test_doctor_inactive_default_pool_and_cockpit_variants() -> None:
    def respond(argv: list[str], _stdin: str | None) -> Result:
        if "uri" in argv:
            return Result(returncode=0, stdout="qemu:///system\n", stderr="")
        if "pool-info" in argv:
            return Result(returncode=0, stdout="Name: default\nState: inactive\n", stderr="")
        if "is-active" in argv:
            return Result(returncode=3, stdout="inactive\n", stderr="")
        return Result(returncode=0, stdout="", stderr="")

    results = run_doctor(FakeRunner(respond), host=_healthy_host())
    by_name = {item.name: item for item in results}
    assert by_name["default storage pool"].status == "fail"
    assert "inactive" in by_name["default storage pool"].detail
    assert by_name["cockpit-machines"].status == "warn"
    assert "not active" in by_name["cockpit-machines"].detail


def test_ensure_libvirt_prerequisites_errors() -> None:
    no_virsh = HostEnv(which=lambda _name: None)
    with pytest.raises(MissingPrerequisiteError, match="virsh is not installed"):
        ensure_libvirt_prerequisites(_healthy_runner(), host=no_virsh)

    no_vi = HostEnv(which=lambda name: "/usr/bin/virsh" if name == "virsh" else None)
    with pytest.raises(MissingPrerequisiteError, match="virt-install is not installed"):
        ensure_libvirt_prerequisites(_healthy_runner(), require_virt_install=True, host=no_vi)

    no_osinfo = HostEnv(
        which=lambda name: f"/usr/bin/{name}" if name in {"virsh", "virt-install"} else None
    )
    with pytest.raises(MissingPrerequisiteError, match="osinfo-query is not installed"):
        ensure_libvirt_prerequisites(_healthy_runner(), require_virt_install=True, host=no_osinfo)

    bad_uri = FakeRunner(lambda _argv, _stdin: Result(returncode=1, stdout="", stderr="denied"))
    with pytest.raises(MissingPrerequisiteError, match="cannot connect to qemu:///system"):
        ensure_libvirt_prerequisites(bad_uri, host=_healthy_host())
