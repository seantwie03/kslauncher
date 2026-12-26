"""Unit tests for typed config schema, strict validation, merging, and discovery."""

import os
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path

import pytest

from kslauncher.config import (
    ExistingSshKey,
    FleetName,
    GeneratedSshKey,
    GroupName,
    NetworkName,
    UserName,
    VmConfig,
    VmName,
    derive_fleet_name,
    discover_cwd_fleet_config,
    is_fleet_config_file,
    load_fleet_config,
    select_vms,
)
from kslauncher.errors import BadInputError, NotFoundError


def _make_files(base: Path) -> tuple[Path, Path]:
    iso = base / "rhel.iso"
    iso.write_bytes(b"iso")
    ks = base / "server.ks"
    ks.write_text("# kickstart\n", encoding="utf-8")
    return iso, ks


def test_file_matchers_and_fleet_name_derivation(tmp_path: Path) -> None:
    assert is_fleet_config_file(tmp_path / "kslauncher.toml")
    assert is_fleet_config_file(tmp_path / "lab1.kslauncher.toml")
    assert is_fleet_config_file(tmp_path / "lab2-kslauncher.toml")
    assert is_fleet_config_file(tmp_path / "lab3_kslauncher.toml")
    assert not is_fleet_config_file(tmp_path / "pyproject.toml")
    assert not is_fleet_config_file(tmp_path / "desktop25.ks")

    lab_dir = tmp_path / "rhel-lab"
    lab_dir.mkdir()
    assert derive_fleet_name(lab_dir / "kslauncher.toml") == FleetName("rhel-lab")
    assert derive_fleet_name(tmp_path / "lab1.kslauncher.toml") == FleetName("lab1")
    assert derive_fleet_name(tmp_path / "lab2-kslauncher.toml") == FleetName("lab2")
    assert derive_fleet_name(tmp_path / "lab3_kslauncher.toml") == FleetName("lab3")

    with pytest.raises(BadInputError, match="expected a"):
        derive_fleet_name(tmp_path / "pyproject.toml")
    with pytest.raises(BadInputError, match="expected a"):
        derive_fleet_name(tmp_path / "desktop25.ks")


def test_discover_cwd_fleet_config(tmp_path: Path) -> None:
    with pytest.raises(NotFoundError, match="no \\*kslauncher\\.toml"):
        discover_cwd_fleet_config(tmp_path)

    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    cfg1 = tmp_path / "kslauncher.toml"
    cfg1.write_text("", encoding="utf-8")
    assert discover_cwd_fleet_config(tmp_path) == Path(os.path.abspath(cfg1))

    (tmp_path / "lab2.kslauncher.toml").write_text("", encoding="utf-8")
    with pytest.raises(BadInputError, match="multiple fleet configs"):
        discover_cwd_fleet_config(tmp_path)


def test_minimal_loaded_vm_matches_dataclass_defaults(tmp_path: Path) -> None:
    iso, ks = _make_files(tmp_path)
    cfg = tmp_path / "kslauncher.toml"
    cfg.write_text(
        f"""\
[vms.minimal]
kickstart = "{ks.name}"
install_iso = "{iso.name}"
os_variant = "rhel10.0"
""",
        encoding="utf-8",
    )

    fleet = load_fleet_config(cfg)
    loaded = fleet.vms[VmName("minimal")]
    expected = VmConfig(
        name=VmName("minimal"),
        kickstart=Path(os.path.abspath(ks)),
        install_iso=Path(os.path.abspath(iso)),
        os_variant="rhel10.0",
    )
    assert loaded == expected


