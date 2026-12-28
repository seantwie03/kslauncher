"""Static shell completion generators (Bash, Zsh, Fish) derived from the CLI parser."""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, assert_never

from kslauncher.errors import BadInputError

Shell = Literal["bash", "zsh", "fish"]
SUPPORTED_SHELLS: tuple[Shell, ...] = ("bash", "zsh", "fish")
_SHELL_MAP: Mapping[str, Shell] = {
    "bash": "bash",
    "zsh": "zsh",
    "fish": "fish",
}

OptionValueKind = Literal["none", "choices", "fleet_file", "string"]
PositionalValueKind = Literal["choices", "vm_name", "string"]

_AWK_VM_PROGRAM = (
    "/^[[:space:]]*\\[[[:space:]]*vms\\./ {"
    " line = $0;"
    ' sub(/^[[:space:]]*\\[[[:space:]]*vms\\./, "", line);'
    ' sub(/[[:space:]]*\\].*$/, "", line);'
    ' sub(/\\..*$/, "", line);'
    ' gsub(/^["\\047[:space:]]+|["\\047[:space:]]+$/, "", line);'
    " if (line ~ /^[a-z0-9][a-z0-9-]*$/ && line ~ /[a-z]/ && !seen[line]++) print line "
    "}"
)

_NO_VALUE_ACTION_TYPES: tuple[type[argparse.Action], ...] = (
    argparse._StoreTrueAction,
    argparse._StoreFalseAction,
    argparse._StoreConstAction,
    argparse._AppendConstAction,
    argparse._CountAction,
    argparse._HelpAction,
    argparse._VersionAction,
)


@dataclass(frozen=True, slots=True, kw_only=True)
class OptionSpec:
    """Normalized description of a CLI option extracted from argparse."""

    flags: tuple[str, ...]
    help: str
    value_kind: OptionValueKind
    choices: tuple[str, ...]
    metavar: str


@dataclass(frozen=True, slots=True, kw_only=True)
class PositionalSpec:
    """Normalized description of a CLI positional argument extracted from argparse."""

    name: str
    help: str
    value_kind: PositionalValueKind
    choices: tuple[str, ...]
    optional: bool
    variadic: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class CommandSpec:
    """Normalized command tree node extracted from an argparse.ArgumentParser."""

    name: str
    help: str
    options: tuple[OptionSpec, ...]
    positionals: tuple[PositionalSpec, ...]
    subcommands: tuple[CommandSpec, ...]


def resolve_shell(
    shell_arg: str | None,
    *,
    environ: Mapping[str, str],
) -> Shell:
    """Return explicit SHELL_ARG or infer the target shell from ``$SHELL``."""
    if shell_arg is not None:
        return _parse_shell(shell_arg, source="argument")

    raw_env = environ.get("SHELL", "").strip()
    if not raw_env:
        supported = ", ".join(SUPPORTED_SHELLS)
        raise BadInputError(f"cannot infer shell ($SHELL is not set); pass one of: {supported}")
    return _parse_shell(Path(raw_env).name, source="$SHELL")


def _parse_shell(raw: str, *, source: str) -> Shell:
    shell = _SHELL_MAP.get(raw)
    if shell is None:
        supported = ", ".join(SUPPORTED_SHELLS)
        raise BadInputError(f"unsupported shell {raw!r} from {source}; pass one of: {supported}")
    return shell


def extract_command_spec(
    parser: argparse.ArgumentParser,
    *,
    name: str | None = None,
    help_text: str = "",
) -> CommandSpec:
    """Introspect PARSER into a typed CommandSpec tree."""
    cmd_name = parser.prog if name is None else name
    options: list[OptionSpec] = []
    positionals: list[PositionalSpec] = []
    subcommands: list[CommandSpec] = []

    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            help_by_name: dict[str, str] = {}
            for pseudo in action._choices_actions:
                if pseudo.dest and isinstance(pseudo.help, str):
                    help_by_name[pseudo.dest] = _clean_help(pseudo.help)
            for sub_name, sub_parser in action.choices.items():
                if isinstance(sub_name, str) and isinstance(sub_parser, argparse.ArgumentParser):
                    subcommands.append(
                        extract_command_spec(
                            sub_parser,
                            name=sub_name,
                            help_text=help_by_name.get(sub_name, ""),
                        )
                    )
            continue

        if action.help == argparse.SUPPRESS:
            continue

        if action.option_strings:
            options.append(_extract_option_spec(action))
        else:
            positionals.append(_extract_positional_spec(action))

    return CommandSpec(
        name=cmd_name,
        help=_clean_help(help_text),
        options=tuple(options),
        positionals=tuple(positionals),
        subcommands=tuple(subcommands),
    )


