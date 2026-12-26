"""End-to-end CLI unit tests using FakeRunner, FakeClock, and injectable CliRuntime."""

import io
import json
from ipaddress import IPv4Address
from pathlib import Path

from kslauncher.access import AccessPaths
from kslauncher.cli import CliRuntime, main
from kslauncher.config import FleetName, GroupName, NetworkName, UserName
from kslauncher.errors import ExitCode
from kslauncher.libvirt import PortProbe, VmMetadata, build_vm_metadata_xml
from kslauncher.preflight import HostEnv
from kslauncher.process import Result
from tests.fakes import FakeClock, FakeRunner


class FakeLibvirtState:
    """In-memory stand-in for virsh/virt-install/ssh-keygen across CLI workflows."""

    def __init__(self) -> None:
        self.domains: dict[str, str] = {}
        self.domain_disks: dict[str, list[tuple[str, str]]] = {}
        self.domain_cdroms: dict[str, list[str]] = {}
        self.states: dict[str, str] = {}
        self.metadata: dict[str, str] = {}
        self.networks: dict[str, str] = {}
        self.snapshots: dict[str, dict[str, str]] = {}
        self.vol_backings: dict[str, str] = {}
        self.disk_formats: dict[str, str] = {}
        self.known_volumes: set[str] = {"/isos/rhel.iso"}
        self.deleted_volumes: list[str] = []
        self.refreshed_pools: list[str] = []
        self.domstate_countdown: dict[str, int] = {}
        self.known_os_variants: set[str] = {"rhel10.0"}
        self.fail_vol_delete: set[str] = set()
        self.fail_metadata_set: set[str] = set()
        self.fail_dumpxml: set[str] = set()
        self.fail_vol_dumpxml: set[str] = set()
        self.qemu_img_chains: dict[str, list[dict[str, str]]] = {}
        self.clock: FakeClock | None = None

    def _render_backing_xml(self, path: str) -> str:
        backing = self.vol_backings.get(path)
        if backing is None:
            return ""
        inner = self._render_backing_xml(backing)
        return f"<backingStore type='file'><source file='{backing}'/>{inner}</backingStore>"

    def _render_domain_xml(self, name: str) -> str:
        if name not in self.domain_disks and name in self.domains:
            return self.domains[name]
        is_running = self.states.get(name, "shut off") != "shut off"
        parts = [f"<domain><name>{name}</name><devices>"]
        for dev, disk_path in self.domain_disks.get(name, []):
            backing_xml = self._render_backing_xml(disk_path) if is_running else ""
            fmt = self.disk_formats.get(disk_path, "qcow2")
            parts.append(
                f"<disk type='file' device='disk'>"
                f"<driver name='qemu' type='{fmt}'/>"
                f"<source file='{disk_path}'/>"
                f"{backing_xml}"
                f"<target dev='{dev}' bus='sata'/>"
                f"</disk>"
            )
        for idx, cdrom_path in enumerate(self.domain_cdroms.get(name, [])):
            parts.append(
                f"<disk type='file' device='cdrom'>"
                f"<driver name='qemu' type='raw'/>"
                f"<source file='{cdrom_path}'/>"
                f"<target dev='sr{idx}' bus='sata'/>"
                f"<readonly/>"
                f"</disk>"
            )
        parts.append("<interface type='network'><source network='lab-net'/></interface>")
        parts.append("<graphics type='spice'/>")
        parts.append("</devices></domain>")
        return "".join(parts)

    def runner(self) -> FakeRunner:
        return FakeRunner(self._respond)

    def _respond(self, argv: list[str], _stdin: str | None) -> Result:
        prog = argv[0]
        if prog == "osinfo-query":
            variant = argv[-1].removeprefix("short-id=")
            if variant in self.known_os_variants:
                return Result(returncode=0, stdout=f"Short ID\n--------\n{variant}\n", stderr="")
            return Result(returncode=1, stdout="Short ID\n--------\n", stderr="")

        if prog == "ssh-keygen":
            if "-R" in argv:
                target = argv[argv.index("-R") + 1]
                kh = Path(argv[argv.index("-f") + 1])
                if kh.is_file():
                    lines = [
                        line
                        for line in kh.read_text(encoding="utf-8").splitlines(True)
                        if not line.startswith(f"{target} ")
                    ]
                    kh.write_text("".join(lines), encoding="utf-8")
                return Result(returncode=0, stdout="", stderr="")
            key_path = Path(argv[argv.index("-f") + 1])
            key_path.write_text("FAKE-PRIV\n", encoding="utf-8")
            key_path.with_name(f"{key_path.name}.pub").write_text("FAKE-PUB\n", encoding="utf-8")
            return Result(returncode=0, stdout="", stderr="")

        if prog == "virt-install":
            name = argv[argv.index("--name") + 1]
            disk_path = f"/var/lib/libvirt/images/{name}.qcow2"
            self.domain_disks[name] = [("sda", disk_path)]
            self.domain_cdroms[name] = ["/isos/rhel.iso"]
            self.known_volumes.add(disk_path)
            self.states[name] = "running"
            self.domains[name] = self._render_domain_xml(name)
            self.domstate_countdown[name] = 2
            return Result(returncode=0, stdout="Starting install...\n", stderr="")

        if prog == "systemctl":
            return Result(returncode=0, stdout="active\n", stderr="")

        if prog == "virt-viewer":
            return Result(returncode=0, stdout="", stderr="")

        if prog == "qemu-img":
            entries = self.qemu_img_chains.get(argv[-1])
            if entries is None:
                return Result(returncode=1, stdout="", stderr="Could not open image")
            return Result(returncode=0, stdout=json.dumps(entries), stderr="")

        if prog == "virsh":
            return self._virsh(argv)

        return Result(returncode=0, stdout="", stderr="")

    def _virsh(self, argv: list[str]) -> Result:
        # Strip --connect qemu:///system
        args = argv[3:] if len(argv) >= 3 and argv[1] == "--connect" else argv[1:]
        sub = args[0]

        if sub == "uri":
            return Result(returncode=0, stdout="qemu:///system\n", stderr="")
        if sub == "pool-info":
            return Result(returncode=0, stdout="Name: default\nState: running\n", stderr="")
        if sub == "pool-list":
            return Result(returncode=0, stdout="default\n", stderr="")
        if sub == "list":
            return Result(returncode=0, stdout="\n".join(self.domains) + "\n", stderr="")
        if sub == "dominfo":
            name = args[1]
            return Result(returncode=0 if name in self.domains else 1, stdout="", stderr="")
        if sub == "domstate":
            name = args[1]
            if name in self.domstate_countdown:
                self.domstate_countdown[name] -= 1
                if self.domstate_countdown[name] <= 0:
                    self.states[name] = "shut off"
            return Result(returncode=0, stdout=self.states.get(name, "shut off") + "\n", stderr="")
        if sub == "dumpxml":
            name = args[1]
            if name in self.fail_dumpxml:
                return Result(
                    returncode=1, stdout="", stderr="permission denied reading domain XML"
                )
            if name not in self.domains:
                return Result(returncode=1, stdout="", stderr="domain not found")
            return Result(returncode=0, stdout=self._render_domain_xml(name), stderr="")
        if sub == "metadata":
            name = args[1]
            if "--set" in args:
                if name in self.fail_metadata_set:
                    return Result(returncode=1, stdout="", stderr="metadata write failed")
                payload = args[args.index("--set") + 1]
                self.metadata[name] = payload
                return Result(returncode=0, stdout="", stderr="")
            if name in self.metadata:
                return Result(returncode=0, stdout=self.metadata[name], stderr="")
            return Result(returncode=1, stdout="", stderr="no metadata")
        if sub == "net-dumpxml":
            net = args[1]
            if net in self.networks:
                return Result(returncode=0, stdout=self.networks[net], stderr="")
            return Result(returncode=1, stdout="", stderr="network not found")
        if sub == "net-define":
            xml_text = Path(args[1]).read_text(encoding="utf-8")
            start = xml_text.index("<name>") + 6
            end = xml_text.index("</name>")
            self.networks[xml_text[start:end]] = xml_text
            return Result(returncode=0, stdout="", stderr="")
        if sub == "net-info":
            return Result(returncode=0, stdout="Active: yes\nAutostart: yes\n", stderr="")
        if sub in {"net-start", "net-autostart", "net-update"}:
            return Result(returncode=0, stdout="", stderr="")
        if sub == "net-destroy":
            return Result(returncode=0, stdout="", stderr="")
        if sub == "net-undefine":
            self.networks.pop(args[1], None)
            return Result(returncode=0, stdout="", stderr="")
        if sub == "snapshot-list":
            snaps = self.snapshots.get(args[1], {})
            return Result(returncode=0, stdout="\n".join(snaps) + "\n", stderr="")
        if sub == "snapshot-dumpxml":
            xml = self.snapshots.get(args[1], {}).get(args[2], "")
            return Result(returncode=0 if xml else 1, stdout=xml, stderr="")
        if sub == "snapshot-create-as":
            vm_name = args[1]
            snap_name = args[2]
            created_ts = 1700000000 + len(self.snapshots.get(vm_name, {})) * 100
            self.snapshots.setdefault(vm_name, {})[snap_name] = (
                f"<domainsnapshot><name>{snap_name}</name>"
                f"<creationTime>{created_ts}</creationTime>"
                f"<state>{self.states.get(vm_name, 'shut off')}</state>"
                f"<disks><disk name='sda' snapshot='internal'/></disks>"
                f"</domainsnapshot>"
            )
            return Result(returncode=0, stdout="", stderr="")
        if sub == "snapshot-revert":
            return Result(returncode=0, stdout="", stderr="")
        if sub == "snapshot-delete":
            self.snapshots.get(args[1], {}).pop(args[2], None)
            return Result(returncode=0, stdout="", stderr="")
        if sub == "destroy":
            self.states[args[1]] = "shut off"
            return Result(returncode=0, stdout="", stderr="")
        if sub == "shutdown":
            self.domstate_countdown[args[1]] = 3
            return Result(returncode=0, stdout="", stderr="")
        if sub in {"start", "resume"}:
            self.states[args[1]] = "running"
            self.domstate_countdown.pop(args[1], None)
            return Result(returncode=0, stdout="", stderr="")
        if sub == "undefine":
            name = args[1]
            self.domains.pop(name, None)
            self.domain_disks.pop(name, None)
            self.domain_cdroms.pop(name, None)
            self.states.pop(name, None)
            self.metadata.pop(name, None)
            self.snapshots.pop(name, None)
            return Result(returncode=0, stdout="", stderr="")
        if sub == "vol-dumpxml":
            vol_path = args[1]
            if vol_path in self.fail_vol_dumpxml or (
                vol_path not in self.known_volumes and vol_path not in self.vol_backings
            ):
                return Result(returncode=1, stdout="", stderr="Storage volume not found")
            backing = self.vol_backings.get(vol_path)
            if backing is not None:
                return Result(
                    returncode=0,
                    stdout=(
                        "<volume><target><format type='qcow2'/></target>"
                        f"<backingStore><path>{backing}</path></backingStore></volume>"
                    ),
                    stderr="",
                )
            return Result(
                returncode=0,
                stdout="<volume><target><format type='raw'/></target></volume>",
                stderr="",
            )
        if sub == "vol-pool":
            return Result(returncode=0, stdout="default\n", stderr="")
        if sub == "vol-delete":
            if args[1] in self.fail_vol_delete:
                return Result(returncode=1, stdout="", stderr="permission denied")
            self.deleted_volumes.append(args[1])
            return Result(returncode=0, stdout="", stderr="")
        if sub == "pool-refresh":
            self.refreshed_pools.append(args[1])
            return Result(returncode=0, stdout="", stderr="")
        if sub == "domifaddr":
            return Result(returncode=1, stdout="", stderr="")
        if sub == "console":
            return Result(returncode=0, stdout="", stderr="")
        return Result(returncode=0, stdout="", stderr="")


