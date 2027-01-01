"""Unit tests for Kickstart rendering (Jinja2 StrictUndefined) and staging."""

import stat
from pathlib import Path

import pytest
from pykickstart.parser import KickstartParser
from pykickstart.version import RHEL10, makeVersion

from kslauncher.config import VmName, load_fleet_config
from kslauncher.errors import BadInputError
from kslauncher.kickstart import (
    PLACEHOLDER_PUBLIC_KEY,
    kickstart_cache_dir,
    remove_staged_kickstarts,
    render_kickstart,
    stage_kickstart,
)


def _setup_fleet(tmp_path: Path, ks_name: str, ks_body: str, extra_toml: str = "") -> Path:
    iso = tmp_path / "rhel.iso"
    iso.write_bytes(b"iso")
    ks = tmp_path / ks_name
    ks.write_text(ks_body, encoding="utf-8")
    cfg = tmp_path / "kslauncher.toml"
    cfg.write_text(
        f"""\
[defaults]
install_iso = "{iso.name}"
kickstart = "{ks_name}"
os_variant = "rhel10.0"
{extra_toml}
[network]
name = "lab-net"
domain = "lab.example.com"
cidr = "172.25.250.0/24"

[vms.servera]
ip = "172.25.250.10"
vars = {{ role = "web" }}
""",
        encoding="utf-8",
    )
    return cfg


def test_plain_kickstart_bypasses_jinja2(tmp_path: Path) -> None:
    cfg = _setup_fleet(tmp_path, "plain.ks", "echo {{ literal_braces }}\n")
    fleet = load_fleet_config(cfg)
    vm = fleet.vms[VmName("servera")]
    rendered = render_kickstart(fleet, vm)
    assert rendered.text == "echo {{ literal_braces }}\n"
    assert rendered.used_placeholder_key is False


def test_jinja2_template_renders_vm_fleet_and_user_vars(tmp_path: Path) -> None:
    priv = tmp_path / "id_ed25519"
    priv.write_text("PRIV-KEY\n", encoding="utf-8")
    pub = tmp_path / "id_ed25519.pub"
    pub.write_text("PUB-KEY\n", encoding="utf-8")

    cfg = _setup_fleet(
        tmp_path,
        "server.ks.j2",
        "host={{ vm.name }}.{{ fleet.domain }} ip={{ vm.ip }} gw={{ fleet.gateway }} "
        "role={{ role }} pub={{ vm.ssh_public_key }} priv={{ vm.ssh_private_key }}\n",
        extra_toml='ssh_key = "id_ed25519"\n',
    )
    fleet = load_fleet_config(cfg)
    vm = fleet.vms[VmName("servera")]
    rendered = render_kickstart(fleet, vm)
    assert rendered.text == (
        "host=servera.lab.example.com ip=172.25.250.10 gw=172.25.250.1 "
        "role=web pub=PUB-KEY priv=PRIV-KEY\n"
    )
    assert rendered.used_placeholder_key is False


def test_unset_ssh_key_fails_strict_undefined(tmp_path: Path) -> None:
    cfg = _setup_fleet(tmp_path, "server.ks.j2", "pub={{ vm.ssh_public_key }}\n")
    fleet = load_fleet_config(cfg)
    vm = fleet.vms[VmName("servera")]
    with pytest.raises(BadInputError, match="failed to render kickstart"):
        render_kickstart(fleet, vm, allow_placeholders=True)


def test_unset_optional_vm_and_fleet_fields_and_template_runtime_errors(tmp_path: Path) -> None:
    iso = tmp_path / "rhel.iso"
    iso.write_bytes(b"iso")
    ks = tmp_path / "dhcp.ks.j2"
    ks.write_text("--ip={{ vm.ip }}\n", encoding="utf-8")
    cfg = tmp_path / "kslauncher.toml"
    cfg.write_text(
        f"""\
[vms.dhcpnode]
install_iso = "{iso.name}"
kickstart = "{ks.name}"
os_variant = "rhel10.0"
""",
        encoding="utf-8",
    )
    fleet = load_fleet_config(cfg)
    vm = fleet.vms[VmName("dhcpnode")]
    with pytest.raises(BadInputError, match="failed to render kickstart"):
        render_kickstart(fleet, vm)

    ks.write_text('{% include "other.j2" %}\n', encoding="utf-8")
    with pytest.raises(BadInputError, match="failed to render kickstart"):
        render_kickstart(fleet, vm)

    ks.write_text("{{ 1 / 0 }}\n", encoding="utf-8")
    with pytest.raises(BadInputError, match="failed to render kickstart"):
        render_kickstart(fleet, vm)


