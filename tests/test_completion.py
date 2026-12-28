"""Unit tests for static shell completion generation and CLI integration."""

import argparse
import io

import pytest

from kslauncher.cli import CliRuntime, build_parser, main
from kslauncher.completion import (
    SUPPORTED_SHELLS,
    Shell,
    extract_command_spec,
    generate_completion,
    resolve_shell,
)
from kslauncher.errors import BadInputError, ExitCode


def test_resolve_shell_explicit_and_env() -> None:
    for shell in SUPPORTED_SHELLS:
        assert resolve_shell(shell, environ={}) == shell

    assert resolve_shell(None, environ={"SHELL": "/bin/bash"}) == "bash"
    assert resolve_shell(None, environ={"SHELL": "/usr/bin/zsh"}) == "zsh"
    assert resolve_shell(None, environ={"SHELL": "/usr/local/bin/fish"}) == "fish"


def test_resolve_shell_errors() -> None:
    with pytest.raises(BadInputError, match=r"\$SHELL is not set"):
        resolve_shell(None, environ={})

    with pytest.raises(BadInputError, match=r"\$SHELL is not set"):
        resolve_shell(None, environ={"SHELL": "   "})

    with pytest.raises(BadInputError, match="unsupported shell 'sh' from \\$SHELL"):
        resolve_shell(None, environ={"SHELL": "/bin/sh"})

    with pytest.raises(BadInputError, match="unsupported shell 'tcsh' from argument"):
        resolve_shell("tcsh", environ={})


def test_extract_command_spec_covers_parser_tree() -> None:
    spec = extract_command_spec(build_parser())
    assert spec.name == "kslauncher"

    by_name = {sub.name: sub for sub in spec.subcommands}
    assert {
        "doctor",
        "validate",
        "render",
        "create",
        "ps",
        "start",
        "stop",
        "rm",
        "inventory",
        "console",
        "snap",
        "completion",
    }.issubset(by_name)

    create_opts = {flag: opt for opt in by_name["create"].options for flag in opt.flags}
    assert create_opts["--fleet"].value_kind == "fleet_file"
    assert create_opts["--fleet"].metavar == "file"
    assert create_opts["--wait"].value_kind == "none"
    assert by_name["create"].positionals[0].value_kind == "vm_name"
    assert by_name["create"].positionals[0].variadic is True

    assert by_name["render"].positionals[0].value_kind == "vm_name"
    assert by_name["render"].positionals[0].variadic is False

    console_opts = {flag: opt for opt in by_name["console"].options for flag in opt.flags}
    assert console_opts["--mode"].value_kind == "choices"
    assert console_opts["--mode"].choices == ("auto", "viewer", "cockpit", "serial")
    assert by_name["console"].positionals[0].value_kind == "vm_name"
    assert by_name["console"].positionals[0].variadic is False

    snap_subs = {sub.name: sub for sub in by_name["snap"].subcommands}
    assert set(snap_subs) == {"create", "list", "revert", "rm"}
    snap_rm_opts = {flag: opt for opt in snap_subs["rm"].options for flag in opt.flags}
    assert snap_rm_opts["--snap"].value_kind == "string"
    assert snap_rm_opts["--fleet"].value_kind == "fleet_file"
    assert snap_subs["rm"].positionals[0].value_kind == "vm_name"

    comp_pos = by_name["completion"].positionals
    assert len(comp_pos) == 1
    assert comp_pos[0].name == "shell"
    assert comp_pos[0].value_kind == "choices"
    assert comp_pos[0].optional is True
    assert comp_pos[0].variadic is False
    assert comp_pos[0].choices == ("bash", "zsh", "fish")


@pytest.mark.parametrize("shell", SUPPORTED_SHELLS)
def test_generate_completion_contains_all_commands_and_choices(shell: Shell) -> None:
    parser = build_parser()
    script = generate_completion(parser, shell)
    assert script.endswith("\n")

    for cmd in (
        "doctor",
        "validate",
        "render",
        "create",
        "ps",
        "start",
        "stop",
        "rm",
        "inventory",
        "console",
        "snap",
        "completion",
    ):
        assert cmd in script

    for sub in ("create", "list", "revert", "rm"):
        assert sub in script

    for mode in ("auto", "viewer", "cockpit", "serial"):
        assert mode in script

    for target_shell in SUPPORTED_SHELLS:
        assert target_shell in script


def test_bash_completion_details() -> None:
    script = generate_completion(build_parser(), "bash")
    assert "_kslauncher() {" in script
    assert "complete -F _kslauncher kslauncher" in script
    # Wrapper contract: only inspect COMP_WORDS / COMP_CWORD so wrapper scripts can shift them.
    assert "COMP_WORDS" in script
    assert "COMP_CWORD" in script
    assert "COMP_LINE" not in script
    assert "COMP_POINT" not in script
    assert "_init_completion" not in script

    assert "_kslauncher_complete_fleet_files()" in script
    assert "_kslauncher_complete_vms()" in script
    assert "compgen -f -X '!*kslauncher.toml'" in script
    assert "compopt -o filenames" in script
    assert '"snap:revert")' in script
    assert '"console")' in script
    assert '"auto viewer cockpit serial"' in script
    assert '"bash zsh fish"' in script