def _make_fleet_dir(tmp_path: Path) -> Path:
    fleet_dir = tmp_path / "rhel-lab"
    fleet_dir.mkdir()
    (fleet_dir / "rhel.iso").write_bytes(b"iso")
    (fleet_dir / "server.ks.j2").write_text(
        "network --hostname={{ vm.name }}.{{ fleet.domain }} --ip={{ vm.ip }}\n"
        "# key={{ vm.ssh_public_key }}\n",
        encoding="utf-8",
    )
    (fleet_dir / "kslauncher.toml").write_text(
        """\
[defaults]
os_variant = "rhel10.0"
install_iso = "rhel.iso"
attach_install_iso = true
kickstart = "server.ks.j2"
ssh_users = ["student", "root"]
ssh_key = "generate"
ssh_config = true

[network]
name = "lab-net"
domain = "lab.example.com"
cidr = "172.25.250.0/24"

[vms.servera]
ip = "172.25.250.10"
groups = ["servers"]

[vms.serverb]
ip = "172.25.250.11"
groups = ["servers"]
""",
        encoding="utf-8",
    )
    return fleet_dir


def _runtime(
    state: FakeLibvirtState,
    tmp_path: Path,
    cwd: Path,
    *,
    stdin: io.StringIO | None = None,
    port_probe: PortProbe | None = None,
) -> tuple[CliRuntime, io.StringIO, io.StringIO, FakeClock]:
    out = io.StringIO()
    err = io.StringIO()
    clock = FakeClock()
    state.clock = clock
    paths = AccessPaths(home=tmp_path / "home", data_dir=tmp_path / "data")
    host = HostEnv(
        which=lambda name: f"/usr/bin/{name}",
        euid=lambda: 0,
        cockpit_machines_installed=lambda: True,
    )
    probe: PortProbe = (
        port_probe if port_probe is not None else (lambda _host, _port, _timeout: True)
    )
    rt = CliRuntime(
        runner=state.runner(),
        clock=clock,
        host=host,
        port_probe=probe,
        cwd=cwd,
        paths=paths,
        cache_dir_for=lambda fleet: tmp_path / "cache" / fleet,
        stdin=io.StringIO("") if stdin is None else stdin,
        stdout=out,
        stderr=err,
        environ={"DISPLAY": ":0"},
    )
    return rt, out, err, clock


