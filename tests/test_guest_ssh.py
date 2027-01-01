"""Unit and CLI tests for `kslauncher setup-ssh`."""

from dataclasses import dataclass, field, replace
from ipaddress import IPv4Address
from pathlib import Path

import pytest

from kslauncher.access import AccessPaths
from kslauncher.cli import main
from kslauncher.config import FleetName, UserName, VmName
from kslauncher.errors import ExecutionError, ExitCode
from kslauncher.guest_ssh import GuestLogin, setup_guest_user
from kslauncher.process import Result
from tests.fakes import OK, FakeClock, FakeRunner
from tests.test_cli import FakeLibvirtState, _make_fleet_dir, _runtime

DENIED = Result(returncode=255, stdout="", stderr="Permission denied (publickey).\n")
AGENT_ERROR = "error: guest agent command failed: unable to execute QEMU agent command"


def _agent_failure(stderr: str) -> Result:
    return Result(returncode=1, stdout="", stderr=f"{stderr}\n")


@dataclass
class FakeGuest:
    """A VM whose guest agent adds keys, and whose sshd accepts users with a key."""

    users_with_key: set[str] = field(default_factory=set)
    agent_failures: list[Result] = field(default_factory=list)
    logins_work: bool = True
    host_key_changed: bool = False

    def respond(self, argv: list[str], _stdin: str | None) -> Result:
        if argv[0] == "ssh":
            if self.host_key_changed:
                return Result(
                    returncode=255,
                    stdout="",
                    stderr="@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @\n",
                )
            user = argv[-2].split("@")[0]
            return OK if user in self.users_with_key and self.logins_work else DENIED
        if argv[0] == "ssh-keygen":
            self.host_key_changed = False
            return OK
        assert argv[3] == "set-user-sshkeys"
        if self.agent_failures:
            return self.agent_failures.pop(0)
        self.users_with_key.add(argv[5])
        return OK


def _login(tmp_path: Path) -> GuestLogin:
    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text("172.25.250.10 ssh-ed25519 OLD\n", encoding="utf-8")
    return GuestLogin(
        vm_name=VmName("servera"),
        ip=IPv4Address("172.25.250.10"),
        private_key=tmp_path / "id_ed25519",
        public_key=tmp_path / "id_ed25519.pub",
        known_hosts=known_hosts,
    )


def test_existing_access_is_left_alone(tmp_path: Path) -> None:
    runner = FakeRunner(FakeGuest(users_with_key={"student"}).respond)
    assert setup_guest_user(runner, FakeClock(), _login(tmp_path), UserName("student")) is False
    assert [call[0] for call in runner.calls] == ["ssh"]


def test_key_is_added_through_agent_and_login_checked(tmp_path: Path) -> None:
    runner = FakeRunner(FakeGuest().respond)
    login = _login(tmp_path)
    assert setup_guest_user(runner, FakeClock(), login, UserName("student")) is True
    assert [call[0] for call in runner.calls] == ["ssh", "virsh", "ssh"]
    assert runner.calls[1][3:] == [
        "set-user-sshkeys",
        "servera",
        "student",
        "--file",
        str(login.public_key),
    ]


def test_old_host_key_of_rebuilt_vm_is_removed(tmp_path: Path) -> None:
    guest = FakeGuest(users_with_key={"root"}, host_key_changed=True)
    runner = FakeRunner(guest.respond)
    assert setup_guest_user(runner, FakeClock(), _login(tmp_path), UserName("root")) is False
    removed = [call[call.index("-R") + 1] for call in runner.calls if call[0] == "ssh-keygen"]
    assert removed == ["servera", "172.25.250.10"]


def test_waits_for_starting_agent(tmp_path: Path) -> None:
    starting = _agent_failure(
        "error: Guest agent is not responding: QEMU guest agent is not connected"
    )
    clock = FakeClock()
    runner = FakeRunner(FakeGuest(agent_failures=[starting, starting]).respond)
    assert setup_guest_user(runner, clock, _login(tmp_path), UserName("root")) is True
    assert clock.slept == [2.0, 2.0]


@pytest.mark.parametrize(
    ("stderr", "hint"),
    [
        (
            "error: Guest agent is not responding: QEMU guest agent is not connected",
            "dnf install qemu-guest-agent",
        ),
        (
            f"{AGENT_ERROR}: failed to set group for user 'root': Operation not permitted",
            "setsebool -P virt_qemu_ga_manage_ssh on",
        ),
        (
            f"{AGENT_ERROR}: Command guest-ssh-add-authorized-keys has been disabled",
            "/etc/sysconfig/qemu-ga",
        ),
        ("error: something else", "error: something else"),
    ],
)
def test_agent_failure_names_cause(tmp_path: Path, stderr: str, hint: str) -> None:
    runner = FakeRunner(FakeGuest(agent_failures=[_agent_failure(stderr)] * 50).respond)
    with pytest.raises(ExecutionError) as excinfo:
        setup_guest_user(runner, FakeClock(), _login(tmp_path), UserName("root"))
    message = str(excinfo.value)
    assert "servera: cannot add the SSH key for root" in message
    assert hint in message
    assert stderr in message