def test_generated_key_uses_placeholder_when_allowed_and_real_when_present(tmp_path: Path) -> None:
    cfg = _setup_fleet(
        tmp_path,
        "server.ks.j2",
        "pub={{ vm.ssh_public_key }}\n",
        extra_toml='ssh_key = "generate"\n',
    )
    fleet = load_fleet_config(cfg)
    vm = fleet.vms[VmName("servera")]
    gen_key = tmp_path / "keys" / "id_ed25519"

    dry = render_kickstart(fleet, vm, generated_key_path=gen_key, allow_placeholders=True)
    assert dry.used_placeholder_key is True
    assert PLACEHOLDER_PUBLIC_KEY in dry.text

    with pytest.raises(BadInputError, match="generated SSH key does not exist"):
        render_kickstart(fleet, vm, generated_key_path=gen_key, allow_placeholders=False)

    gen_key.parent.mkdir()
    gen_key.write_text("REAL-PRIV\n", encoding="utf-8")
    gen_key.with_name("id_ed25519.pub").write_text("REAL-PUB\n", encoding="utf-8")

    real = render_kickstart(fleet, vm, generated_key_path=gen_key, allow_placeholders=True)
    assert real.used_placeholder_key is False
    assert real.text == "pub=REAL-PUB\n"


@pytest.mark.parametrize("ks_name", ["plain.ks", "server.ks.j2"])
def test_ssh_sections_are_appended_with_key_and_users(tmp_path: Path, ks_name: str) -> None:
    (tmp_path / "id_ed25519").write_text("PRIV-KEY\n", encoding="utf-8")
    (tmp_path / "id_ed25519.pub").write_text("ssh-ed25519 AAAA it's me\n", encoding="utf-8")
    body = "%packages\n@core\n%end\n%post\nuseradd late\n%end"
    cfg = _setup_fleet(
        tmp_path,
        ks_name,
        body,
        extra_toml='ssh_key = "id_ed25519"\nssh_users = ["student", "root"]\n',
    )
    fleet = load_fleet_config(cfg)
    text = render_kickstart(fleet, fleet.vms[VmName("servera")]).text
    assert text.startswith(f"{body}\n")
    assert "for user in student root; do" in text

    handler = makeVersion(RHEL10)
    KickstartParser(handler).readKickstartFromString(text)
    assert "qemu-guest-agent" in handler.packages.packageList
    # The user's own %post runs first, so that the users it creates get the key too.
    assert "useradd late" in handler.scripts[0].script
    script = handler.scripts[-1].script
    assert "public_key='ssh-ed25519 AAAA it'\"'\"'s me'" in script
    assert "virt_qemu_ga_manage_ssh" in script
    # Running an SSH server is left to the user's visible Kickstart.
    assert "sshd" not in text


@pytest.mark.parametrize("extra_toml", ['ssh_key = "generate"\n', 'ssh_users = ["root"]\n'])
def test_ssh_sections_need_both_settings(tmp_path: Path, extra_toml: str) -> None:
    cfg = _setup_fleet(tmp_path, "plain.ks", "reboot\n", extra_toml=extra_toml)
    fleet = load_fleet_config(cfg)
    rendered = render_kickstart(fleet, fleet.vms[VmName("servera")], allow_placeholders=True)
    assert rendered.text == "reboot\n"


def test_stage_and_remove_kickstarts_enforces_0700_and_0600(tmp_path: Path) -> None:
    cfg = _setup_fleet(tmp_path, "plain.ks", "reboot\n")
    fleet = load_fleet_config(cfg)
    vm = fleet.vms[VmName("servera")]
    rendered = render_kickstart(fleet, vm)
    cache_dir = kickstart_cache_dir(fleet.name, env={"XDG_CACHE_HOME": str(tmp_path / "cache")})

    staged = stage_kickstart(fleet, vm, rendered=rendered, cache_dir=cache_dir)
    assert staged.is_file()
    assert stat.S_IMODE(cache_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(staged.stat().st_mode) == 0o600
    assert staged.read_text(encoding="utf-8") == "reboot\n"

    removed = remove_staged_kickstarts(fleet.name, (vm.name,), cache_dir=cache_dir)
    assert removed == (staged,)
    assert not staged.exists()
    assert not cache_dir.exists()