def _extract_option_spec(action: argparse.Action) -> OptionSpec:
    flags = tuple(action.option_strings)
    takes_value = action.nargs != 0 and not isinstance(action, _NO_VALUE_ACTION_TYPES)
    choices = tuple(str(c) for c in action.choices) if action.choices is not None else ()

    value_kind: OptionValueKind
    if not takes_value:
        value_kind = "none"
    elif choices:
        value_kind = "choices"
    elif "--fleet" in flags:
        value_kind = "fleet_file"
    else:
        value_kind = "string"

    metavar = _option_metavar(action, value_kind=value_kind)
    return OptionSpec(
        flags=flags,
        help=_clean_help(action.help),
        value_kind=value_kind,
        choices=choices,
        metavar=metavar,
    )


def _option_metavar(action: argparse.Action, *, value_kind: OptionValueKind) -> str:
    if value_kind == "fleet_file":
        return "file"
    if isinstance(action.metavar, str) and action.metavar:
        return action.metavar.lower()
    if action.dest:
        return action.dest.lower()
    return "value"


def _extract_positional_spec(action: argparse.Action) -> PositionalSpec:
    choices = tuple(str(c) for c in action.choices) if action.choices is not None else ()
    metavar = action.metavar if isinstance(action.metavar, str) and action.metavar else action.dest
    optional = action.nargs in ("?", "*")
    variadic = action.nargs in ("*", "+")
    value_kind: PositionalValueKind
    if choices:
        value_kind = "choices"
    elif metavar == "vm":
        value_kind = "vm_name"
    else:
        value_kind = "string"
    return PositionalSpec(
        name=metavar,
        help=_clean_help(action.help),
        value_kind=value_kind,
        choices=choices,
        optional=optional,
        variadic=variadic,
    )


def _clean_help(raw: str | None) -> str:
    if not raw or raw == argparse.SUPPRESS:
        return ""
    return " ".join(raw.split())


def generate_completion(parser: argparse.ArgumentParser, shell: Shell) -> str:
    """Generate a static completion script for SHELL from PARSER."""
    root = extract_command_spec(parser)
    match shell:
        case "bash":
            return _render_bash(root)
        case "zsh":
            return _render_zsh(root)
        case "fish":
            return _render_fish(root)
        case _:
            assert_never(shell)


# ---------------------------------------------------------------------------
# Bash generator
# ---------------------------------------------------------------------------


def _collect_value_flags(spec: CommandSpec) -> tuple[str, ...]:
    flags: list[str] = []
    seen: set[str] = set()

    def _walk(node: CommandSpec) -> None:
        for opt in node.options:
            if opt.value_kind != "none":
                for flag in opt.flags:
                    if flag not in seen:
                        seen.add(flag)
                        flags.append(flag)
        for sub in node.subcommands:
            _walk(sub)

    _walk(spec)
    return tuple(flags)


def _collect_command_nodes(
    spec: CommandSpec,
    path: tuple[str, ...] = (),
) -> list[tuple[tuple[str, ...], CommandSpec]]:
    nodes: list[tuple[tuple[str, ...], CommandSpec]] = [(path, spec)]
    for sub in spec.subcommands:
        nodes.extend(_collect_command_nodes(sub, (*path, sub.name)))
    return nodes


def _has_vm_positionals(nodes: list[tuple[tuple[str, ...], CommandSpec]]) -> bool:
    return any(pos.value_kind == "vm_name" for _, node in nodes for pos in node.positionals)