def test_cli_full_lifecycle_validate_render_create_ps_inventory_rm(tmp_path: Path) -> None:
    fleet_dir = _make_fleet_dir(tmp_path)
    state = FakeLibvirtState()

    # doctor
    rt, out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["doctor"], runtime=rt) == int(ExitCode.SUCCESS)
    assert "[OK  ] qemu:///system" in out.getvalue()

    # validate (side-effect-free: no key generated, no libvirt changes)
    rt, out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["validate"], runtime=rt) == int(ExitCode.SUCCESS)
    assert "Fleet 'rhel-lab' is valid (2 VM(s) checked)." in out.getvalue()
    assert not rt.paths.generated_key_path(FleetName("rhel-lab")).exists()

    # render (side-effect-free with stderr placeholder note)
    rt, out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["render", "servera"], runtime=rt) == int(ExitCode.SUCCESS)
    assert "--hostname=servera.lab.example.com --ip=172.25.250.10" in out.getvalue()
    assert "placeholder SSH key" in err.getvalue()

    # create --dry-run (no side effects)
    rt, out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["create", "--dry-run"], runtime=rt) == int(ExitCode.SUCCESS)
    assert "virt-install" in out.getvalue()
    assert state.domains == {}

    # create --wait (creates both VMs, network, SSH config, generated key, waits until shut off)
    rt, out, _err, clock = _runtime(state, tmp_path, fleet_dir)
    assert main(["create", "--wait"], runtime=rt) == int(ExitCode.SUCCESS)
    assert set(state.domains) == {"servera", "serverb"}
    assert "lab-net" in state.networks
    assert rt.paths.generated_key_path(FleetName("rhel-lab")).is_file()
    assert rt.paths.fleet_ssh_config(FleetName("rhel-lab")).is_file()
    assert clock.slept  # polled domstate until shut off
    assert state.states["servera"] == "shut off"

    # Re-running create skips existing VMs in this fleet
    rt, out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["create"], runtime=rt) == int(ExitCode.SUCCESS)
    assert "skipping servera" in out.getvalue()
    assert "skipping serverb" in out.getvalue()

    # ps (from another directory using --fleet name)
    rt, out, _err, _ = _runtime(state, tmp_path, tmp_path)
    assert main(["ps", "--fleet", "rhel-lab"], runtime=rt) == int(ExitCode.SUCCESS)
    assert "servera" in out.getvalue()
    assert "172.25.250.10" in out.getvalue()

    # ps --all
    rt, out, _err, _ = _runtime(state, tmp_path, tmp_path)
    assert main(["ps", "--all"], runtime=rt) == int(ExitCode.SUCCESS)
    assert "serverb" in out.getvalue()

    # inventory YAML and JSON
    rt, out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["inventory"], runtime=rt) == int(ExitCode.SUCCESS)
    assert "ansible_host: 172.25.250.10" in out.getvalue()
    assert "ansible_user: student" in out.getvalue()

    rt, out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["inventory", "--json", "servera"], runtime=rt) == int(ExitCode.SUCCESS)
    inv_data = json.loads(out.getvalue())
    assert list(inv_data["all"]["hosts"]) == ["servera"]
    assert inv_data["all"]["hosts"]["servera"]["ansible_user"] == "student"

    # console
    rt, _out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["console", "servera"], runtime=rt) == int(ExitCode.SUCCESS)

    # rm without -y in non-TTY errors with exit 1
    rt, _out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["rm", "servera"], runtime=rt) == int(ExitCode.BAD_INPUT)
    assert "pass -y/--yes" in err.getvalue()

    # Partial rm of servera keeps managed network and rewrites SSH config without servera
    rt, out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["rm", "servera", "-y"], runtime=rt) == int(ExitCode.SUCCESS)
    assert "servera" not in state.domains
    assert "serverb" in state.domains
    assert "lab-net" in state.networks
    assert "/var/lib/libvirt/images/servera.qcow2" in state.deleted_volumes
    assert "/isos/rhel.iso" not in state.deleted_volumes
    ssh_conf = rt.paths.fleet_ssh_config(FleetName("rhel-lab")).read_text(encoding="utf-8")
    assert "Host servera" not in ssh_conf
    assert "Host serverb" in ssh_conf

    # Full rm of remaining serverb tears down managed network and fleet SSH/key files
    rt, out, _err, _ = _runtime(state, tmp_path, tmp_path)
    assert main(["rm", "--fleet", "rhel-lab", "-y"], runtime=rt) == int(ExitCode.SUCCESS)
    assert state.domains == {}
    assert "lab-net" not in state.networks
    assert not rt.paths.fleet_ssh_config(FleetName("rhel-lab")).exists()
    assert not rt.paths.generated_key_path(FleetName("rhel-lab")).exists()


