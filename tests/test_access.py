"""Unit tests for SSH key generation, SSH config rendering, known_hosts, and cleanup."""

import os
import stat
from ipaddress import IPv4Address
from pathlib import Path

from kslauncher.access import (
    INCLUDE_LINE,
    AccessPaths,
    SshHostEntry,
    cleanup_fleet_access,
    ensure_generated_ssh_key,
    ensure_ssh_include,
    remove_known_hosts_entries,
    sync_fleet_ssh_config,
)
from kslauncher.config import FleetName, UserName, VmName
from kslauncher.process import Result
from tests.fakes import FakeRunner


def _paths(tmp_path: Path) -> AccessPaths:
    return AccessPaths(home=tmp_path / "home", data_dir=tmp_path / "data")


def test_ensure_generated_ssh_key_runs_keygen_once(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    fleet = FleetName("rhel-lab")

    def fake_keygen(argv: list[str], _stdin: str | None) -> Result:
        key_path = Path(argv[argv.index("-f") + 1])
        key_path.write_text("PRIV", encoding="utf-8")
        key_path.with_name(f"{key_path.name}.pub").write_text("PUB", encoding="utf-8")
        return Result(returncode=0, stdout="", stderr="")

    runner = FakeRunner(fake_keygen)
    key = ensure_generated_ssh_key(runner, fleet, paths=paths)
    assert key == paths.generated_key_path(fleet)
    assert stat.S_IMODE(paths.key_dir(fleet).stat().st_mode) == 0o700
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    assert len(runner.calls) == 1

    # Calling again reuses the existing keypair without invoking ssh-keygen.
    assert ensure_generated_ssh_key(runner, fleet, paths=paths) == key
    assert len(runner.calls) == 1


def test_ensure_ssh_include_is_idempotent_and_preserves_existing_config(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    ssh_dir = paths.ssh_dir()
    ssh_dir.mkdir(parents=True)
    ssh_cfg = paths.ssh_config_file()
    ssh_cfg.write_text("Host existing\n    User alice\n", encoding="utf-8")

    ensure_ssh_include(paths=paths)
    first = ssh_cfg.read_text(encoding="utf-8")
    assert first.startswith(f"{INCLUDE_LINE}\n\nHost existing")
    assert stat.S_IMODE(paths.ssh_config_d().stat().st_mode) == 0o700
    assert stat.S_IMODE(ssh_cfg.stat().st_mode) == 0o600

    ensure_ssh_include(paths=paths)
    assert ssh_cfg.read_text(encoding="utf-8") == first


def test_sync_ssh_config_and_cleanup_partial_then_full(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    fleet = FleetName("rhel-lab")
    gen_key = paths.generated_key_path(fleet)
    gen_key.parent.mkdir(parents=True)
    gen_key.write_text("PRIV", encoding="utf-8")
    paths.generated_pub_path(fleet).write_text("PUB", encoding="utf-8")

    entry_a = SshHostEntry(
        name=VmName("servera"),
        ip=IPv4Address("172.25.250.10"),
        ssh_users=(UserName("student"), UserName("root")),
        ssh_key=gen_key,
        ssh_config=True,
    )
    entry_b = SshHostEntry(
        name=VmName("serverb"),
        ip=IPv4Address("172.25.250.11"),
        ssh_users=(UserName("student"),),
        ssh_key=gen_key,
        ssh_config=True,
    )

    conf = sync_fleet_ssh_config(fleet, [entry_a, entry_b], paths=paths)
    assert conf == paths.fleet_ssh_config(fleet)
    text = conf.read_text(encoding="utf-8")
    assert "Host servera\n    Hostname 172.25.250.10\n    User student" in text
    assert "Host servera-root\n    Hostname 172.25.250.10\n    User root" in text
    assert "Host serverb\n    Hostname 172.25.250.11\n    User student" in text
    assert "IdentitiesOnly yes" in text
    assert "StrictHostKeyChecking accept-new" in text
    assert f"UserKnownHostsFile {paths.known_hosts_path(fleet)}" in text

    # An up-to-date file is not rewritten.
    os.utime(conf, (0, 0))
    sync_fleet_ssh_config(fleet, [entry_a, entry_b], paths=paths)
    assert conf.stat().st_mtime == 0

    known_hosts = paths.known_hosts_path(fleet)
    known_hosts.parent.mkdir(parents=True, exist_ok=True)
    known_hosts.write_text(
        "172.25.250.10 ssh-ed25519 AAAA1\n172.25.250.11 ssh-ed25519 AAAA2\n",
        encoding="utf-8",
    )

    def fake_keygen_rm(argv: list[str], _stdin: str | None) -> Result:
        if argv[:2] == ["ssh-keygen", "-R"]:
            target = argv[2]
            kh = Path(argv[argv.index("-f") + 1])
            kh.with_name(f"{kh.name}.old").write_text("backup", encoding="utf-8")
            lines = [
                line
                for line in kh.read_text(encoding="utf-8").splitlines(True)
                if not line.startswith(f"{target} ")
            ]
            kh.write_text("".join(lines), encoding="utf-8")
        return Result(returncode=0, stdout="", stderr="")

    runner = FakeRunner(fake_keygen_rm)

    # Partial cleanup removes servera via ssh-keygen -R and rewrites ssh config with serverb.
    cleanup_fleet_access(
        runner,
        fleet,
        removed_targets=["servera", "172.25.250.10"],
        remaining_entries=[entry_b],
        paths=paths,
    )
    assert "172.25.250.10" not in known_hosts.read_text(encoding="utf-8")
    assert "172.25.250.11" in known_hosts.read_text(encoding="utf-8")
    assert not known_hosts.with_name(f"{known_hosts.name}.old").exists()
    assert "Host servera" not in conf.read_text(encoding="utf-8")
    assert "Host serverb" in conf.read_text(encoding="utf-8")
    assert gen_key.exists()

    # Full cleanup deletes fleet ssh config, known_hosts, and generated keys, keeping ~/.ssh/config.
    cleanup_fleet_access(
        runner,
        fleet,
        removed_targets=["serverb", "172.25.250.11"],
        remaining_entries=[],
        paths=paths,
    )
    assert not conf.exists()
    assert not known_hosts.exists()
    assert not gen_key.exists()
    assert paths.ssh_config_file().exists()


def test_sync_ssh_config_removes_file_when_disabled(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    fleet = FleetName("lab")
    conf = paths.fleet_ssh_config(fleet)
    conf.parent.mkdir(parents=True)
    conf.write_text("old", encoding="utf-8")
    assert sync_fleet_ssh_config(fleet, [], paths=paths) is None
    assert not conf.exists()


def test_remove_known_hosts_handles_missing_file(tmp_path: Path) -> None:
    assert remove_known_hosts_entries(FakeRunner(), tmp_path / "missing", ["1.2.3.4"]) is False
