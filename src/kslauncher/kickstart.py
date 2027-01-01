"""Kickstart rendering (Jinja2 StrictUndefined) and sudo-free staging."""

from __future__ import annotations

import contextlib
import os
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import assert_never

import jinja2

from kslauncher.config import (
    ExistingSshKey,
    FleetConfig,
    FleetName,
    GeneratedSshKey,
    VmConfig,
    VmName,
)
from kslauncher.errors import BadInputError

PLACEHOLDER_PUBLIC_KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPlaceholderKeyForKslauncherDryRun kslauncher-placeholder"
)
PLACEHOLDER_PRIVATE_KEY = (
    "-----BEGIN OPENSSH PRIVATE KEY-----\n"
    "kslauncher-placeholder-private-key-generated-on-create\n"
    "-----END OPENSSH PRIVATE KEY-----"
)

# Runs after the user's own %post sections, so that it also finds users that
# they create. The SELinux boolean lets the guest agent add more keys later.
_SSH_SECTIONS = """
# Added by kslauncher, for ssh_key and ssh_users.
%packages
qemu-guest-agent
%end

%post --log=/root/ks-kslauncher-ssh.log
public_key={public_key}
for user in {users}; do
    if ! id "$user"; then
        echo "no SSH key added: user $user does not exist"
        continue
    fi
    dir=$(getent passwd "$user" | cut -d: -f6)/.ssh
    keys=$dir/authorized_keys
    install -d -m 0700 -o "$user" -g "$(id -g "$user")" "$dir"
    # A last line without a newline would swallow the key.
    if [ -s "$keys" ] && [ -n "$(tail -c 1 "$keys")" ]; then
        echo >>"$keys"
    fi
    grep -qsxF "$public_key" "$keys" || echo "$public_key" >>"$keys"
    chown "$user:$(id -g "$user")" "$keys"
    chmod 0600 "$keys"
    restorecon -RF "$dir"
done
setsebool -P virt_qemu_ga_manage_ssh on
%end
"""


@dataclass(frozen=True, slots=True, kw_only=True)
class KeyMaterial:
    """Resolved SSH key contents exposed to Jinja2 Kickstart templates."""

    public_key: str
    private_key: str
    is_placeholder: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class RenderedKickstart:
    """Final kickstart text for a VM and whether placeholder keys were used."""

    text: str
    used_placeholder_key: bool = False