def test_cli_create_replace_and_collision_errors(tmp_path: Path) -> None:
    fleet_dir = _make_fleet_dir(tmp_path)
    state = FakeLibvirtState()

    rt, _out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["create", "servera"], runtime=rt) == int(ExitCode.SUCCESS)

    # --replace rebuilds servera while keeping the managed network intact
    rt, out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["create", "servera", "--replace", "-y"], runtime=rt) == int(ExitCode.SUCCESS)
    assert "removed servera" in out.getvalue()
    assert "created servera" in out.getvalue()
    assert "lab-net" in state.networks

    # Untagged pre-existing VM with same name causes BadInputError
    state.domains["serverb"] = "<domain><name>serverb</name><devices/></domain>"
    rt, _out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["create", "serverb"], runtime=rt) == int(ExitCode.BAD_INPUT)
    assert "unmanaged libvirt domain" in err.getvalue()

    # Fleet name collision with a different existing config file path causes BadInputError
    state.domains.pop("serverb")
    elsewhere_cfg = tmp_path / "elsewhere.kslauncher.toml"
    elsewhere_cfg.write_text("# existing config\n", encoding="utf-8")
    other_meta = VmMetadata(
        fleet=FleetName("rhel-lab"),
        source=elsewhere_cfg,
        network=NetworkName("default"),
        managed_network=None,
        ip=IPv4Address("10.0.0.2"),
        groups=(GroupName("other"),),
        ssh_users=(UserName("root"),),
        ssh_key=None,
        ssh_key_generated=False,
        ssh_config=False,
        volumes=(),
    )
    state.metadata["servera"] = build_vm_metadata_xml(other_meta)
    rt, _out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["create"], runtime=rt) == int(ExitCode.BAD_INPUT)
    assert "set fleet = '...'" in err.getvalue()


def test_cli_keyboard_interrupt_returns_130(tmp_path: Path) -> None:
    fleet_dir = _make_fleet_dir(tmp_path)

    def interrupting_runner(argv: list[str], _stdin: str | None) -> Result:
        if "uri" in argv:
            raise KeyboardInterrupt
        return Result(returncode=0, stdout="", stderr="")

    out = io.StringIO()
    err = io.StringIO()
    rt = CliRuntime(
        runner=FakeRunner(interrupting_runner),
        host=HostEnv(which=lambda name: f"/usr/bin/{name}"),
        cwd=fleet_dir,
        stdout=out,
        stderr=err,
    )
    assert main(["validate"], runtime=rt) == int(ExitCode.INTERRUPTED)
    assert "interrupted" in err.getvalue()


def test_cli_rm_refuses_different_project_same_fleet_name_and_allows_symlink(
    tmp_path: Path,
) -> None:
    real_root = tmp_path / "var-home"
    real_root.mkdir()
    link_root = tmp_path / "home-link"
    link_root.symlink_to(real_root)

    fleet_a = _make_fleet_dir(real_root)
    other_root = tmp_path / "other"
    other_root.mkdir()
    fleet_b = _make_fleet_dir(other_root)

    state = FakeLibvirtState()
    rt, _out, _err, _ = _runtime(state, tmp_path, fleet_a)
    assert main(["create", "servera"], runtime=rt) == int(ExitCode.SUCCESS)

    # Running rm from a different directory with the same derived fleet name must error out.
    rt, _out, err, _ = _runtime(state, tmp_path, fleet_b)
    assert main(["rm", "-y"], runtime=rt) == int(ExitCode.BAD_INPUT)
    assert "belongs to" in err.getvalue()
    assert "servera" in state.domains

    # Running rm via a symlink to the same directory (/home -> /var/home) succeeds.
    rt, _out, _err, _ = _runtime(state, tmp_path, link_root / "rhel-lab")
    assert main(["rm", "-y"], runtime=rt) == int(ExitCode.SUCCESS)
    assert state.domains == {}


def test_cli_replace_fails_fast_before_deleting_and_ip_drift_warns(tmp_path: Path) -> None:
    fleet_dir = _make_fleet_dir(tmp_path)
    state = FakeLibvirtState()

    rt, _out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["create", "servera"], runtime=rt) == int(ExitCode.SUCCESS)

    # Change os_variant to an invalid one; --replace must fail BEFORE removing servera.
    toml_path = fleet_dir / "kslauncher.toml"
    original = toml_path.read_text(encoding="utf-8")
    toml_path.write_text(
        original.replace('os_variant = "rhel10.0"', 'os_variant = "rhel99.0"'), encoding="utf-8"
    )
    rt, _out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["create", "servera", "--replace", "-y"], runtime=rt) == int(
        ExitCode.MISSING_PREREQUISITE
    )
    assert "unknown os_variant 'rhel99.0'" in err.getvalue()
    assert "servera" in state.domains

    # Restore valid os_variant, change servera's IP; additive create warns and keeps old IP in SSH config.
    toml_path.write_text(original.replace("172.25.250.10", "172.25.250.99"), encoding="utf-8")
    rt, _out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["create", "servera"], runtime=rt) == int(ExitCode.SUCCESS)
    assert "IP changed in config (172.25.250.10 -> 172.25.250.99)" in err.getvalue()
    ssh_conf = rt.paths.fleet_ssh_config(FleetName("rhel-lab")).read_text(encoding="utf-8")
    assert "Hostname 172.25.250.10" in ssh_conf
    assert "172.25.250.99" not in ssh_conf


