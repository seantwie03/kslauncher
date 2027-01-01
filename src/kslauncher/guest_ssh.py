"""SSH access to existing VMs: adds the caller's key through the QEMU guest agent."""

from __future__ import annotations

from dataclasses import dataclass
from ipaddress import IPv4Address
from pathlib import Path

from kslauncher.access import remove_known_hosts_entries
from kslauncher.config import UserName, VmName
from kslauncher.errors import ExecutionError
from kslauncher.preflight import virsh
from kslauncher.process import Clock, Result, Runner

# The guest agent and logins can come up a little later than port 22.
RETRY_TIMEOUT_SECONDS = 30.0
RETRY_INTERVAL_SECONDS = 2.0

# Fedora 45's original policy refuses the agent even with the boolean on.
_SELINUX_COMMAND = "dnf upgrade 'selinux-policy*' && setsebool -P virt_qemu_ga_manage_ssh on"


@dataclass(frozen=True, slots=True, kw_only=True)
class GuestLogin:
    """What ``ssh`` needs to log in to a VM with the caller's key."""

    vm_name: VmName
    ip: IPv4Address
    private_key: Path
    public_key: Path
    known_hosts: Path


def setup_guest_user(runner: Runner, clock: Clock, login: GuestLogin, user: UserName) -> bool:
    """Let the caller log in as USER. Return False if they already could.

    Raises ExecutionError with the likely cause if the key cannot be added or
    does not work afterwards.
    """
    result = _try_login(runner, login, user)
    if result.returncode == 0:
        return False

    _add_key(runner, clock, login, user)
    deadline = clock.now() + RETRY_TIMEOUT_SECONDS
    while True:
        result = _try_login(runner, login, user)
        if result.returncode == 0:
            return True
        if clock.now() >= deadline:
            raise ExecutionError(
                f"{login.vm_name}: added the SSH key for {user}, but cannot log in: "
                f"{_last_line(result)}"
            )
        clock.sleep(RETRY_INTERVAL_SECONDS)


def _try_login(runner: Runner, login: GuestLogin, user: UserName) -> Result:
    """Run ``true`` as USER, forgetting the VM's old host key if it was rebuilt."""
    result = _ssh_true(runner, login, user)
    if result.returncode != 0 and "HOST IDENTIFICATION HAS CHANGED" in result.stderr:
        remove_known_hosts_entries(runner, login.known_hosts, [str(login.vm_name), str(login.ip)])
        result = _ssh_true(runner, login, user)
    return result


def _ssh_true(runner: Runner, login: GuestLogin, user: UserName) -> Result:
    options = (
        "BatchMode=yes",
        "ConnectTimeout=10",
        "IdentitiesOnly=yes",
        "StrictHostKeyChecking=accept-new",
        f"UserKnownHostsFile={login.known_hosts}",
    )
    return runner(
        [
            "ssh",
            *(arg for option in options for arg in ("-o", option)),
            "-i",
            login.private_key,
            f"{user}@{login.ip}",
            "true",
        ],
        input="",
        capture=True,
        check=False,
    )


def _add_key(runner: Runner, clock: Clock, login: GuestLogin, user: UserName) -> None:
    deadline = clock.now() + RETRY_TIMEOUT_SECONDS
    while True:
        result = virsh(
            runner,
            "set-user-sshkeys",
            str(login.vm_name),
            str(user),
            "--file",
            login.public_key,
            check=False,
        )
        if result.returncode == 0:
            return
        # Retrying helps only while the agent is still starting.
        starting = "not connected" in result.stderr or "not responding" in result.stderr
        if not starting or clock.now() >= deadline:
            raise ExecutionError(
                f"{login.vm_name}: cannot add the SSH key for {user}: {_explain(result)}"
            )
        clock.sleep(RETRY_INTERVAL_SECONDS)


def _explain(result: Result) -> str:
    """Name the likely cause of a guest agent failure and how to fix it in the VM."""
    message = result.stderr.lower()
    if "not connected" in message or "not responding" in message:
        hint = "the guest agent does not run; in the VM, as root: dnf install qemu-guest-agent"
    elif "not permitted" in message or "permission denied" in message:
        hint = f"SELinux probably refuses it; in the VM, as root: {_SELINUX_COMMAND}"
    elif "disabled" in message or "not been found" in message or "not supported" in message:
        hint = "the guest agent does not allow it; see /etc/sysconfig/qemu-ga in the VM"
    else:
        return _last_line(result)
    return f"{hint}\n    {_last_line(result)}"


def _last_line(result: Result) -> str:
    lines = [line for line in result.stderr.splitlines() if line.strip()]
    return lines[-1].strip() if lines else f"exit status {result.returncode}"
