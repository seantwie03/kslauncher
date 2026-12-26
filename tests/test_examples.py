"""Validation tests for checked-in examples/rhel-lab/ using pykickstart."""

from pathlib import Path

from pykickstart.parser import KickstartParser
from pykickstart.version import RHEL10, makeVersion

from kslauncher.config import FleetName, NetworkName, load_fleet_config
from kslauncher.kickstart import render_kickstart

REPO_ROOT = Path(__file__).resolve().parent.parent
RHEL_LAB_TOML = REPO_ROOT / "examples" / "rhel-lab" / "kslauncher.toml"


def test_rhel_lab_example_renders_and_parses_with_pykickstart() -> None:
    fleet = load_fleet_config(RHEL_LAB_TOML, check_paths=False)
    assert fleet.name == FleetName("rhel-lab")
    assert fleet.network is not None
    assert fleet.network.name == NetworkName("lab-example-com")
    assert set(fleet.vms) == {"workstation", "servera", "serverb", "serverc"}

    for vm_name, vm in fleet.vms.items():
        rendered = render_kickstart(fleet, vm, allow_placeholders=True)
        assert rendered.used_placeholder_key is True
        assert f"--hostname={vm_name}.lab.example.com" in rendered.text
        assert f"--ip={vm.ip}" in rendered.text
        assert "LABEL=RHEL-10-0-BaseOS-x86_64 /mnt/dvd" in rendered.text
        assert "/root/.ssh/id_ed25519" in rendered.text
        assert "/home/student/.ssh/id_ed25519" in rendered.text
        assert "restorecon -RF /root/.ssh /home/student/.ssh" in rendered.text

        if vm_name == "workstation":
            assert "@^graphical-server-environment" in rendered.text
        else:
            assert "@^minimal-environment" in rendered.text

        handler = makeVersion(RHEL10)
        parser = KickstartParser(handler)
        parser.readKickstartFromString(rendered.text)