def test_cli_rm_volume_failure_still_cleans_up_other_resources(tmp_path: Path) -> None:
    fleet_dir = _make_fleet_dir(tmp_path)
    state = FakeLibvirtState()

    rt, _out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["create", "servera"], runtime=rt) == int(ExitCode.SUCCESS)

    state.fail_vol_delete.add("/var/lib/libvirt/images/servera.qcow2")
    rt, _out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["rm", "-y"], runtime=rt) == int(ExitCode.EXECUTION_FAILED)
    assert "some storage volumes could not be deleted" in err.getvalue()
    assert "lab-net" not in state.networks
    assert not rt.paths.fleet_ssh_config(FleetName("rhel-lab")).exists()
    assert not rt.paths.generated_key_path(FleetName("rhel-lab")).exists()


def test_cli_adopt_moved_project_full_matrix(tmp_path: Path) -> None:
    import shutil

    from kslauncher.libvirt import parse_vm_metadata_xml

    old_root = tmp_path / "old"
    old_root.mkdir()
    old_dir = _make_fleet_dir(old_root)
    # Use a project-local SSH key so moving the folder also moves the key path.
    (old_dir / "local_key").write_text("PRIV\n", encoding="utf-8")
    (old_dir / "local_key.pub").write_text("PUB\n", encoding="utf-8")
    toml_file = old_dir / "kslauncher.toml"
    toml_file.write_text(
        toml_file.read_text(encoding="utf-8").replace(
            'ssh_key = "generate"', 'ssh_key = "local_key"'
        ),
        encoding="utf-8",
    )

    state = FakeLibvirtState()
    rt, _out, _err, _ = _runtime(state, tmp_path, old_dir)
    assert main(["create"], runtime=rt) == int(ExitCode.SUCCESS)

    # 1) Old config still present -> hard collision (refuses adoption).
    new_root = tmp_path / "new"
    new_root.mkdir()
    new_dir = new_root / "rhel-lab"
    shutil.copytree(old_dir, new_dir)

    rt, _out, err, _ = _runtime(state, tmp_path, new_dir)
    assert main(["create"], runtime=rt) == int(ExitCode.BAD_INPUT)
    assert "set fleet = '...'" in err.getvalue()

    # Now actually move/delete the old directory.
    shutil.rmtree(old_root)

    # rm refusal on moved project mentions running `kslauncher create` to adopt.
    rt, _out, err, _ = _runtime(state, tmp_path, new_dir)
    assert main(["rm", "-y"], runtime=rt) == int(ExitCode.BAD_INPUT)
    assert "kslauncher create" in err.getvalue()

    # 2) Live VM missing from the new config -> refuses adoption.
    new_toml = new_dir / "kslauncher.toml"
    full_new_toml = new_toml.read_text(encoding="utf-8")
    trimmed_toml = full_new_toml.split("[vms.serverb]")[0]
    new_toml.write_text(trimmed_toml, encoding="utf-8")
    rt, _out, err, _ = _runtime(state, tmp_path, new_dir)
    assert main(["create"], runtime=rt) == int(ExitCode.BAD_INPUT)
    assert "live VM(s) missing" in err.getvalue()
    assert "serverb" in err.getvalue()
    new_toml.write_text(full_new_toml, encoding="utf-8")

    # 3) --replace refused when adoption is needed.
    rt, _out, err, _ = _runtime(state, tmp_path, new_dir)
    assert main(["create", "--replace", "-y"], runtime=rt) == int(ExitCode.BAD_INPUT)
    assert "run plain `kslauncher create` before using `--replace`" in err.getvalue()

    # 4) --dry-run reports adoption and does NOT re-stamp metadata.
    before_meta_a = state.metadata["servera"]
    rt, out, _err, _ = _runtime(state, tmp_path, new_dir)
    assert main(["create", "--dry-run"], runtime=rt) == int(ExitCode.SUCCESS)
    assert "adopt: would update metadata source path" in out.getvalue()
    assert state.metadata["servera"] == before_meta_a

    # 5) Partial failure on VM 2 -> error never suggests undefining; retry succeeds on VM 2.
    state.fail_metadata_set.add("serverb")
    rt, out, err, _ = _runtime(state, tmp_path, new_dir)
    assert main(["create"], runtime=rt) == int(ExitCode.EXECUTION_FAILED)
    assert "adopted servera" in out.getvalue()
    assert "failed to update kslauncher metadata on existing VM 'serverb'" in err.getvalue()
    assert "undefine" not in err.getvalue()

    # 6) Retry after partial failure updates remaining VM cleanly, including moved ssh_key.
    state.fail_metadata_set.clear()
    rt, out, _err, _ = _runtime(state, tmp_path, new_dir)
    assert main(["create"], runtime=rt) == int(ExitCode.SUCCESS)
    assert "adopted serverb" in out.getvalue()
    assert "adopted servera" not in out.getvalue()

    meta_a = parse_vm_metadata_xml(state.metadata["servera"])
    meta_b = parse_vm_metadata_xml(state.metadata["serverb"])
    assert meta_a is not None and meta_b is not None
    assert meta_a.source == new_toml
    assert meta_b.source == new_toml
    assert meta_a.ssh_key == new_dir / "local_key"
    assert meta_b.ssh_key == new_dir / "local_key"

    # Cross-fleet missing-source hint when a VM belongs to a differently named moved fleet.
    other_dir = tmp_path / "renamed-fleet"
    other_dir.mkdir()
    shutil.copy(new_dir / "rhel.iso", other_dir / "rhel.iso")
    shutil.copy(new_dir / "server.ks.j2", other_dir / "server.ks.j2")
    shutil.copy(new_dir / "local_key", other_dir / "local_key")
    shutil.copy(new_dir / "local_key.pub", other_dir / "local_key.pub")
    (other_dir / "kslauncher.toml").write_text(
        'fleet = "different-name"\n' + full_new_toml,
        encoding="utf-8",
    )
    shutil.rmtree(new_root)
    # Test VM-level cross-fleet hint directly (removing the managed network first).
    state.networks.clear()
    rt, _out, err, _ = _runtime(state, tmp_path, other_dir)
    assert main(["create", "servera"], runtime=rt) == int(ExitCode.BAD_INPUT)
    assert "set fleet = 'rhel-lab'" in err.getvalue()


