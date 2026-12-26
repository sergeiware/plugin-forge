"""``forge.toml``: the consumer's bundles, surfaces and overlays, every key checked."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from plugin_forge.errors import refuse
from plugin_forge.source import normalize

SCHEMA_VERSION = 1
_FORGE_KEYS = {"schema_version", "source_root", "overlay_dir"}
_SURFACE_KEYS = {"enabled"}
_BUNDLE_LISTS = ("skills", "agents", "mcp_servers", "hooks", "surfaces")
_BUNDLE_TEXT = ("description", "version", "license", "author")
_BUNDLE_KEYS = {*_BUNDLE_LISTS, *_BUNDLE_TEXT, "overlay", "files"}
_TOP_KEYS = {"forge", "surfaces", "bundles"}


@dataclass(frozen=True)
class SurfaceConfig:
    id: str
    enabled: bool


@dataclass(frozen=True)
class BundleConfig:
    name: str
    description: str
    version: str
    license: str
    author: str
    skills: tuple[PurePosixPath, ...]
    agents: tuple[PurePosixPath, ...]
    mcp_servers: tuple[PurePosixPath, ...]
    hooks: tuple[PurePosixPath, ...]
    surfaces: tuple[str, ...]
    overlay: dict[str, dict] = field(default_factory=dict)
    files: dict[PurePosixPath, PurePosixPath] = field(default_factory=dict)

    def component_paths(self) -> list[tuple[str, PurePosixPath]]:
        return [
            *(("skill", path) for path in self.skills),
            *(("agent", path) for path in self.agents),
            *(("mcp-server", path) for path in self.mcp_servers),
            *(("hook", path) for path in self.hooks),
        ]


@dataclass(frozen=True)
class ForgeConfig:
    path: Path
    source_root: Path
    overlay_dir: Path | None
    surfaces: dict[str, SurfaceConfig]
    bundles: dict[str, BundleConfig]

    def enabled(self, surface: str) -> bool:
        config = self.surfaces.get(surface)
        return config is not None and config.enabled


def _unknown(table: dict, allowed: set[str], where: str, origin: str) -> None:
    for key in sorted(table):
        if key not in allowed:
            raise refuse(
                "forge-toml-known-keys",
                "forge.toml",
                origin,
                f"unknown key {key!r} in {where}",
                f"remove it; {where} takes {', '.join(sorted(allowed))}",
                detail=where,
            )


def _table(value: object, where: str, origin: str) -> dict:
    if not isinstance(value, dict):
        raise refuse(
            "forge-toml-shape",
            "forge.toml",
            origin,
            f"{where} is not a table",
            f"write {where} as a TOML table",
            detail=where,
        )
    return value


def _text(table: dict, key: str, where: str, origin: str, default: str = "") -> str:
    value = table.get(key, default)
    if not isinstance(value, str):
        raise refuse(
            "forge-toml-shape",
            "forge.toml",
            origin,
            f"{where}.{key} is not a string",
            f"write {where}.{key} as a quoted string",
            detail=where,
        )
    return value


def _paths(table: dict, key: str, where: str, origin: str) -> tuple[PurePosixPath, ...]:
    value = table.get(key, [])
    if not isinstance(value, list):
        raise refuse(
            "forge-toml-shape",
            "forge.toml",
            origin,
            f"{where}.{key} is not a list",
            f"write {where}.{key} as a list of relative paths",
            detail=where,
        )
    return tuple(
        normalize(item, component=f"{where}.{key}", origin=origin) for item in value
    )


def _bundle(name: str, raw: object, origin: str) -> BundleConfig:
    where = f"[bundles.{name}]"
    table = _table(raw, where, origin)
    _unknown(table, _BUNDLE_KEYS, where, origin)
    surfaces = table.get("surfaces", [])
    if not isinstance(surfaces, list) or not all(
        isinstance(item, str) for item in surfaces
    ):
        raise refuse(
            "forge-toml-shape",
            "forge.toml",
            origin,
            f"{where}.surfaces is not a list of surface ids",
            "list the surface ids this bundle is built for",
            detail=where,
        )
    overlay = _table(table.get("overlay", {}), f"{where}.overlay", origin)
    for surface, value in overlay.items():
        _table(value, f"[bundles.{name}.overlay.{surface}]", origin)
    raw_files = _table(table.get("files", {}), f"{where}.files", origin)
    files: dict[PurePosixPath, PurePosixPath] = {}
    for dst_raw, src_raw in sorted(raw_files.items()):
        if not isinstance(src_raw, str):
            raise refuse(
                "forge-toml-shape",
                "forge.toml",
                origin,
                f"{where}.files.{dst_raw} is not a string",
                f"write {where}.files.{dst_raw} as a quoted relative path",
                detail=f"{where}.files",
            )
        dst = normalize(dst_raw, component=f"{where}.files", origin=origin)
        src = normalize(src_raw, component=f"{where}.files", origin=origin)
        files[dst] = src
    return BundleConfig(
        name=name,
        description=_text(table, "description", where, origin),
        version=_text(table, "version", where, origin, "0.1.0"),
        license=_text(table, "license", where, origin),
        author=_text(table, "author", where, origin),
        skills=_paths(table, "skills", where, origin),
        agents=_paths(table, "agents", where, origin),
        mcp_servers=_paths(table, "mcp_servers", where, origin),
        hooks=_paths(table, "hooks", where, origin),
        surfaces=tuple(surfaces),
        overlay={surface: dict(value) for surface, value in overlay.items()},
        files=files,
    )


def load_config(path: Path) -> ForgeConfig:
    origin = path.name
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise refuse(
            "forge-toml-exists",
            "forge.toml",
            str(path),
            "no forge.toml at this path",
            "run from the folder that holds forge.toml, or pass --config",
        ) from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise refuse(
            "forge-toml-parses",
            "forge.toml",
            origin,
            f"forge.toml is not valid TOML: {error}",
            "fix the syntax error named",
        ) from None
    _unknown(raw, _TOP_KEYS, "the top level", origin)
    forge = _table(raw.get("forge", {}), "[forge]", origin)
    _unknown(forge, _FORGE_KEYS, "[forge]", origin)
    version = forge.get("schema_version")
    if version != SCHEMA_VERSION:
        raise refuse(
            "forge-toml-schema-version",
            "forge.toml",
            origin,
            f"schema_version is {version!r}; this release reads {SCHEMA_VERSION}",
            f"set [forge] schema_version = {SCHEMA_VERSION}",
            detail="[forge]",
        )
    base = path.parent
    source_root = (base / _text(forge, "source_root", "[forge]", origin, ".")).resolve()
    overlay_text = _text(forge, "overlay_dir", "[forge]", origin)
    overlay_dir = (base / overlay_text).resolve() if overlay_text else None
    surfaces: dict[str, SurfaceConfig] = {}
    for surface, value in _table(raw.get("surfaces", {}), "[surfaces]", origin).items():
        where = f"[surfaces.{surface}]"
        table = _table(value, where, origin)
        _unknown(table, _SURFACE_KEYS, where, origin)
        enabled = table.get("enabled", True)
        if not isinstance(enabled, bool):
            raise refuse(
                "forge-toml-shape",
                "forge.toml",
                origin,
                f"{where}.enabled is not true or false",
                "write enabled = true or enabled = false",
                detail=where,
            )
        surfaces[surface] = SurfaceConfig(surface, enabled)
    bundles = {
        name: _bundle(name, value, origin)
        for name, value in sorted(
            _table(raw.get("bundles", {}), "[bundles]", origin).items()
        )
    }
    for bundle in bundles.values():
        for surface in (*bundle.surfaces, *bundle.overlay):
            if surface not in surfaces:
                raise refuse(
                    "surface-declared",
                    f"bundle {bundle.name}",
                    origin,
                    f"bundle {bundle.name} names surface {surface!r}, "
                    "which forge.toml does not declare",
                    f"add a [surfaces.{surface}] table or remove the name",
                    detail=f"[bundles.{bundle.name}]",
                )
    return ForgeConfig(path, source_root, overlay_dir, surfaces, bundles)