def test_load_full_rhel_lab_style_fleet(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "rhel-lab"
    fleet_dir.mkdir()
    iso, ks = _make_files(fleet_dir)
    extra_iso = fleet_dir / "tools.iso"
    extra_iso.write_bytes(b"tools")

    cfg = fleet_dir / "kslauncher.toml"
    cfg.write_text(
        f"""\
[defaults]
os_variant = "rhel10.0"
install_iso = "{iso.name}"
attach_install_iso = true
kickstart = "{ks.name}"
disk_bus = "sata"
nic_pci_slot = 8
ssh_users = ["student", "root"]
ssh_key = "generate"
ssh_config = true
vars = {{ env = "lab", system_type = "headless" }}

[network]
name = "lab-example-com"
domain = "lab.example.com"
cidr = "172.25.250.0/24"
dhcp_range = ["172.25.250.128", "172.25.250.254"]

[vms.workstation]
ip = "172.25.250.9"
vcpus = 2
ram = 6000
disks = [20]
isos = ["{extra_iso.name}"]
groups = ["graphical_workstations"]
vars = {{ system_type = "graphical" }}

[vms.servera]
ip = "172.25.250.10"
disks = [10, 5, 5, 5]
groups = ["headless_servers"]
virt_install_args = ["--graphics", "none"]
extra_args = ["inst.text", "console=ttyS0"]
""",
        encoding="utf-8",
    )

    fleet = load_fleet_config(cfg)
    assert fleet.name == FleetName("rhel-lab")
    assert fleet.source == Path(os.path.abspath(cfg))
    assert fleet.network is not None
    assert fleet.network.name == NetworkName("lab-example-com")
    assert fleet.network.cidr == IPv4Network("172.25.250.0/24")
    assert fleet.network.gateway == IPv4Address("172.25.250.1")
    assert fleet.network.domain == "lab.example.com"
    assert fleet.network.dhcp_range == (
        IPv4Address("172.25.250.128"),
        IPv4Address("172.25.250.254"),
    )

    ws = fleet.vms[VmName("workstation")]
    assert ws.kickstart == Path(os.path.abspath(ks))
    assert ws.install_iso == Path(os.path.abspath(iso))
    assert ws.attach_install_iso is True
    assert ws.isos == (Path(os.path.abspath(extra_iso)),)
    assert ws.vcpus == 2
    assert ws.ram == 6000
    assert ws.disks == (20,)
    assert ws.disk_bus == "sata"
    assert ws.storage_pool == "default"
    assert ws.boot == "bios"
    assert ws.network == NetworkName("lab-example-com")
    assert ws.nic_pci_slot == 8
    assert ws.ip == IPv4Address("172.25.250.9")
    assert ws.groups == (GroupName("graphical_workstations"),)
    assert ws.ssh_key == GeneratedSshKey()
    assert ws.ssh_users == (UserName("student"), UserName("root"))
    assert ws.ssh_config is True
    assert dict(ws.vars) == {"env": "lab", "system_type": "graphical"}

    servera = fleet.vms[VmName("servera")]
    assert servera.vcpus == 1
    assert servera.ram == 2048
    assert servera.disks == (10, 5, 5, 5)
    assert servera.virt_install_args == ("--graphics", "none")
    assert servera.extra_args == ("inst.text", "console=ttyS0")
    assert dict(servera.vars) == {"env": "lab", "system_type": "headless"}


def test_symlinks_are_not_dereferenced(tmp_path: Path) -> None:
    targets = tmp_path / "targets"
    targets.mkdir()
    real_iso = targets / "rhel.iso"
    real_iso.write_bytes(b"iso")
    real_ks = targets / "base-template"
    real_ks.write_text("# {{ vm.name }}\n", encoding="utf-8")
    real_priv = targets / "vault-secret"
    real_priv.write_text("PRIVATE", encoding="utf-8")

    fleet_dir = tmp_path / "my-fleet"
    fleet_dir.mkdir()
    ks_link = fleet_dir / "server.ks.j2"
    ks_link.symlink_to(real_ks)
    key_link = fleet_dir / "fleet_ed25519"
    key_link.symlink_to(real_priv)
    pub_beside_link = fleet_dir / "fleet_ed25519.pub"
    pub_beside_link.write_text("PUBLIC", encoding="utf-8")

    real_cfg = targets / "shared.kslauncher.toml"
    real_cfg.write_text(
        f"""\
[defaults]
install_iso = "{real_iso}"
kickstart = "server.ks.j2"
os_variant = "rhel10.0"
ssh_key = "fleet_ed25519"

[vms.node1]
""",
        encoding="utf-8",
    )
    cfg_link = fleet_dir / "kslauncher.toml"
    cfg_link.symlink_to(real_cfg)

    fleet = load_fleet_config(cfg_link)
    assert fleet.name == FleetName("my-fleet")
    assert fleet.source == Path(os.path.abspath(cfg_link))
    vm = fleet.vms[VmName("node1")]
    assert vm.kickstart == Path(os.path.abspath(ks_link))
    assert vm.kickstart.suffix == ".j2"
    assert vm.ssh_key == ExistingSshKey(
        private_key=Path(os.path.abspath(key_link)),
        public_key=Path(os.path.abspath(pub_beside_link)),
    )


def test_bad_defaults_are_caught_even_when_all_vms_override_them(tmp_path: Path) -> None:
    iso, ks = _make_files(tmp_path)
    cfg = tmp_path / "kslauncher.toml"
    cfg.write_text(
        f"""\
[defaults]
kickstart = "missing-default.ks"
install_iso = "{iso.name}"
os_variant = "rhel10.0"
ram = "lots"
disk_bus = "ide"
virt_install_args = ["--disk=/tmp/a"]

[vms.node1]
kickstart = "{ks.name}"
ram = 2048
disk_bus = "virtio"
virt_install_args = []
""",
        encoding="utf-8",
    )

    with pytest.raises(BadInputError) as exc_info:
        load_fleet_config(cfg)

    msg = str(exc_info.value)
    assert "[defaults] ram: must be an integer" in msg
    assert "[defaults] disk_bus: must be one of" in msg
    assert "[defaults] virt_install_args: '--disk=/tmp/a' (--disk) is managed by kslauncher" in msg
    assert "[defaults] kickstart: file not found" in msg


def test_missing_files_reported_alongside_other_vm_errors_and_deduplicated(tmp_path: Path) -> None:
    cfg = tmp_path / "kslauncher.toml"
    cfg.write_text(
        """\
[defaults]
kickstart = "missing.ks"
install_iso = "missing.iso"
os_variant = "rhel10.0"

[vms.node1]
ram = 1

[vms.node2]
ram = 2
""",
        encoding="utf-8",
    )

    with pytest.raises(BadInputError) as exc_info:
        load_fleet_config(cfg)

    msg = str(exc_info.value)
    assert "[vms.node1] ram: must be >= 256" in msg
    assert "[vms.node2] ram: must be >= 256" in msg
    assert msg.count("[defaults] kickstart: file not found") == 1
    assert msg.count("[defaults] install_iso: file not found") == 1


def test_defaults_merging_existing_ssh_key_and_relative_paths(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir()
    iso, ks = _make_files(fleet_dir)
    key_file = fleet_dir / "my.key"
    key_file.write_text("PRIVATE", encoding="utf-8")
    pub_file = fleet_dir / "my.key.pub"
    pub_file.write_text("PUBLIC", encoding="utf-8")

    cfg = fleet_dir / "kslauncher.toml"
    cfg.write_text(
        f"""\
fleet = "custom_fleet"

[defaults]
install_iso = "{iso.name}"
kickstart = "{ks.name}"
os_variant = "rhel10.0"
ram = 4096
groups = ["from_fleet"]
ssh_key = "my.key"
vars = {{ a = 1, b = 2 }}

[vms.web1]
vars = {{ b = 20, c = 30 }}

[vms.web2]
groups = ["override_only"]
disks = [15, 10]
""",
        encoding="utf-8",
    )

    fleet = load_fleet_config(cfg)
    assert fleet.name == FleetName("custom_fleet")
    assert fleet.network is None

    web1 = fleet.vms[VmName("web1")]
    assert web1.install_iso == Path(os.path.abspath(iso))
    assert web1.kickstart == Path(os.path.abspath(ks))
    assert web1.ram == 4096
    assert web1.disks == (20,)
    assert web1.disk_bus == "virtio"
    assert web1.network == NetworkName("default")
    assert web1.groups == (GroupName("from_fleet"),)
    assert web1.ssh_key == ExistingSshKey(
        private_key=Path(os.path.abspath(key_file)),
        public_key=Path(os.path.abspath(pub_file)),
    )
    assert dict(web1.vars) == {"a": 1, "b": 20, "c": 30}

    web2 = fleet.vms[VmName("web2")]
    # Lists replace rather than append across merge layers.
    assert web2.groups == (GroupName("override_only"),)
    assert web2.disks == (15, 10)


def test_non_kslauncher_file_is_rejected(tmp_path: Path) -> None:
    ks = tmp_path / "desktop25.ks"
    ks.write_text("# ks\n", encoding="utf-8")
    with pytest.raises(BadInputError, match="expected a \\*kslauncher\\.toml"):
        load_fleet_config(ks)


def test_strict_validation_catches_schema_and_value_errors(tmp_path: Path) -> None:
    cfg = tmp_path / "kslauncher.toml"
    cfg.write_text(
        """\
extra_top = true

[defaults]
ip = "192.168.122.10"
unknown_default = 1
vcpus = true
ram = 128
disks = []
disk_bus = "ide"
boot = "coreboot"
nic_pci_slot = 31
virt_install_args = ["-nevil", "-f", "a", "-c", "b", "-b", "br0", "--file=x", "--bridge=br0", "--nonetworks", "--transient", "--unattended", "--nam=foo", "--netw", "x", "--mem=512", "--cdrom", "a.iso", "--import", "--nodisks", "--print-xml", "--dry-run", "--vcpu=2", "--autoconsole", "text", "--reboot", "--disk=/tmp/a"]
vars = { vm = "bad", fleet = "bad" }

[network]
name = "bad net"
cidr = "172.25.250.1/24"
gateway = "172.25.251.1"
dhcp_range = ["172.25.250.200", "172.25.250.100"]
extra_net = 1

[vms.Bad_Name]
os_variant = "rhel10.0"

[vms.10]
os_variant = "rhel10.0"

[vms.node1]
ip = "not-an-ip"
ssh_config = true
ssh_users = "not-a-list"
groups = ["good", "bad group", "good", "all", "ungrouped"]

[vms.node2]
ip = "172.25.250.20"
ssh_users = ["student", "bad\\nHost *", "student"]
""",
        encoding="utf-8",
    )

    with pytest.raises(BadInputError) as exc_info:
        load_fleet_config(cfg, check_paths=False)

    msg = str(exc_info.value)
    assert "extra_top: unknown top-level key" in msg
    assert "[defaults] ip: only allowed under [vms.<name>]" in msg
    assert "[defaults] unknown_default: unknown key" in msg
    assert "[defaults] vcpus: must be an integer" in msg
    assert "[defaults] ram: must be >= 256" in msg
    assert msg.count("[defaults] ram: must be >= 256") == 1
    assert "[defaults] disks: must be a non-empty list" in msg
    assert "[defaults] disk_bus: must be one of" in msg
    assert "[defaults] boot: must be one of bios, uefi" in msg
    assert "[defaults] nic_pci_slot: must be <= 30" in msg
    assert "'-nevil' (-n) is managed by kslauncher" in msg
    assert "'-f' (-f) is managed by kslauncher" in msg
    assert "'-c' (-c) is managed by kslauncher" in msg
    assert "'-b' (-b) is managed by kslauncher" in msg
    assert "'--file=x' (--file) is managed by kslauncher" in msg
    assert "'--bridge=br0' (--bridge) is managed by kslauncher" in msg
    assert "'--nonetworks' (--nonetworks) is managed by kslauncher" in msg
    assert "'--transient' (--transient) is managed by kslauncher" in msg
    assert "'--unattended' (--unattended) is managed by kslauncher" in msg
    assert "'--nam=foo' (--name) is managed by kslauncher" in msg
    assert "'--netw' (--network) is managed by kslauncher" in msg
    assert "'--mem=512' (--memory) is managed by kslauncher" in msg
    assert "'--cdrom' (--cdrom) is managed by kslauncher" in msg
    assert "'--import' (--import) is managed by kslauncher" in msg
    assert "'--nodisks' (--nodisks) is managed by kslauncher" in msg
    assert "'--print-xml' (--print-xml) is managed by kslauncher" in msg
    assert "'--dry-run' (--dry-run) is managed by kslauncher" in msg
    assert "'--vcpu=2' (--vcpu) is managed by kslauncher" in msg
    assert "'--autoconsole' (--autoconsole) is managed by kslauncher" in msg
    assert "'--reboot' (--reboot) is managed by kslauncher" in msg
    assert "'--disk=/tmp/a' (--disk) is managed by kslauncher" in msg
    assert "[defaults] vars.vm: reserved template variable name" in msg
    assert "[defaults] vars.fleet: reserved template variable name" in msg
    assert "[network] extra_net: unknown key" in msg
    assert "[network] cidr: invalid IPv4 CIDR" in msg
    assert "[vms.Bad_Name]: VM name must be a lowercase hostname label" in msg
    assert (
        "[vms.10]: VM name must be a lowercase hostname label containing at least one letter" in msg
    )
    assert "[vms.node1] ip: invalid IPv4 address" in msg
    assert "[vms.node1] ssh_users: must be a list of strings" in msg
    assert "[vms.node1] ssh_config: requires non-empty ssh_users" not in msg
    assert "[vms.node1] ssh_config: requires a static ip" in msg
    assert "[vms.node1] groups[1]: must be a valid Ansible group name" in msg
    assert "[vms.node1] groups[2]: duplicate value 'good'" in msg
    assert "[vms.node1] groups[3]: 'all' is a reserved name" in msg
    assert "[vms.node1] groups[4]: 'ungrouped' is a reserved name" in msg
    assert "[vms.node2] ssh_users[1]: must be a valid SSH username" in msg
    assert "[vms.node2] ssh_users[2]: duplicate value 'student'" in msg


def test_malformed_utf8_and_bad_paths_raise_bad_input(tmp_path: Path) -> None:
    bad_utf8 = tmp_path / "bad.kslauncher.toml"
    bad_utf8.write_bytes(b"\xff\xfeinvalid")
    with pytest.raises(BadInputError, match="not valid UTF-8"):
        load_fleet_config(bad_utf8)

    bad_paths = tmp_path / "paths.kslauncher.toml"
    bad_paths.write_text(
        """\
[vms.node1]
kickstart = "a\\u0000b.ks"
install_iso = "~definitely_no_such_user_kslauncher_xyz/rhel.iso"
os_variant = "rhel10.0"
""",
        encoding="utf-8",
    )
    with pytest.raises(BadInputError) as exc_info:
        load_fleet_config(bad_paths, check_paths=False)
    msg = str(exc_info.value)
    assert "must not contain NUL bytes" in msg
    assert "cannot expand path" in msg


def test_network_gateway_and_dhcp_bounds_checked(tmp_path: Path) -> None:
    iso, ks = _make_files(tmp_path)
    cfg = tmp_path / "kslauncher.toml"
    cfg.write_text(
        f"""\
[defaults]
kickstart = "{ks}"
install_iso = "{iso}"
os_variant = "rhel10.0"

[network]
name = "lab"
cidr = "172.25.250.0/24"
gateway = "172.25.250.10"
dhcp_range = ["172.25.250.5", "172.25.250.255"]

[vms.node1]
""",
        encoding="utf-8",
    )

    with pytest.raises(BadInputError) as exc_info:
        load_fleet_config(cfg)
    msg = str(exc_info.value)
    assert "cannot be the network or broadcast address" in msg
    assert "must not include gateway 172.25.250.10" in msg


def test_duplicate_static_ips_are_allowed(tmp_path: Path) -> None:
    iso, ks = _make_files(tmp_path)
    cfg = tmp_path / "kslauncher.toml"
    cfg.write_text(
        f"""\
[defaults]
kickstart = "{ks}"
install_iso = "{iso}"
os_variant = "rhel10.0"

[vms.node1]
ip = "172.25.250.10"

[vms.node2]
ip = "172.25.250.10"
""",
        encoding="utf-8",
    )
    fleet = load_fleet_config(cfg)
    assert fleet.vms[VmName("node1")].ip == IPv4Address("172.25.250.10")
    assert fleet.vms[VmName("node2")].ip == IPv4Address("172.25.250.10")


def test_missing_referenced_files_fail_validation(tmp_path: Path) -> None:
    cfg = tmp_path / "kslauncher.toml"
    cfg.write_text(
        """\
[defaults]
kickstart = "missing.ks"
install_iso = "missing.iso"
os_variant = "rhel10.0"
isos = ["extra-missing.iso"]
ssh_key = "id_missing"

[vms.node1]
""",
        encoding="utf-8",
    )
    with pytest.raises(BadInputError) as exc_info:
        load_fleet_config(cfg)
    msg = str(exc_info.value)
    assert "kickstart: file not found" in msg
    assert "install_iso: file not found" in msg
    assert "isos[0]: file not found" in msg
    assert "ssh_key: file not found" in msg
    assert "ssh_key (.pub): file not found" in msg


def test_select_vms_filters_and_errors_on_unknown(tmp_path: Path) -> None:
    iso, ks = _make_files(tmp_path)
    cfg = tmp_path / "kslauncher.toml"
    cfg.write_text(
        f"""\
[defaults]
kickstart = "{ks}"
install_iso = "{iso}"
os_variant = "rhel10.0"

[vms.a]
[vms.b]
""",
        encoding="utf-8",
    )
    fleet = load_fleet_config(cfg)
    assert [vm.name for vm in select_vms(fleet, [])] == [VmName("a"), VmName("b")]
    assert [vm.name for vm in select_vms(fleet, ["b", "b"])] == [VmName("b")]

    with pytest.raises(NotFoundError, match="VM\\(s\\) not in fleet"):
        select_vms(fleet, ["c"])
