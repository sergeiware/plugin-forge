"""The plugin-forge command line."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from plugin_forge import __version__
from plugin_forge.build import build, check
from plugin_forge.config import load_config
from plugin_forge.errors import ForgeError
from plugin_forge.explain import explain, list_bundles, list_components, list_surfaces
from plugin_forge.install import (
    install_generation,
    list_generations,
    rollback_generation,
)
from plugin_forge.registry import Registry

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_PARTIAL = 3


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="plugin-forge",
        description="Generate plugins, skills and MCP servers for every AI client "
        "from one source.",
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--config", type=Path, default=Path("forge.toml"), help="forge.toml to read"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("build", "build every selected bundle for every selected surface"),
        ("check", "compare a fresh build with an output directory; write nothing"),
    ):
        command = commands.add_parser(name, parents=[common], help=text)
        command.add_argument("--surface", action="append", default=[])
        command.add_argument("--bundle", action="append", default=[])
        if name == "build":
            command.add_argument("--out", type=Path, required=True)
        else:
            command.add_argument("--against", type=Path, required=True)
    install_cmd = commands.add_parser(
        "install", help="install a built generation with ownership receipts"
    )
    install_cmd.add_argument("--generation", type=Path, required=True)
    install_cmd.add_argument("--target", type=Path, required=True)
    install_cmd.add_argument("--state", type=Path, required=True)
    install_cmd.add_argument("--surface", action="append", default=[])
    install_cmd.add_argument("--dry-run", action="store_true")
    rollback_cmd = commands.add_parser(
        "rollback", help="roll back installed targets to the previous generation"
    )
    rollback_cmd.add_argument("--state", type=Path, required=True)
    listing = commands.add_parser(
        "list", parents=[common], help="list what forge.toml or state holds"
    )
    listing.add_argument(
        "what", choices=("surfaces", "bundles", "components", "generations")
    )
    listing.add_argument("--state", type=Path, default=None)
    why = commands.add_parser(
        "explain", parents=[common], help="say why a component reaches a surface or not"
    )
    why.add_argument("component")
    why.add_argument("--surface", required=True)
    commands.add_parser("version", help="print the version; touches nothing")
    return parser


def _report(rendered) -> None:
    for note in rendered.notes:
        print(note)
    for diagnostic in rendered.refused:
        print(diagnostic.format(), file=sys.stderr)


def _build(args) -> int:
    config = load_config(args.config)
    rendered, changes = build(config, args.out, tuple(args.surface), tuple(args.bundle))
    _report(rendered)
    for key in rendered.built:
        print(f"built {key}")
    for path in changes.written:
        print(f"wrote {path}")
    for path in changes.removed:
        print(f"removed {path}")
    if not changes.written and not changes.removed:
        print(f"no change: {changes.unchanged} files unchanged in {args.out}")
    else:
        print(
            f"{len(changes.written)} written, {len(changes.removed)} removed, "
            f"{changes.unchanged} unchanged in {args.out}"
        )
    return EXIT_PARTIAL if rendered.refused else EXIT_OK


def _check(args) -> int:
    config = load_config(args.config)
    rendered, differences = check(
        config, args.against, tuple(args.surface), tuple(args.bundle)
    )
    _report(rendered)
    for line in differences:
        print(f"differs: {line}")
    if differences:
        print(f"{len(differences)} paths differ from a fresh build in {args.against}")
        return EXIT_ERROR
    print(
        f"{args.against} matches a fresh build of {', '.join(rendered.built) or 'nothing'}"
    )
    return EXIT_PARTIAL if rendered.refused else EXIT_OK


def _install(args) -> int:
    result = install_generation(
        args.generation,
        args.target,
        args.state,
        tuple(args.surface),
        dry_run=args.dry_run,
    )
    if result.recovered_journal:
        print("recovered interrupted journal before applying")
    prefix = "would write" if result.dry_run else "installed"
    for path in result.written:
        print(f"{prefix} {path}")
    for path in result.removed:
        print(f"{'would remove' if result.dry_run else 'removed'} {path}")
    print(
        f"generation {result.generation}: {len(result.written)} written, "
        f"{len(result.removed)} removed, {result.unchanged} unchanged"
    )
    return EXIT_OK


def _rollback(args) -> int:
    result = rollback_generation(args.state)
    if result.recovered_journal:
        print("recovered interrupted journal before rolling back")
    for path in result.written:
        print(f"restored {path}")
    for path in result.removed:
        print(f"removed {path}")
    print(
        f"rolled back to {result.generation} (previous: {result.previous}): "
        f"{len(result.written)} restored, {len(result.removed)} removed, "
        f"{result.unchanged} unchanged"
    )
    return EXIT_OK


def _list(args) -> int:
    if args.what == "generations":
        if args.state is None:
            print("error: --state is required for list generations", file=sys.stderr)
            return EXIT_ERROR
        rows = ["GENERATION\tROLE\tFILES", *list_generations(args.state)]
        for line in _aligned(rows):
            print(line)
        return EXIT_OK
    config = load_config(args.config)
    if args.what == "surfaces":
        rows = ["SURFACE\tSTATE\tPROVIDER", *list_surfaces(config, Registry.discover())]
    elif args.what == "bundles":
        rows = ["BUNDLE\tSURFACES\tCOMPONENTS", *list_bundles(config)]
    else:
        rows = ["KIND\tPATH\tBUNDLES", *list_components(config)]
    for line in _aligned(rows):
        print(line)
    return EXIT_OK


def _aligned(rows: list[str]) -> list[str]:
    """Pad each tab-separated column to its widest cell, two spaces apart."""
    cells = [row.split("\t") for row in rows]
    widths = [max(len(row[i]) for row in cells) for i in range(len(cells[0]))]
    return [
        "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip()
        for row in cells
    ]


def _explain(args) -> int:
    config = load_config(args.config)
    reaches, lines = explain(config, Registry.discover(), args.component, args.surface)
    for line in lines:
        print(line)
    return EXIT_OK if reaches else EXIT_ERROR


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "version":
        print(f"plugin-forge {__version__}")
        return EXIT_OK
    handlers = {
        "build": _build,
        "check": _check,
        "install": _install,
        "rollback": _rollback,
        "list": _list,
        "explain": _explain,
    }
    try:
        return handlers[args.command](args)
    except ForgeError as error:
        for diagnostic in error.diagnostics:
            print(diagnostic.format(), file=sys.stderr)
        return EXIT_ERROR