def test_zsh_completion_details() -> None:
    script = generate_completion(build_parser(), "zsh")
    assert script.startswith("#compdef kslauncher\n")
    assert "_kslauncher_vms()" in script
    assert '_files -g "*kslauncher.toml"' in script
    assert "'*:vm:_kslauncher_vms'" in script
    assert "'1:vm:_kslauncher_vms'" in script
    assert "(-y --yes)'{-y,--yes}'[" in script
    assert ":mode:(auto viewer cockpit serial)'" in script
    assert "'1::shell:(bash zsh fish)'" in script
    assert "_kslauncher_snap_revert()" in script
    assert 'if [ "$funcstack[1]" = "_kslauncher" ]; then' in script
    assert "compdef _kslauncher kslauncher" in script


def test_fish_completion_details() -> None:
    script = generate_completion(build_parser(), "fish")
    assert "complete -c kslauncher -e" in script
    assert "if test (count $cmd) -gt 0" in script
    assert "function __kslauncher_at_cmd" in script
    assert "function __kslauncher_in_cmd" in script
    assert "function __kslauncher_fleet_arg" in script
    assert "function __kslauncher_vms" in script
    assert "(__fish_complete_suffix kslauncher.toml)" in script
    # Top-level create/rm and snap create/rm must use distinct path predicates.
    assert "-n '__kslauncher_in_cmd create' -l replace" in script
    assert "-n '__kslauncher_in_cmd create' -f -a '(__kslauncher_vms 1)'" in script
    assert "-n '__kslauncher_at_cmd render' -f -a '(__kslauncher_vms 1)'" in script
    assert "-n '__kslauncher_in_cmd snap create' -l offline" in script
    assert "-n '__kslauncher_in_cmd snap create' -f -a '(__kslauncher_vms 2)'" in script
    assert "-n '__kslauncher_in_cmd rm' -l keep-network" in script
    assert "-n '__kslauncher_in_cmd snap rm' -l snap -r -f" in script
    assert "-n '__kslauncher_at_cmd completion' -f -a 'bash zsh fish'" in script


def test_escaping_and_custom_parser_edge_cases() -> None:
    parser = argparse.ArgumentParser(prog="demo-cli")
    sub = parser.add_subparsers(dest="command", required=True)
    p_run = sub.add_parser("run", help="Run [demo]: it's \\fast")
    p_run.add_argument("--hidden", help=argparse.SUPPRESS)
    p_run.add_argument("--tag", metavar="TAG", help="Tag [a:b] 'quoted' \\slash")
    p_run.add_argument("items", nargs="*", choices=("one", "two"), help="Items to pick")

    spec = extract_command_spec(parser)
    run_spec = spec.subcommands[0]
    assert all("--hidden" not in opt.flags for opt in run_spec.options)
    tag_opt = next(opt for opt in run_spec.options if "--tag" in opt.flags)
    assert tag_opt.metavar == "tag"
    assert run_spec.positionals[0].variadic is True

    zsh_script = generate_completion(parser, "zsh")
    assert "Run [demo]\\: it'\\''s \\\\fast" in zsh_script
    assert "Tag \\[a\\:b\\] '\\''quoted'\\'' \\\\slash" in zsh_script
    assert "'*:items:(one two)'" in zsh_script

    fish_script = generate_completion(parser, "fish")
    assert "Run [demo]: it\\'s \\\\fast" in fish_script
    assert "Tag [a:b] \\'quoted\\' \\\\slash" in fish_script
    assert "-n '__demo_cli_in_cmd run' -f -a 'one two'" in fish_script

    bash_script = generate_completion(parser, "bash")
    assert "complete -F _demo_cli demo-cli" in bash_script
    assert 'COMPREPLY=($(compgen -W "one two" -- "$cur"))' in bash_script


def test_cli_completion_explicit_and_inferred() -> None:
    stdout = io.StringIO()
    stderr = io.StringIO()
    rt = CliRuntime(stdout=stdout, stderr=stderr, environ={})

    assert main(["completion", "zsh"], runtime=rt) == int(ExitCode.SUCCESS)
    assert stdout.getvalue().startswith("#compdef kslauncher\n")
    assert stderr.getvalue() == ""

    stdout2 = io.StringIO()
    stderr2 = io.StringIO()
    rt_env = CliRuntime(stdout=stdout2, stderr=stderr2, environ={"SHELL": "/usr/bin/fish"})
    assert main(["completion"], runtime=rt_env) == int(ExitCode.SUCCESS)
    assert "complete -c kslauncher -e" in stdout2.getvalue()
    assert stderr2.getvalue() == ""


def test_cli_completion_errors() -> None:
    stdout = io.StringIO()
    stderr = io.StringIO()
    rt_empty = CliRuntime(stdout=stdout, stderr=stderr, environ={})
    assert main(["completion"], runtime=rt_empty) == int(ExitCode.BAD_INPUT)
    assert stdout.getvalue() == ""
    assert "$SHELL is not set" in stderr.getvalue()

    stdout2 = io.StringIO()
    stderr2 = io.StringIO()
    rt_bad_env = CliRuntime(stdout=stdout2, stderr=stderr2, environ={"SHELL": "/bin/dash"})
    assert main(["completion"], runtime=rt_bad_env) == int(ExitCode.BAD_INPUT)
    assert "unsupported shell 'dash'" in stderr2.getvalue()

    stdout3 = io.StringIO()
    stderr3 = io.StringIO()
    rt_bad_arg = CliRuntime(stdout=stdout3, stderr=stderr3, environ={})
    assert main(["completion", "pwsh"], runtime=rt_bad_arg) == int(ExitCode.BAD_INPUT)