def test_cli_oserror_returns_3_and_known_hosts_dir_created_without_ssh_config(
    tmp_path: Path,
) -> None:
    fleet_dir = _make_fleet_dir(tmp_path)
    toml_file = fleet_dir / "kslauncher.toml"
    toml_file.write_text(
        toml_file.read_text(encoding="utf-8").replace("ssh_config = true", "ssh_config = false"),
        encoding="utf-8",
    )
    state = FakeLibvirtState()
    rt, _out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["create", "servera"], runtime=rt) == int(ExitCode.SUCCESS)
    assert rt.paths.known_hosts_path(FleetName("rhel-lab")).parent.is_dir()

    # Unusable cache path (file instead of directory) triggers OSError -> exit 3, no traceback.
    blocker = tmp_path / "cache-file"
    blocker.write_text("not a dir", encoding="utf-8")
    out = io.StringIO()
    err = io.StringIO()
    bad_rt = CliRuntime(
        runner=state.runner(),
        clock=FakeClock(),
        host=HostEnv(which=lambda name: f"/usr/bin/{name}", euid=lambda: 0),
        cwd=fleet_dir,
        paths=AccessPaths(home=tmp_path / "home", data_dir=tmp_path / "data"),
        cache_dir_for=lambda _fleet: blocker,
        stdin=io.StringIO(""),
        stdout=out,
        stderr=err,
    )
    assert main(["create", "serverb"], runtime=bad_rt) == int(ExitCode.EXECUTION_FAILED)
    assert "error:" in err.getvalue()


def test_cli_start_and_stop_with_wait_and_force(tmp_path: Path) -> None:
    fleet_dir = _make_fleet_dir(tmp_path)
    state = FakeLibvirtState()

    # Running start before create gives an actionable hint
    rt, _out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["start", "servera"], runtime=rt) == int(ExitCode.MISSING_PREREQUISITE)
    assert "run `kslauncher create` first" in err.getvalue()

    rt, _out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["create", "--wait"], runtime=rt) == int(ExitCode.SUCCESS)
    assert state.states["servera"] == "shut off"
    assert state.states["serverb"] == "shut off"

    # start --wait starts both VMs and polls port 22 until reachable
    attempts: dict[str, int] = {}

    def probe(host: str, _port: int, _timeout: float) -> bool:
        attempts[host] = attempts.get(host, 0) + 1
        return attempts[host] >= 2

    rt, out, _err, clock = _runtime(state, tmp_path, tmp_path, port_probe=probe)
    assert main(["start", "--fleet", "rhel-lab", "--wait"], runtime=rt) == int(ExitCode.SUCCESS)
    assert "started servera" in out.getvalue()
    assert "started serverb" in out.getvalue()
    assert "SSH is reachable" in out.getvalue()
    assert clock.slept == [2.0]
    assert state.states["servera"] == "running"

    # Re-running start skips already-running VMs
    rt, out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["start", "servera"], runtime=rt) == int(ExitCode.SUCCESS)
    assert "servera: already running" in out.getvalue()

    # Graceful stop --wait on servera polls until shut off
    rt, out, _err, clock = _runtime(state, tmp_path, fleet_dir)
    assert main(["stop", "servera", "--wait"], runtime=rt) == int(ExitCode.SUCCESS)
    assert "stopping servera" in out.getvalue()
    assert "VM(s) shut off." in out.getvalue()
    assert state.states["servera"] == "shut off"
    assert clock.slept

    # Force stop on serverb powers off immediately; already shut-off servera is skipped
    rt, out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["stop", "--force"], runtime=rt) == int(ExitCode.SUCCESS)
    assert "servera: already shut off" in out.getvalue()
    assert "stopped serverb" in out.getvalue()
    assert state.states["serverb"] == "shut off"


def test_cli_snap_create_list_revert_and_rm(tmp_path: Path) -> None:
    fleet_dir = _make_fleet_dir(tmp_path)
    state = FakeLibvirtState()

    rt, _out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["create", "--wait"], runtime=rt) == int(ExitCode.SUCCESS)
    rt, _out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["start"], runtime=rt) == int(ExitCode.SUCCESS)

    # snap create with explicit --snap across both VMs
    rt, out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["snap", "create", "--snap", "fresh"], runtime=rt) == int(ExitCode.SUCCESS)
    assert "created snapshot 'fresh' on servera" in out.getvalue()
    assert "created snapshot 'fresh' on serverb" in out.getvalue()

    # Second snapshot only on servera -> uneven histories
    rt, out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["snap", "create", "servera", "--snap", "before-lvm"], runtime=rt) == int(
        ExitCode.SUCCESS
    )

    # snap list from another directory using --fleet name
    rt, out, _err, _ = _runtime(state, tmp_path, tmp_path)
    assert main(["snap", "list", "--fleet", "rhel-lab"], runtime=rt) == int(ExitCode.SUCCESS)
    assert "fresh" in out.getvalue()
    assert "before-lvm" in out.getvalue()

    # snap revert without -y in non-TTY errors with exit 1
    rt, _out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["snap", "revert"], runtime=rt) == int(ExitCode.BAD_INPUT)
    assert "pass -y/--yes" in err.getvalue()

    # snap revert with -y reverts each VM to its own latest snapshot
    rt, out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["snap", "revert", "-y"], runtime=rt) == int(ExitCode.SUCCESS)
    assert "servera -> before-lvm" in out.getvalue()
    assert "serverb -> fresh" in out.getvalue()

    # snap rm works in parallel right after revert even while VMs sharing the ISO are running
    rt, out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["snap", "rm", "--snap", "fresh", "-y"], runtime=rt) == int(ExitCode.SUCCESS), (
        err.getvalue()
    )
    assert "deleted snapshot 'fresh' on servera" in out.getvalue()
    assert "deleted snapshot 'fresh' on serverb" in out.getvalue()
    assert "fresh" not in state.snapshots["servera"]
    assert "fresh" not in state.snapshots["serverb"]

    # Attaching a writable raw disk makes snap create refuse with a clear error naming the disk
    raw_disk = "/var/lib/libvirt/images/extra-raw.img"
    state.domain_disks["servera"].append(("vdb", raw_disk))
    state.disk_formats[raw_disk] = "raw"
    rt, _out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["snap", "create", "--snap", "with-raw"], runtime=rt) == int(ExitCode.BAD_INPUT)
    assert "extra-raw.img" in err.getvalue()
    assert "'qcow2'" in err.getvalue()