def _render_bash(root: CommandSpec) -> str:
    prog = root.name
    fn = f"_{_shell_ident(prog)}"
    value_flags = _collect_value_flags(root)
    value_flag_pattern = "|".join(value_flags)
    nodes = _collect_command_nodes(root)
    has_vms = _has_vm_positionals(nodes)

    # Subcommand transition rules for walking COMP_WORDS.
    transition_cases: list[str] = []
    for path, node in nodes:
        if not node.subcommands:
            continue
        key = ":".join(path)
        child_pat = "|".join(sub.name for sub in node.subcommands)
        next_expr = '"$word"' if not path else f'"{key}:${{word}}"'
        transition_cases.extend(
            [
                f'            "{key}")',
                f'                case "$word" in {child_pat}) cmd_path={next_expr} ;; esac',
                "                ;;",
            ]
        )

    # Per-command completion branches.
    completion_cases: list[str] = []
    for path, node in nodes:
        key = ":".join(path)
        all_flags = " ".join(flag for opt in node.options for flag in opt.flags)
        sub_names = " ".join(sub.name for sub in node.subcommands)

        completion_cases.append(f'        "{key}")')

        # Option value completion (for --opt <val> and --opt=<val>).
        value_opts = [opt for opt in node.options if opt.value_kind != "none"]
        if value_opts:
            completion_cases.append('            if [[ -n "$opt_for_val" ]]; then')
            completion_cases.append('                case "$opt_for_val" in')
            for opt in value_opts:
                pat = "|".join(opt.flags)
                completion_cases.append(f"                    {pat})")
                if opt.value_kind == "fleet_file":
                    completion_cases.append(
                        f'                        {fn}_complete_fleet_files "$val_cur" "$val_prefix"'
                    )
                elif opt.value_kind == "choices":
                    choices_str = " ".join(opt.choices)
                    completion_cases.append(
                        f"                        {fn}_complete_words "
                        f'"{choices_str}" "$val_cur" "$val_prefix"'
                    )
                else:
                    completion_cases.append("                        COMPREPLY=()")
                completion_cases.append("                        return 0")
                completion_cases.append("                        ;;")
            completion_cases.append("                esac")
            completion_cases.append("            fi")

        completion_cases.append('            if [[ "$cur" == -* ]]; then')
        completion_cases.append(
            f'                COMPREPLY=($(compgen -W "{all_flags}" -- "$cur"))'
        )
        completion_cases.append("                return 0")
        completion_cases.append("            fi")

        if sub_names:
            completion_cases.append(
                f'            COMPREPLY=($(compgen -W "{sub_names}" -- "$cur"))'
            )
        elif node.positionals and node.positionals[0].value_kind == "choices":
            pos_choices = " ".join(node.positionals[0].choices)
            if node.positionals[0].variadic:
                completion_cases.append(
                    f'            COMPREPLY=($(compgen -W "{pos_choices}" -- "$cur"))'
                )
            else:
                completion_cases.append("            if [[ $pos_count -eq 0 ]]; then")
                completion_cases.append(
                    f'                COMPREPLY=($(compgen -W "{pos_choices}" -- "$cur"))'
                )
                completion_cases.append("            fi")
        elif node.positionals and node.positionals[0].value_kind == "vm_name":
            if node.positionals[0].variadic:
                completion_cases.append(
                    f'            {fn}_complete_vms "$cur" "$fleet_arg" '
                    '${used_pos[@]+"${used_pos[@]}"}'
                )
            else:
                completion_cases.append("            if [[ $pos_count -eq 0 ]]; then")
                completion_cases.append(f'                {fn}_complete_vms "$cur" "$fleet_arg"')
                completion_cases.append("            fi")
        else:
            completion_cases.append("            COMPREPLY=()")

        completion_cases.append("            return 0")
        completion_cases.append("            ;;")

    lines = [
        f"# Bash completion for {prog} (generated by `{prog} completion bash`).",
        "",
        f"{fn}_complete_words() {{",
        '    local words_str="$1"',
        '    local cur="$2"',
        '    local prefix="$3"',
        "    local -a matches=()",
        "    local item",
        "    while IFS= read -r item; do",
        '        [[ -n "$item" ]] && matches+=("${prefix}${item}")',
        '    done < <(compgen -W "$words_str" -- "$cur" || true)',
        '    COMPREPLY=("${matches[@]}")',
        "}",
        "",
        f"{fn}_complete_fleet_files() {{",
        '    local cur="$1"',
        '    local prefix="$2"',
        "    local -a matches=()",
        "    local item",
        "    while IFS= read -r item; do",
        '        [[ -n "$item" ]] && matches+=("${prefix}${item}")',
        '    done < <(compgen -d -- "$cur" || true)',
        "    while IFS= read -r item; do",
        '        [[ -n "$item" && ! -d "$item" ]] && matches+=("${prefix}${item}")',
        "    done < <(compgen -f -X '!*kslauncher.toml' -- \"$cur\" || true)",
        '    COMPREPLY=("${matches[@]}")',
        '    if [[ -z "$prefix" ]]; then',
        "        compopt -o filenames 2>/dev/null || true",
        "    fi",
        "}",
        "",
    ]

    if has_vms:
        lines.extend(
            [
                f"{fn}_complete_vms() {{",
                '    local cur="$1"',
                '    local fleet_arg="$2"',
                "    shift 2",
                '    local -a used=("$@")',
                '    local cfg=""',
                '    if [[ -n "$fleet_arg" ]]; then',
                '        if [[ "$fleet_arg" == "~/"* ]]; then',
                '            fleet_arg="${HOME}/${fleet_arg#~/}"',
                "        fi",
                '        [[ -f "$fleet_arg" ]] && cfg="$fleet_arg"',
                "    else",
                "        local -a found=()",
                "        local f",
                "        for f in *kslauncher.toml; do",
                '            [[ -f "$f" ]] && found+=("$f")',
                "        done",
                "        if [[ ${#found[@]} -eq 1 ]]; then",
                '            cfg="${found[0]}"',
                "        fi",
                "    fi",
                '    [[ -n "$cfg" ]] || return 0',
                "    local -a candidates=()",
                "    local vm u skip",
                "    while IFS= read -r vm; do",
                '        [[ -n "$vm" ]] || continue',
                "        skip=0",
                "        if [[ ${#used[@]} -gt 0 ]]; then",
                '            for u in "${used[@]}"; do',
                '                if [[ "$u" == "$vm" ]]; then',
                "                    skip=1",
                "                    break",
                "                fi",
                "            done",
                "        fi",
                "        if [[ $skip -eq 0 ]]; then",
                '            candidates+=("$vm")',
                "        fi",
                f"    done < <(awk '{_AWK_VM_PROGRAM}' \"$cfg\" 2>/dev/null || true)",
                "    if [[ ${#candidates[@]} -gt 0 ]]; then",
                '        local words_str="${candidates[*]}"',
                f'        {fn}_complete_words "$words_str" "$cur" ""',
                "    fi",
                "}",
                "",
            ]
        )

    lines.extend(
        [
            f"{fn}() {{",
            '    local cur="${COMP_WORDS[COMP_CWORD]}"',
            '    local prev=""',
            '    local prev2=""',
            "    if [[ $COMP_CWORD -ge 1 ]]; then",
            '        prev="${COMP_WORDS[COMP_CWORD-1]}"',
            "    fi",
            "    if [[ $COMP_CWORD -ge 2 ]]; then",
            '        prev2="${COMP_WORDS[COMP_CWORD-2]}"',
            "    fi",
            "",
            '    local cmd_path=""',
            '    local fleet_arg=""',
            "    local -a used_pos=()",
            "    local pos_count=0",
            "    local end_opts=0",
            "    local skip_next=0",
            "    local i word",
            "    for ((i = 1; i < COMP_CWORD; i++)); do",
            '        word="${COMP_WORDS[i]}"',
            "        if [[ $skip_next -eq 1 ]]; then",
            "            skip_next=0",
            "            continue",
            "        fi",
            "        if [[ $end_opts -eq 0 ]]; then",
            '            if [[ "$word" == "--" ]]; then',
            "                end_opts=1",
            "                continue",
            "            fi",
            '            if [[ "$word" == --fleet=* ]]; then',
            '                fleet_arg="${word#--fleet=}"',
            "                continue",
            "            fi",
        ]
    )

    if value_flag_pattern:
        lines.extend(
            [
                '            case "$word" in',
                f"                {value_flag_pattern})",
                '                    if [[ $((i + 1)) -lt $COMP_CWORD && "${COMP_WORDS[i+1]}" == "=" ]]; then',
                '                        if [[ "$word" == "--fleet" && $((i + 2)) -lt $COMP_CWORD ]]; then',
                '                            fleet_arg="${COMP_WORDS[i+2]}"',
                "                        fi",
                "                        i=$((i + 2))",
                "                    else",
                '                        if [[ "$word" == "--fleet" && $((i + 1)) -lt $COMP_CWORD ]]; then',
                '                            fleet_arg="${COMP_WORDS[i+1]}"',
                "                        fi",
                "                        skip_next=1",
                "                    fi",
                "                    continue",
                "                    ;;",
                "            esac",
            ]
        )

    lines.extend(
        [
            '            if [[ "$word" == -* ]]; then',
            "                continue",
            "            fi",
            "        fi",
            '        local prev_path="$cmd_path"',
            '        case "$cmd_path" in',
            *transition_cases,
            "        esac",
            '        if [[ "$cmd_path" == "$prev_path" ]]; then',
            '            used_pos+=("$word")',
            "            pos_count=$((pos_count + 1))",
            "        fi",
            "    done",
            "",
            '    local opt_for_val=""',
            '    local val_cur="$cur"',
            '    local val_prefix=""',
            "    if [[ $end_opts -eq 0 ]]; then",
        ]
    )

    if value_flag_pattern:
        lines.extend(
            [
                '        if [[ "$prev" == "=" ]]; then',
                '            case "$prev2" in',
                f"                {value_flag_pattern})",
                '                    opt_for_val="$prev2"',
                "                    ;;",
                "            esac",
                "        else",
                '            case "$prev" in',
                f"                {value_flag_pattern})",
                '                    opt_for_val="$prev"',
                "                    ;;",
                "            esac",
                "        fi",
                '        if [[ -z "$opt_for_val" && "$cur" == --*=* ]]; then',
                '            local opt_part="${cur%%=*}"',
                '            case "$opt_part" in',
                f"                {value_flag_pattern})",
                '                    opt_for_val="$opt_part"',
                '                    val_cur="${cur#*=}"',
                '                    val_prefix="${opt_part}="',
                "                    ;;",
                "            esac",
                "        fi",
            ]
        )

    lines.extend(
        [
            "    fi",
            "",
            "    COMPREPLY=()",
            '    case "$cmd_path" in',
            *completion_cases,
            "    esac",
            "}",
            "",
            f"complete -F {fn} {prog}",
            "",
        ]
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Zsh generator
# ---------------------------------------------------------------------------


def _render_zsh(root: CommandSpec) -> str:
    prog = root.name
    root_fn = f"_{_shell_ident(prog)}"
    nodes = _collect_command_nodes(root)
    has_vms = _has_vm_positionals(nodes)

    lines = [
        f"#compdef {prog}",
        f"# Zsh completion for {prog} (generated by `{prog} completion zsh`).",
        "",
    ]

    if has_vms:
        lines.extend(
            [
                f"{root_fn}_vms() {{",
                '    local fleet_arg="${(Q)opt_args[--fleet]:-}"',
                '    local cfg=""',
                '    if [[ -n "$fleet_arg" ]]; then',
                '        fleet_arg="${fleet_arg/#\\~\\//$HOME/}"',
                '        [[ -f "$fleet_arg" ]] && cfg="$fleet_arg"',
                "    else",
                "        local -a found",
                "        found=(*kslauncher.toml(N.))",
                "        if (( ${#found} == 1 )); then",
                '            cfg="$found[1]"',
                "        fi",
                "    fi",
                '    [[ -n "$cfg" ]] || return 0',
                "    local -a vms used",
                f'    vms=(${{(f)"$(awk \'{_AWK_VM_PROGRAM}\' "$cfg" 2>/dev/null)"}})',
                "    used=(${words[2,CURRENT-1]})",
                "    vms=(${vms:|used})",
                "    (( ${#vms} )) && compadd -a vms",
                "}",
                "",
            ]
        )

    for path, node in nodes:
        fn = root_fn if not path else f"{root_fn}_{'_'.join(_shell_ident(p) for p in path)}"
        lines.extend(_render_zsh_function(fn, root_fn, path, node))
        lines.append("")

    lines.extend(
        [
            f'if [ "$funcstack[1]" = "{root_fn}" ]; then',
            f'    {root_fn} "$@"',
            "elif (( $+functions[compdef] )); then",
            f"    compdef {root_fn} {prog}",
            "fi",
            "",
        ]
    )
    return "\n".join(lines)


def _render_zsh_function(
    fn: str,
    root_fn: str,
    path: tuple[str, ...],
    node: CommandSpec,
) -> list[str]:
    arg_specs = [_format_zsh_option(opt) for opt in node.options]

    if node.subcommands:
        arg_specs.append("'1:command:->cmds'")
        arg_specs.append("'*::arg:->args'")
        lines = [
            f"{fn}() {{",
            "    local context state state_descr line",
            "    typeset -A opt_args",
            "",
            "    _arguments -C \\",
        ]
        lines.extend(_indent_zsh_arg_specs(arg_specs))
        lines.extend(
            [
                "",
                '    case "$state" in',
                "        cmds)",
                "            local -a commands",
                "            commands=(",
            ]
        )
        for sub in node.subcommands:
            desc = _zsh_escape_describe(sub.help)
            lines.append(f"                '{sub.name}:{desc}'")
        label = _zsh_escape_single_quote(f"{node.name} command")
        lines.extend(
            [
                "            )",
                f"            _describe -t commands '{label}' commands",
                "            ;;",
                "        args)",
                '            case "$line[1]" in',
            ]
        )
        for sub in node.subcommands:
            sub_fn = f"{root_fn}_{'_'.join(_shell_ident(p) for p in (*path, sub.name))}"
            lines.append(f"                {sub.name}) {sub_fn} ;;")
        lines.extend(
            [
                "            esac",
                "            ;;",
                "    esac",
                "}",
            ]
        )
        return lines

    has_vm_pos = any(pos.value_kind == "vm_name" for pos in node.positionals)
    for idx, pos in enumerate(node.positionals, start=1):
        arg_specs.append(_format_zsh_positional(pos, index=idx, root_fn=root_fn))

    lines = [f"{fn}() {{"]
    if has_vm_pos:
        lines.extend(
            [
                "    local context state state_descr line",
                "    typeset -A opt_args",
                "",
            ]
        )
    lines.append("    _arguments \\")
    lines.extend(_indent_zsh_arg_specs(arg_specs))
    lines.append("}")
    return lines


def _indent_zsh_arg_specs(specs: list[str]) -> list[str]:
    result: list[str] = []
    for i, spec in enumerate(specs):
        suffix = " \\" if i < len(specs) - 1 else ""
        result.append(f"        {spec}{suffix}")
    return result


def _format_zsh_option(opt: OptionSpec) -> str:
    desc = _zsh_escape_arg_desc(opt.help)
    eq = "=" if opt.value_kind != "none" else ""
    value_suffix = _format_zsh_option_value(opt)

    if len(opt.flags) == 1:
        flag = opt.flags[0]
        return f"'{flag}{eq}[{desc}]{value_suffix}'"

    exclusions = " ".join(opt.flags)
    brace = ",".join(opt.flags)
    return f"'({exclusions})'{{{brace}}}'{eq}[{desc}]{value_suffix}'"


def _format_zsh_option_value(opt: OptionSpec) -> str:
    if opt.value_kind == "none":
        return ""
    if opt.value_kind == "fleet_file":
        return ':file:_files -g "*kslauncher.toml"'
    if opt.value_kind == "choices":
        choices = " ".join(opt.choices)
        return f":{opt.metavar}:({choices})"
    return f":{opt.metavar}:"


def _format_zsh_positional(pos: PositionalSpec, *, index: int, root_fn: str) -> str:
    if pos.value_kind == "choices":
        action = f"({' '.join(pos.choices)})"
    elif pos.value_kind == "vm_name":
        action = f"{root_fn}_vms"
    else:
        action = ""
    if pos.variadic:
        return f"'*:{pos.name}:{action}'"
    if pos.optional:
        return f"'{index}::{pos.name}:{action}'"
    return f"'{index}:{pos.name}:{action}'"


def _zsh_escape_single_quote(text: str) -> str:
    return text.replace("'", "'\\''")


def _zsh_escape_describe(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace(":", "\\:")
    return _zsh_escape_single_quote(escaped)


def _zsh_escape_arg_desc(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]").replace(":", "\\:")
    return _zsh_escape_single_quote(escaped)


# ---------------------------------------------------------------------------
# Fish generator
# ---------------------------------------------------------------------------


def _render_fish(root: CommandSpec) -> str:
    prog = root.name
    ident = _shell_ident(prog)
    value_flags = _collect_value_flags(root)
    nodes = _collect_command_nodes(root)
    has_vms = _has_vm_positionals(nodes)

    lines = [
        f"# Fish completion for {prog} (generated by `{prog} completion fish`).",
        "",
        f"function __{ident}_cmd_tokens",
        "    set -l tokens (commandline -opc)",
        "    set -e tokens[1]",
        "    set -l cmd",
        "    set -l skip_next 0",
        "    set -l end_opts 0",
        "    for tok in $tokens",
        "        if test $skip_next -eq 1",
        "            set skip_next 0",
        "            continue",
        "        end",
        "        if test $end_opts -eq 0",
        '            if test "$tok" = "--"',
        "                set end_opts 1",
        "                continue",
        "            end",
        "            switch $tok",
    ]

    if value_flags:
        lines.extend(
            [
                f"                case {' '.join(value_flags)}",
                "                    set skip_next 1",
                "                    continue",
            ]
        )

    lines.extend(
        [
            "                case '-*'",
            "                    continue",
            "            end",
            "        end",
            "        set -a cmd $tok",
            "    end",
            "    if test (count $cmd) -gt 0",
            "        printf '%s\\n' $cmd",
            "    end",
            "end",
            "",
            f"function __{ident}_at_cmd",
            f"    set -l cmd (__{ident}_cmd_tokens)",
            "    if test (count $cmd) -ne (count $argv)",
            "        return 1",
            "    end",
            "    if test (count $argv) -eq 0",
            "        return 0",
            "    end",
            "    for i in (seq (count $argv))",
            '        if test "$cmd[$i]" != "$argv[$i]"',
            "            return 1",
            "        end",
            "    end",
            "    return 0",
            "end",
            "",
            f"function __{ident}_in_cmd",
            f"    set -l cmd (__{ident}_cmd_tokens)",
            "    if test (count $cmd) -lt (count $argv)",
            "        return 1",
            "    end",
            "    for i in (seq (count $argv))",
            '        if test "$cmd[$i]" != "$argv[$i]"',
            "            return 1",
            "        end",
            "    end",
            "    return 0",
            "end",
            "",
        ]
    )

    if has_vms:
        lines.extend(
            [
                f"function __{ident}_fleet_arg",
                "    set -l tokens (commandline -opc)",
                "    set -e tokens[1]",
                "    set -l expect_fleet 0",
                '    set -l fleet ""',
                "    for tok in $tokens",
                "        if test $expect_fleet -eq 1",
                "            set fleet $tok",
                "            set expect_fleet 0",
                "            continue",
                "        end",
                '        if test "$tok" = "--"',
                "            break",
                "        end",
                '        if test "$tok" = "--fleet"',
                "            set expect_fleet 1",
                "        else if string match -q -- '--fleet=*' $tok",
                "            set fleet (string replace -- '--fleet=' '' $tok)",
                "        end",
                "    end",
                '    if test -n "$fleet"',
                "        printf '%s\\n' $fleet",
                "    end",
                "end",
                "",
                f"function __{ident}_vms",
                f"    set -l fleet_arg (__{ident}_fleet_arg)",
                '    set -l cfg ""',
                '    if test -n "$fleet_arg"',
                "        set fleet_arg (string replace -r '^~/' \"$HOME/\" -- $fleet_arg)",
                '        if test -f "$fleet_arg"',
                '            set cfg "$fleet_arg"',
                "        end",
                "    else",
                "        set -l found",
                "        for f in *kslauncher.toml",
                '            if test -f "$f"',
                "                set -a found $f",
                "            end",
                "        end",
                "        if test (count $found) -eq 1",
                "            set cfg $found[1]",
                "        end",
                "    end",
                '    if test -z "$cfg"',
                "        return 0",
                "    end",
                f"    set -l used (__{ident}_cmd_tokens)",
                "    if test (count $argv) -ge 1",
                "        set -l skip $argv[1]",
                "        if test (count $used) -gt $skip",
                "            set used $used[(math $skip + 1)..-1]",
                "        else",
                "            set used",
                "        end",
                "    end",
                f"    for vm in (awk '{_AWK_VM_PROGRAM}' \"$cfg\" 2>/dev/null)",
                "        if not contains -- $vm $used",
                "            printf '%s\\n' $vm",
                "        end",
                "    end",
                "end",
                "",
            ]
        )

    lines.append(f"complete -c {prog} -e")

    for path, node in nodes:
        path_args = f" {' '.join(path)}" if path else ""
        cond_at = f"__{ident}_at_cmd{path_args}"
        cond_in = cond_at if (not path or node.subcommands) else f"__{ident}_in_cmd{path_args}"

        lines.append("")
        header = prog if not path else f"{prog} {' '.join(path)}"
        lines.append(f"# {header}")

        for opt in node.options:
            lines.append(_format_fish_option(prog, cond=cond_in, opt=opt))

        for sub in node.subcommands:
            desc = _fish_escape(sub.help)
            desc_part = f" -d '{desc}'" if desc else ""
            lines.append(f"complete -c {prog} -n '{cond_at}' -f -a '{sub.name}'{desc_part}")

        if not node.subcommands and node.positionals:
            pos = node.positionals[0]
            pos_cond = cond_in if pos.variadic else cond_at
            if pos.value_kind == "choices":
                choices_str = " ".join(pos.choices)
                desc = _fish_escape(pos.help)
                desc_part = f" -d '{desc}'" if desc else ""
                lines.append(f"complete -c {prog} -n '{pos_cond}' -f -a '{choices_str}'{desc_part}")
            elif pos.value_kind == "vm_name":
                depth = len(path)
                lines.append(f"complete -c {prog} -n '{pos_cond}' -f -a '(__{ident}_vms {depth})'")

    lines.append("")
    return "\n".join(lines)


def _format_fish_option(prog: str, *, cond: str, opt: OptionSpec) -> str:
    parts = [f"complete -c {prog} -n '{cond}'"]
    for flag in opt.flags:
        if flag.startswith("--"):
            parts.append(f"-l {flag[2:]}")
        elif flag.startswith("-") and len(flag) == 2:
            parts.append(f"-s {flag[1]}")

    if opt.value_kind == "none":
        parts.append("-f")
    elif opt.value_kind == "choices":
        parts.append(f"-r -f -a '{' '.join(opt.choices)}'")
    elif opt.value_kind == "fleet_file":
        parts.append("-r -f -k -a '(__fish_complete_suffix kslauncher.toml)'")
    else:
        parts.append("-r -f")

    desc = _fish_escape(opt.help)
    if desc:
        parts.append(f"-d '{desc}'")
    return " ".join(parts)


def _fish_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("'", "\\'")


def _shell_ident(name: str) -> str:
    return "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in name)