def test_added_key_that_does_not_work_is_an_error(tmp_path: Path) -> None:
    runner = FakeRunner(FakeGuest(logins_work=False).respond)
    with pytest.raises(ExecutionError, match="cannot log in: Permission denied"):
        setup_guest_user(runner, FakeClock(), _login(tmp_path), UserName("root"))


def _other_users_paths(tmp_path: Path) -> AccessPaths:
    return AccessPaths(home=tmp_path / "other-home", data_dir=tmp_path / "other-data")


def _with_guest(state: FakeLibvirtState, guest: FakeGuest) -> FakeRunner:
    def respond(argv: list[str], stdin: str | None) -> Result:
        if argv[0] == "ssh" or "set-user-sshkeys" in argv:
            return guest.respond(argv, stdin)
        return state._respond(argv, stdin)

    return FakeRunner(respond)


def test_cli_setup_ssh_gives_another_user_access(tmp_path: Path) -> None:
    fleet_dir = _make_fleet_dir(tmp_path)
    fleet = FleetName("rhel-lab")
    state = FakeLibvirtState()
    rt, _out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["create", "--wait"], runtime=rt) == int(ExitCode.SUCCESS)
    assert main(["start", "servera"], runtime=rt) == int(ExitCode.SUCCESS)

    guest = FakeGuest()
    paths = _other_users_paths(tmp_path)
    rt, out, err, _ = _runtime(state, tmp_path, fleet_dir)
    rt = replace(rt, runner=_with_guest(state, guest), paths=paths)

    # The shut-off serverb is reported, and does not keep servera from being set up.
    assert main(["setup-ssh"], runtime=rt) == int(ExitCode.EXECUTION_FAILED)
    assert "servera: student: added your SSH key" in out.getvalue()
    assert "servera: root: added your SSH key" in out.getvalue()
    assert "serverb: is shut off; run `kslauncher start serverb --wait`" in err.getvalue()
    assert paths.generated_key_path(fleet).is_file()
    ssh_config = paths.fleet_ssh_config(fleet).read_text(encoding="utf-8")
    assert str(paths.generated_key_path(fleet)) in ssh_config

    assert main(["setup-ssh", "servera"], runtime=rt) == int(ExitCode.SUCCESS)
    assert "servera: root: already have access" in out.getvalue()

    # The inventory has this user's key, not the key of the VM's creator.
    assert main(["inventory"], runtime=rt) == int(ExitCode.SUCCESS)
    assert f"ansible_ssh_private_key_file: {paths.generated_key_path(fleet)}" in out.getvalue()


def test_cli_setup_ssh_without_settings_changes_nothing(tmp_path: Path) -> None:
    fleet_dir = _make_fleet_dir(tmp_path)
    toml = fleet_dir / "kslauncher.toml"
    state = FakeLibvirtState()
    rt, _out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["create", "--wait"], runtime=rt) == int(ExitCode.SUCCESS)

    text = toml.read_text(encoding="utf-8")
    without_settings = text.replace('ssh_key = "generate"\nssh_config = true\n', "")
    (fleet_dir / "server.ks.j2").write_text("reboot\n", encoding="utf-8")
    toml.write_text(without_settings, encoding="utf-8")
    rt, _out, err, _ = _runtime(state, tmp_path, fleet_dir)
    rt = replace(rt, paths=_other_users_paths(tmp_path))
    assert main(["setup-ssh", "servera"], runtime=rt) == int(ExitCode.BAD_INPUT)
    assert "setup-ssh needs ssh_key and ssh_users for servera" in err.getvalue()
    assert 'ssh_key = "generate"' in err.getvalue()
    assert toml.read_text(encoding="utf-8") == without_settings
    assert not rt.paths.home.exists()
    assert not rt.paths.data_dir.exists()


def test_cli_setup_ssh_refuses_vm_missing_from_toml(tmp_path: Path) -> None:
    fleet_dir = _make_fleet_dir(tmp_path)
    toml = fleet_dir / "kslauncher.toml"
    state = FakeLibvirtState()
    rt, _out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["create", "--wait"], runtime=rt) == int(ExitCode.SUCCESS)

    text = toml.read_text(encoding="utf-8")
    toml.write_text(text[: text.index("[vms.serverb]")], encoding="utf-8")
    rt, _out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["setup-ssh", "serverb"], runtime=rt) == int(ExitCode.BAD_INPUT)
    assert f"VM(s) not in {toml}: serverb" in err.getvalue()
