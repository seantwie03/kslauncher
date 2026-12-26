"""Drift checks keeping documentation aligned with config schema, CLI commands, and modules."""

import argparse
import re
import shlex
from dataclasses import MISSING, fields
from pathlib import Path

from kslauncher.cli import build_parser
from kslauncher.config import (
    BOOT_MODES,
    DISK_BUSES,
    NETWORK_KEYS,
    TOP_LEVEL_KEYS,
    VM_KEYS,
    NetworkConfig,
    VmConfig,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

_DOC_FILES = (
    REPO_ROOT / "README.md",
    REPO_ROOT / "docs" / "configuration.md",
    REPO_ROOT / "docs" / "usage.md",
    REPO_ROOT / "examples" / "rhel-lab" / "README.md",
)

# Flags belonging to external tools (virt-install, virsh, qemu-img) mentioned in docs.
_EXTERNAL_TOOL_FLAGS = frozenset(
    {
        "--backing-chain",
        "--boot",
        "--disk",
        "--disk-only",
        "--extra-args",
        "--graphics",
        "--initrd-inject",
        "--location",
        "--managed-save",
        "--memory",
        "--name",
        "--network",
        "--noautoconsole",
        "--noreboot",
        "--nvram",
        "--osinfo",
        "--output=json",
        "--print-xml",
        "--snapshots-metadata",
        "--transient",
        "--vcpus",
    }
)

_SETTING_ENTRY_RE = re.compile(r"^- `([a-z_]+)` \(([^)]+)\):", re.MULTILINE)
_INLINE_OPTION_RE = re.compile(r"`(--[a-z][a-z0-9-]*)`")
_KSLAUNCHER_CMD_RE = re.compile(r"(?:^|`)(kslauncher\s+[^`\n]+)(?:`|$)", re.MULTILINE)


def _subparser_choices(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return {
                name: sub
                for name, sub in action.choices.items()
                if isinstance(name, str) and isinstance(sub, argparse.ArgumentParser)
            }
    return {}


def _parser_option_map(
    parser: argparse.ArgumentParser,
    prefix: tuple[str, ...] = (),
) -> dict[tuple[str, ...], set[str]]:
    opts: set[str] = set()
    for action in parser._actions:
        opts.update(action.option_strings)
    result: dict[tuple[str, ...], set[str]] = {prefix: opts}
    for name, sub in _subparser_choices(parser).items():
        result.update(_parser_option_map(sub, (*prefix, name)))
    return result


def _expected_default_snippet(value: object) -> str:
    if value is None:
        return "default unset"
    if isinstance(value, bool):
        return f"default `{'true' if value else 'false'}`"
    if isinstance(value, int):
        return f"default `{value}`"
    if isinstance(value, str):
        return f'default `"{value}"`'
    if isinstance(value, tuple):
        if not value:
            return "default `[]`"
        inner = ", ".join(str(v) for v in value)
        return f"default `[{inner}]`"
    if hasattr(value, "items"):
        return "default `{}`"
    raise AssertionError(f"unexpected default type: {value!r}")


def test_configuration_doc_covers_all_schema_keys_defaults_and_choices() -> None:
    doc = (REPO_ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")

    entries_by_key: dict[str, list[str]] = {}
    for match in _SETTING_ENTRY_RE.finditer(doc):
        entries_by_key.setdefault(match.group(1), []).append(match.group(2))

    # Every top-level, [network], and VM key must have its own dedicated bullet entry.
    all_keys = TOP_LEVEL_KEYS | NETWORK_KEYS | VM_KEYS
    missing_entries = sorted(key for key in all_keys if key not in entries_by_key)
    assert missing_entries == [], f"keys missing dedicated entry: {missing_entries}"

    # Verify every VmConfig field's required/default annotation matches the dataclass definition.
    for field_info in fields(VmConfig):
        if field_info.name == "name":
            continue
        meta_list = entries_by_key[field_info.name]
        if field_info.default is MISSING:
            assert any("required" in m for m in meta_list), (
                f"{field_info.name} is required on VmConfig but not marked required in docs"
            )
            continue
        if field_info.name == "network":
            # `network` appears both at top-level and under VM settings.
            assert any('otherwise `"default"`' in m for m in meta_list), (
                f"network default mismatch in docs: {meta_list}"
            )
            continue
        expected = _expected_default_snippet(field_info.default)
        assert any(expected in m for m in meta_list), (
            f"VmConfig.{field_info.name}: expected {expected!r} in {meta_list!r}"
        )

    # Verify every NetworkConfig field's required/default annotation matches the dataclass.
    for field_info in fields(NetworkConfig):
        meta_list = entries_by_key[field_info.name]
        if field_info.name == "gateway":
            assert any("default first usable host" in m for m in meta_list)
        elif field_info.default is MISSING:
            assert any("required" in m for m in meta_list)
        else:
            expected = _expected_default_snippet(field_info.default)
            assert any(expected in m for m in meta_list), (
                f"NetworkConfig.{field_info.name}: expected {expected!r} in {meta_list!r}"
            )

    missing_choices = [
        choice for choice in sorted(set(BOOT_MODES) | set(DISK_BUSES)) if f'`"{choice}"`' not in doc
    ]
    assert missing_choices == [], (
        f"enum values missing from docs/configuration.md: {missing_choices}"
    )


def test_readme_covers_all_cli_commands() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    top_commands = _subparser_choices(build_parser())
    assert top_commands

    missing: list[str] = []
    for cmd_name, subparser in sorted(top_commands.items()):
        nested = _subparser_choices(subparser)
        if nested:
            for sub_name in sorted(nested):
                if f"`{cmd_name} {sub_name}`" not in readme:
                    missing.append(f"{cmd_name} {sub_name}")
        elif f"`{cmd_name}`" not in readme:
            missing.append(cmd_name)

    assert missing == [], f"CLI commands missing from README.md: {missing}"


def test_documented_kslauncher_options_exist_in_parser() -> None:
    parser = build_parser()
    option_map = _parser_option_map(parser)
    all_kslauncher_opts = {opt for opts in option_map.values() for opt in opts}

    unknown_in_cmds: list[str] = []
    unknown_inline: list[str] = []

    for doc_path in _DOC_FILES:
        text = doc_path.read_text(encoding="utf-8")

        # 1) Every flag used in a `kslauncher ...` command must exist on that subcommand's parser.
        for match in _KSLAUNCHER_CMD_RE.finditer(text):
            raw_cmd = match.group(1).strip()
            try:
                tokens = shlex.split(raw_cmd)
            except ValueError:
                continue
            if len(tokens) < 2 or tokens[0] != "kslauncher":
                continue
            cmd_path: list[str] = []
            idx = 1
            while idx < len(tokens) and (*cmd_path, tokens[idx]) in option_map:
                cmd_path.append(tokens[idx])
                idx += 1
            if not cmd_path:
                continue
            allowed = option_map[tuple(cmd_path)] | option_map[()]
            for tok in tokens[idx:]:
                # Strip bracketed usage syntax like `[--dry-run]` or `[--mode auto|viewer]`.
                cleaned = tok.strip("[]")
                if not cleaned.startswith("-"):
                    continue
                flag = cleaned.split("=", 1)[0]
                if flag not in allowed:
                    unknown_in_cmds.append(f"{doc_path.name}: {flag} in `{raw_cmd}`")

        # 2) Standalone backticked `--option` mentions must be either a real kslauncher option
        #    or an explicitly known external-tool flag.
        for match in _INLINE_OPTION_RE.finditer(text):
            flag = match.group(1)
            if flag not in all_kslauncher_opts and flag not in _EXTERNAL_TOOL_FLAGS:
                unknown_inline.append(f"{doc_path.name}: {flag}")

    assert unknown_in_cmds == [], f"unknown kslauncher command options: {unknown_in_cmds}"
    assert unknown_inline == [], f"unknown documented options: {unknown_inline}"


def test_agents_md_module_map_covers_all_source_modules() -> None:
    agents = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    src_dir = REPO_ROOT / "src" / "kslauncher"
    modules = sorted(p.name for p in src_dir.glob("*.py") if p.name != "__init__.py")
    assert modules

    missing = [mod for mod in modules if f"`src/kslauncher/{mod}`" not in agents]
    assert missing == [], f"source modules missing from AGENTS.md module map: {missing}"