def test_cli_rm_and_replace_refuse_when_shutoff_clone_depends_on_disk(tmp_path: Path) -> None:
    fleet_dir = _make_fleet_dir(tmp_path)
    state = FakeLibvirtState()

    rt, _out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["create", "--wait"], runtime=rt) == int(ExitCode.SUCCESS)

    # Register an external shut-off clone VM whose dumpxml omits <backingStore>;
    # vol-dumpxml reveals servera.clone.qcow2 -> servera.qcow2.
    clone_disk = "/var/lib/libvirt/images/servera.clone.qcow2"
    state.domains["clone-vm"] = ""
    state.domain_disks["clone-vm"] = [("sda", clone_disk)]
    state.states["clone-vm"] = "shut off"
    state.known_volumes.add(clone_disk)
    state.vol_backings[clone_disk] = "/var/lib/libvirt/images/servera.qcow2"

    # Both rm and create --replace must refuse before mutating anything and name clone-vm.
    rt, _out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["rm", "servera", "-y"], runtime=rt) == int(ExitCode.BAD_INPUT)
    assert "clone-vm" in err.getvalue()
    assert "servera" in state.domains

    rt, _out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["create", "servera", "--replace", "-y"], runtime=rt) == int(ExitCode.BAD_INPUT)
    assert "clone-vm" in err.getvalue()
    assert "servera" in state.domains

    # If another domain's XML cannot be read, rm stops with exit 3 rather than guessing.
    state.fail_dumpxml.add("clone-vm")
    rt, _out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["rm", "servera", "-y"], runtime=rt) == int(ExitCode.EXECUTION_FAILED)
    assert "clone-vm" in err.getvalue()
    assert "servera" in state.domains


def test_cli_rm_allows_two_targets_sharing_a_backing_file(tmp_path: Path) -> None:
    fleet_dir = _make_fleet_dir(tmp_path)
    state = FakeLibvirtState()

    rt, _out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["create", "--wait"], runtime=rt) == int(ExitCode.SUCCESS)

    # serverb's disk is backed by servera.qcow2, and both VMs are in the same rm target set.
    state.vol_backings["/var/lib/libvirt/images/serverb.qcow2"] = (
        "/var/lib/libvirt/images/servera.qcow2"
    )

    rt, _out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["rm", "-y"], runtime=rt) == int(ExitCode.SUCCESS), err.getvalue()
    assert state.domains == {}
    assert state.deleted_volumes.count("/var/lib/libvirt/images/servera.qcow2") == 1
    assert state.deleted_volumes.count("/var/lib/libvirt/images/serverb.qcow2") == 1


def test_cli_snap_branching_post_snap_disk_and_rm(tmp_path: Path) -> None:
    fleet_dir = _make_fleet_dir(tmp_path)
    state = FakeLibvirtState()

    rt, _out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["create", "--wait"], runtime=rt) == int(ExitCode.SUCCESS)
    rt, _out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["start"], runtime=rt) == int(ExitCode.SUCCESS)

    # Take s1 across both VMs sharing /isos/rhel.iso.
    rt, _out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["snap", "create", "--snap", "s1"], runtime=rt) == int(ExitCode.SUCCESS)

    # Attach an extra qcow2 disk after s1, then take s2.
    extra_disk = "/var/lib/libvirt/images/post-snap-data.qcow2"
    state.domain_disks["servera"].append(("sdb", extra_disk))
    state.known_volumes.add(extra_disk)
    rt, _out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["snap", "create", "--snap", "s2"], runtime=rt) == int(ExitCode.SUCCESS)

    # Parallel revert to s1 needs no delay and never deletes post-snap-data.qcow2.
    rt, _out, err, clock = _runtime(state, tmp_path, fleet_dir)
    assert main(["snap", "revert", "--snap", "s1", "-y"], runtime=rt) == int(ExitCode.SUCCESS), (
        err.getvalue()
    )
    assert clock.slept == []
    assert extra_disk not in state.deleted_volumes

    # Create s3 on the s1 branch, revert to s2, then revert back to s3, then delete s1 live.
    rt, _out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["snap", "create", "--snap", "s3"], runtime=rt) == int(ExitCode.SUCCESS)
    rt, _out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["snap", "revert", "--snap", "s2", "-y"], runtime=rt) == int(ExitCode.SUCCESS), (
        err.getvalue()
    )
    rt, _out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["snap", "revert", "--snap", "s3", "-y"], runtime=rt) == int(ExitCode.SUCCESS), (
        err.getvalue()
    )
    rt, _out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["snap", "rm", "--snap", "s1", "-y"], runtime=rt) == int(ExitCode.SUCCESS), (
        err.getvalue()
    )

    # Full rm flags the untracked extra disk and preserves /isos/rhel.iso.
    rt, out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["rm", "-y"], runtime=rt) == int(ExitCode.SUCCESS), err.getvalue()
    assert "UNTRACKED" in out.getvalue()
    assert extra_disk in state.deleted_volumes
    assert "/isos/rhel.iso" not in state.deleted_volumes


