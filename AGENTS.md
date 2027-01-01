# AGENTS.md

This file provides guidance to coding agents working in the `kslauncher` repository.

## Project Overview

`kslauncher` is a standalone Python CLI for creating, snapshotting, reverting, and tearing down KVM/libvirt (`qemu:///system`) virtual machines from Kickstart files. It uses `uv` with the `uv_build` backend and a `src/kslauncher/` package layout targeting Python 3.12+. Runtime dependencies are the Python standard library plus `jinja2` for `.j2` Kickstart templates (no YAML library; inventory YAML is emitted directly).

## Module Map

- `src/kslauncher/cli.py` — `argparse` subcommands, unified fleet/VM target resolution, confirmation prompts, and high-level command orchestration.
- `src/kslauncher/config.py` — Single source of truth for the `kslauncher.toml` schema: `NewType` identifiers, frozen dataclasses, defaults merging, strict validation, and path resolution.
- `src/kslauncher/errors.py` — Typed `KslauncherError` hierarchy mapped to consistent CLI exit codes (`1`, `2`, `3`, `130`).
- `src/kslauncher/process.py` — Injectable `Runner` / `Clock` protocols and `run()` wrapper (`LC_ALL=C.UTF-8`, optional detached GUI spawn via `detach=True`).
- `src/kslauncher/preflight.py` — `HostEnv` probes, `virsh()` helper, host prerequisite checks, and `kslauncher doctor`.
- `src/kslauncher/kickstart.py` — Raw Kickstart staging, `.j2` rendering (`StrictUndefined`), side-effect-free placeholder SSH keys, and the appended sections that set up SSH access.
- `src/kslauncher/libvirt.py` — `qemu:///system` wrappers, `urn:kslauncher:1` XML metadata, managed NAT networks + `<dns><host>` syncing, `virt-install` command builder, volume/backing-chain inspection, shared-disk safety, and VM lifecycle (`create`/`start`/`stop`/`rm`).
- `src/kslauncher/snapshots.py` — Parallel internal snapshot engine (`create`/`list`/`revert`/`rm`), `qcow2` disk/NVRAM compatibility checks, `<creationTime>` sorting, and external-snapshot rejection.
- `src/kslauncher/access.py` — Generated Ed25519 keys, `~/.ssh/config.d/kslauncher-<fleet>.conf` syncing, and per-fleet `known_hosts` management.
- `src/kslauncher/guest_ssh.py` — Adding the caller's SSH key to a running VM through the QEMU guest agent, checking the login, and explaining failures (`setup-ssh`).
- `src/kslauncher/inventory.py` — Hand-written YAML and JSON Ansible inventory emitters (`ansible_user` defaults to `ssh_users[0]`, falling back to `root`).
- `src/kslauncher/console.py` — Detached `virt-viewer`, `virsh console`, and Cockpit console launcher.
- `src/kslauncher/completion.py` — Static Bash, Zsh, and Fish completion script generators introspected from `build_parser()`.

## Design Decisions

- **Internal snapshots over external snapshots:** External snapshots caused post-revert data loss on attached disks, shared-ISO `dvd.<epoch>` revert collisions, shared-ISO relabel/lock errors on `snap rm`, orphaned overlays, and failed to restore UEFI NVRAM on offline reverts. Modern Fedora/libvirt defaults to `qcow2` UEFI NVRAM, so plain internal snapshots work cleanly in parallel for BIOS and UEFI guests with shared ISOs and zero extra files. (The external implementation is preserved on the `external-snapshots` branch as a fallback.)
- **Libvirt `<metadata>` instead of a sidecar state file:** Storing fleet ownership, source config path, IPs, groups, SSH settings, and created volumes under `urn:kslauncher:1` lets `ps`, `snap`, `inventory`, and `rm` work from any directory without a separate database that can drift out of sync.
- **Create or replace, never update in place:** `create` skips existing VMs in the same fleet and `--replace` rebuilds them cleanly rather than attempting live hardware mutation.
- **Stdlib dataclasses over Pydantic:** Keeps runtime dependencies minimal (`jinja2` only) while giving strict `ty` checking and full control over multi-error TOML validation and defaults merging in `config.py`.
- **Never delete anything under `/dev/`:** Host block devices (direct `<source dev=...>` or reached through a `qcow2` backing chain) are detached and listed as not deleted, never passed to `virsh vol-delete`, and never treated as unpooled storage on other VMs.
- **Standalone CLI, no Ansible playbooks:** `kslauncher` emits Ansible inventories via `kslauncher inventory` but has no Ansible runtime dependency or bundled playbooks.