def kickstart_cache_dir(
    fleet: FleetName,
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    """Return ``~/.cache/kslauncher/kickstarts/<fleet>`` (respecting ``XDG_CACHE_HOME``)."""
    environ = os.environ if env is None else env
    xdg_cache = environ.get("XDG_CACHE_HOME", "").strip()
    if xdg_cache:
        base = Path(xdg_cache).expanduser()
    else:
        base_home = Path.home() if home is None else home
        base = base_home / ".cache"
    return base / "kslauncher" / "kickstarts" / fleet


def staged_kickstart_path(
    fleet: FleetName,
    vm_name: VmName,
    *,
    cache_dir: Path | None = None,
) -> Path:
    """Return the staged Kickstart file path ``.../ks-<vm>.cfg``."""
    base = kickstart_cache_dir(fleet) if cache_dir is None else cache_dir
    return base / f"ks-{vm_name}.cfg"


def render_kickstart(
    fleet: FleetConfig,
    vm: VmConfig,
    *,
    generated_key_path: Path | None = None,
    allow_placeholders: bool = False,
) -> RenderedKickstart:
    """Return the final kickstart text for VM.

    Plain ``.ks``/``.cfg`` files are used verbatim without Jinja2. Files ending
    in ``.j2`` are rendered with ``StrictUndefined`` and the documented ``vm``,
    ``fleet``, and user ``vars`` context. With both ``ssh_key`` and
    ``ssh_users``, sections that set up SSH access are appended to either kind.
    """
    try:
        raw_text = vm.kickstart.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BadInputError(f"cannot read kickstart {vm.kickstart}: {exc}") from exc

    is_template = vm.kickstart.suffix == ".j2"
    if not is_template and not vm.ssh_users:
        return RenderedKickstart(text=raw_text, used_placeholder_key=False)

    key_material = _load_key_material(
        vm,
        generated_key_path=generated_key_path,
        allow_placeholders=allow_placeholders,
    )
    text = _render_template(fleet, vm, raw_text, key_material) if is_template else raw_text
    if key_material is not None and vm.ssh_users:
        text = text.rstrip("\n") + "\n" + _ssh_sections(vm, key_material.public_key)

    return RenderedKickstart(
        text=text,
        used_placeholder_key=key_material.is_placeholder if key_material is not None else False,
    )


def _ssh_sections(vm: VmConfig, public_key: str) -> str:
    return _SSH_SECTIONS.format(
        public_key=shlex.quote(public_key),
        users=shlex.join(str(user) for user in vm.ssh_users),
    )


def _render_template(
    fleet: FleetConfig,
    vm: VmConfig,
    raw_text: str,
    key_material: KeyMaterial | None,
) -> str:
    vm_ctx: dict[str, object] = {
        "name": str(vm.name),
        "vcpus": vm.vcpus,
        "ram": vm.ram,
        "disks": list(vm.disks),
        "network": str(vm.network),
        "ssh_users": [str(u) for u in vm.ssh_users],
    }
    if vm.ip is not None:
        vm_ctx["ip"] = str(vm.ip)
    if key_material is not None:
        vm_ctx["ssh_public_key"] = key_material.public_key
        vm_ctx["ssh_private_key"] = key_material.private_key

    fleet_ctx: dict[str, object] = {"name": str(fleet.name)}
    if fleet.network is not None:
        if fleet.network.domain is not None:
            fleet_ctx["domain"] = fleet.network.domain
        fleet_ctx["cidr"] = str(fleet.network.cidr)
        fleet_ctx["gateway"] = str(fleet.network.gateway)

    context: dict[str, object] = {
        **dict(vm.vars),
        "vm": vm_ctx,
        "fleet": fleet_ctx,
    }

    jinja_env = jinja2.Environment(
        undefined=jinja2.StrictUndefined,
        keep_trailing_newline=True,
        autoescape=False,
    )
    try:
        template = jinja_env.from_string(raw_text)
        return template.render(context)
    except (jinja2.TemplateError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise BadInputError(
            f"[vms.{vm.name}] failed to render kickstart {vm.kickstart}: {exc}"
        ) from exc


def stage_kickstart(
    fleet: FleetConfig,
    vm: VmConfig,
    *,
    rendered: RenderedKickstart,
    cache_dir: Path | None = None,
) -> Path:
    """Write RENDERED kickstart to the 0700 cache directory with mode 0600."""
    target_dir = kickstart_cache_dir(fleet.name) if cache_dir is None else cache_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(target_dir, 0o700)

    dest = target_dir / f"ks-{vm.name}.cfg"
    dest.write_text(rendered.text, encoding="utf-8")
    os.chmod(dest, 0o600)
    return dest


def remove_staged_kickstarts(
    fleet: FleetName,
    vm_names: tuple[VmName, ...],
    *,
    cache_dir: Path | None = None,
) -> tuple[Path, ...]:
    """Delete staged kickstarts for VM_NAMES and prune the fleet dir if empty."""
    target_dir = kickstart_cache_dir(fleet) if cache_dir is None else cache_dir
    removed: list[Path] = []
    for vm_name in vm_names:
        candidate = target_dir / f"ks-{vm_name}.cfg"
        if candidate.exists():
            candidate.unlink()
            removed.append(candidate)
    if target_dir.is_dir():
        with contextlib.suppress(OSError):
            target_dir.rmdir()
    return tuple(removed)


def _load_key_material(
    vm: VmConfig,
    *,
    generated_key_path: Path | None,
    allow_placeholders: bool,
) -> KeyMaterial | None:
    match vm.ssh_key:
        case None:
            return None
        case ExistingSshKey(private_key=priv, public_key=pub):
            return _read_key_pair(priv, pub, vm_name=vm.name)
        case GeneratedSshKey():
            if generated_key_path is not None:
                pub_path = generated_key_path.with_name(f"{generated_key_path.name}.pub")
                if generated_key_path.is_file() and pub_path.is_file():
                    return _read_key_pair(generated_key_path, pub_path, vm_name=vm.name)
            if allow_placeholders:
                return KeyMaterial(
                    public_key=PLACEHOLDER_PUBLIC_KEY,
                    private_key=PLACEHOLDER_PRIVATE_KEY,
                    is_placeholder=True,
                )
            raise BadInputError(
                f"[vms.{vm.name}] generated SSH key does not exist yet at {generated_key_path}"
            )
        case _ as unreachable:
            assert_never(unreachable)


def _read_key_pair(private_path: Path, public_path: Path, *, vm_name: VmName) -> KeyMaterial:
    try:
        private_text = private_path.read_text(encoding="utf-8").strip()
        public_text = public_path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise BadInputError(f"[vms.{vm_name}] cannot read SSH key pair: {exc}") from exc
    return KeyMaterial(public_key=public_text, private_key=private_text)