def test_cli_rm_other_vm_stale_snapshot_missing_disk_and_unpooled_clone(tmp_path: Path) -> None:
    fleet_dir = _make_fleet_dir(tmp_path)
    state = FakeLibvirtState()

    rt, _out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["create", "--wait"], runtime=rt) == int(ExitCode.SUCCESS)

    # Register another VM with a nonexistent disk and a nonexistent stale snapshot path:
    # neither should block removing servera.
    missing_disk = str(tmp_path / "ghost-vm.qcow2")
    stale_snap = str(tmp_path / "ghost-vm.1798304501")
    state.domains["ghost-vm"] = ""
    state.domain_disks["ghost-vm"] = [("sda", missing_disk)]
    state.states["ghost-vm"] = "shut off"
    state.snapshots["ghost-vm"] = {
        "s1": (
            "<domainsnapshot><name>s1</name><creationTime>100</creationTime>"
            f"<disks><disk name='sda' snapshot='external'><source file='{stale_snap}'/></disk></disks>"
            "</domainsnapshot>"
        )
    }

    # Also register an unpooled disk belonging to ext-vm whose qemu-img backing chain
    # points to servera.qcow2: rm servera must refuse and name ext-vm.
    ext_dir = tmp_path / "ext-storage"
    ext_dir.mkdir()
    ext_disk = ext_dir / "ext-clone.qcow2"
    ext_disk.write_bytes(b"qcow2")
    state.domains["ext-vm"] = ""
    state.domain_disks["ext-vm"] = [("sda", str(ext_disk))]
    state.states["ext-vm"] = "shut off"
    state.qemu_img_chains[str(ext_disk)] = [
        {
            "filename": str(ext_disk),
            "full-backing-filename": "/var/lib/libvirt/images/servera.qcow2",
        },
        {"filename": "/var/lib/libvirt/images/servera.qcow2"},
    ]

    rt, _out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["rm", "servera", "-y"], runtime=rt) == int(ExitCode.BAD_INPUT)
    assert "ext-vm" in err.getvalue()
    assert "servera" in state.domains

    # Once ext-vm is gone, ghost-vm (missing disk + stale snapshot path) does not block rm.
    del state.domains["ext-vm"]
    del state.domain_disks["ext-vm"]
    rt, _out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["rm", "servera", "-y"], runtime=rt) == int(ExitCode.SUCCESS), err.getvalue()
    assert "servera" not in state.domains


def test_cli_host_block_device_detached_and_external_snapshot_handled_safely(
    tmp_path: Path,
) -> None:
    fleet_dir = _make_fleet_dir(tmp_path)
    state = FakeLibvirtState()

    rt, _out, _err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["create", "servera"], runtime=rt) == int(ExitCode.SUCCESS)

    # Attach a host block device to servera and another host block device to an unrelated VM.
    state.domain_disks.pop("servera")
    state.domains["servera"] = (
        "<domain><name>servera</name><devices>"
        "<disk type='file' device='disk'>"
        "<driver name='qemu' type='qcow2'/>"
        "<source file='/var/lib/libvirt/images/servera.qcow2'/>"
        "<target dev='sda' bus='sata'/>"
        "</disk>"
        "<disk type='block' device='disk'>"
        "<driver name='qemu' type='raw'/>"
        "<source dev='/dev/vg0/lvdata'/>"
        "<target dev='vdb' bus='virtio'/>"
        "</disk>"
        "<interface type='network'><source network='lab-net'/></interface>"
        "</devices></domain>"
    )
    state.domains["block-other"] = (
        "<domain><name>block-other</name><devices>"
        "<disk type='block' device='disk'>"
        "<driver name='qemu' type='raw'/>"
        "<source dev='/dev/sdb'/>"
        "<target dev='vda' bus='virtio'/>"
        "</disk>"
        "</devices></domain>"
    )
    state.states["block-other"] = "shut off"

    # Simulate an external snapshot created outside kslauncher (e.g. via Virt Manager).
    state.snapshots["servera"] = {
        "vm-ext": (
            "<domainsnapshot><name>vm-ext</name><creationTime>1700000100</creationTime>"
            "<memory snapshot='external' file='/var/lib/libvirt/images/servera-mem.vm-ext'/>"
            "<disks><disk name='sda' snapshot='external'>"
            "<source file='/var/lib/libvirt/images/servera.vm-ext'/>"
            "</disk></disks></domainsnapshot>"
        )
    }

    # snap revert and snap rm both refuse external snapshots clearly before mutating anything.
    rt, _out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["snap", "revert", "servera", "-y"], runtime=rt) == int(ExitCode.BAD_INPUT)
    assert "cannot revert external snapshot" in err.getvalue()

    rt, _out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["snap", "rm", "servera", "--snap", "vm-ext", "-y"], runtime=rt) == int(
        ExitCode.BAD_INPUT
    )
    assert "cannot delete external snapshot" in err.getvalue()
    assert "vm-ext" in state.snapshots["servera"]

    # Also test a qcow2 backed by /dev/vg/lv on both servera and an unrelated VM:
    # rm must never delete /dev/vg/lv, must show it as detached/not deleted, and must not
    # fail on the unrelated VM's backing /dev/vg/lv.
    state.vol_backings["/var/lib/libvirt/images/servera.qcow2"] = "/dev/vg/lv"
    state.domains["lv-backed-other"] = (
        "<domain><name>lv-backed-other</name><devices>"
        "<disk type='file' device='disk'>"
        "<driver name='qemu' type='qcow2'/>"
        "<source file='/var/lib/libvirt/images/other-lv-overlay.qcow2'/>"
        "<target dev='sda' bus='sata'/>"
        "</disk>"
        "</devices></domain>"
    )
    state.states["lv-backed-other"] = "shut off"
    state.known_volumes.add("/var/lib/libvirt/images/other-lv-overlay.qcow2")
    state.vol_backings["/var/lib/libvirt/images/other-lv-overlay.qcow2"] = "/dev/vg/lv"

    # rm detaches /dev/vg0/lvdata and /dev/vg/lv without deleting either, ignores /dev/sdb
    # and /dev/vg/lv on other VMs, and warns about possible leftover external snapshot files.
    rt, out, err, _ = _runtime(state, tmp_path, fleet_dir)
    assert main(["rm", "servera", "-y"], runtime=rt) == int(ExitCode.SUCCESS), err.getvalue()
    assert "block device (detached, not deleted): /dev/vg0/lvdata" in out.getvalue()
    assert "block device (detached, not deleted): /dev/vg/lv" in out.getvalue()
    assert "/dev/vg0/lvdata" not in state.deleted_volumes
    assert "/dev/vg/lv" not in state.deleted_volumes
    assert "external snapshot(s) (vm-ext)" in err.getvalue()