## Validation Commands

Run `mise run check` before finishing a task and verify every check passes (run `mise install` first if `editorconfig-checker` is not installed yet). Individual task shortcuts defined in `mise.toml` are `fmt`, `fmt-check`, `lint`, `typecheck`, `test`, and `ec`.

If `mise` is not available, run the underlying checks directly:

```sh
uv run ruff format --check
uv run ruff check
uv run ty check
uv run pytest
editorconfig-checker  # or `ec` if installed under that name
```

`mise.toml` pins `editorconfig-checker` under `[tools]`. Do not add `uv` or `python` to `[tools]` (use the global `uv` and let `uv` manage Python), and do not enable `.venv` auto-activation. Update `mise.toml` whenever project validation commands change.

## Documentation Rules

- Any change to CLI behavior, config keys/defaults/bounds, or architecture must update the matching documentation (`README.md`, `docs/configuration.md`, `docs/usage.md`, `AGENTS.md`) in the same commit.
- Explain each fact in one canonical place and link to it elsewhere instead of duplicating reference material.
- `tests/test_docs.py` verifies that every config key, literal choice, CLI subcommand, and module stays documented.

## Python Conventions

- **Formatting & linting (`ruff`):** `line-length = 100` with `extend-select = ["I", "UP", "B", "SIM", "ANN"]`. Every function parameter and return value must have explicit type annotations, and explicit `Any` is disallowed (`ANN401`).
- **Strict type checking (`ty`):** Configured across `src/` and `tests/` with `error-on-warning = true` and strict rules (`missing-override-decorator`, `missing-type-argument`, `non-exhaustive-match`, `possibly-missing-attribute`, `possibly-missing-import`, `possibly-unresolved-reference`, `blanket-ignore-comment`, and unused ignore comments as errors). Declare types explicitly on function inputs, return values, and non-obvious local or container bindings. Fix type errors rather than suppressing them.
- **Domain modeling:** Use `NewType` for domain identifiers (`VmName`, `FleetName`, `SnapshotName`, `NetworkName`), frozen dataclasses for configuration and state, and exhaustive union matching with `assert_never`. Parse untyped TOML, CLI arguments, and libvirt XML into typed models at the boundary.
- **Exit codes:** Map typed errors in `errors.py` to consistent exit codes: `0` success, `1` bad input or config, `2` missing prerequisite or target not found, `3` execution or libvirt failure, `130` interrupted.

## External Commands & Testing

- **Injected process runner:** Route every external command (`virsh`, `virt-install`, `virt-viewer`, `ssh`, `ssh-keygen`, `xdg-open`, `systemctl`, `qemu-img`, `osinfo-query`) through the injected `process` runner rather than calling `subprocess` directly from domain modules. Pass dependencies (runner, filesystem paths, clock) as parameters so tests can substitute fakes.
- **No live libvirt in unit tests:** Unit tests must never invoke real `virsh`, `virt-install`, or other system tools; use `tests/fakes.py` and keep the autouse `subprocess` guard in `tests/conftest.py` active.
- **Coverage:** `pytest` runs with `pytest-cov` (`--cov=kslauncher`) and `[tool.coverage.report] fail_under = 85` (target 85–90% coverage across `src/kslauncher/`). Give every new behavior unit tests.
- **`pykickstart`:** Development-only dependency used in tests to parse rendered example Kickstart files; never import it in `src/kslauncher/`.

## EditorConfig & Local Files

- Follow `.editorconfig` for all edits: UTF-8, LF line endings, 4-space indentation by default, 2-space indentation for YAML/Jinja YAML, trailing newline, and no trailing whitespace (exempting `.md`).
- Personal configs and Kickstarts containing passwords or keys belong in the gitignored `vms/` directory and must never be committed.
