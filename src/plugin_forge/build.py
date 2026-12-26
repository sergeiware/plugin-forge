"""The build pipeline: plan targets, admit, load, render in memory, then commit or compare."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from plugin_forge.config import BundleConfig, ForgeConfig
from plugin_forge.errors import Diagnostic, ForgeError, Location, refuse
from plugin_forge.loader import bundle_paths, check_private_overlays, load_model
from plugin_forge.model import Artifact, BundleRef, Selection, StagingDir
from plugin_forge.output import (
    MANIFEST,
    Changes,
    commit,
    compare,
    file_digests,
    manifest_artifact,
    preflight,
    read_manifest,
)
from plugin_forge.registry import ADMISSION_GROUP, Registry, load_admission_policy
from plugin_forge.source import SourceTree

_KIND_OF_LIST = {
    "skill": "skills",
    "agent": "agents",
    "mcp-server": "mcp_servers",
    "hook": "hooks",
}


@dataclass(frozen=True)
class Target:
    bundle: BundleConfig
    surface: str

    @property
    def key(self) -> str:
        return f"{self.surface}/{self.bundle.name}"


@dataclass
class Rendered:
    files: dict[PurePosixPath, Artifact] = field(default_factory=dict)
    built: list[str] = field(default_factory=list)
    planned: set[str] = field(default_factory=set)
    refused: list[Diagnostic] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    full: bool = True


def kinds(bundle: BundleConfig) -> list[str]:
    return [kind for kind, key in _KIND_OF_LIST.items() if getattr(bundle, key)]


def _plan(
    config: ForgeConfig, surfaces: tuple[str, ...], bundles: tuple[str, ...]
) -> tuple[list[Target], list[str]]:
    for surface in surfaces:
        if surface not in config.surfaces:
            raise refuse(
                "surface-declared",
                f"surface {surface}",
                config.path.name,
                f"--surface {surface} is not declared in forge.toml",
                f"add a [surfaces.{surface}] table or drop the option",
            )
        if not config.enabled(surface):
            raise refuse(
                "surface-enabled",
                f"surface {surface}",
                config.path.name,
                f"--surface {surface} is disabled in forge.toml",
                f"set enabled = true under [surfaces.{surface}]",
                detail=f"[surfaces.{surface}]",
            )
    for name in bundles:
        if name not in config.bundles:
            raise refuse(
                "bundle-declared",
                f"bundle {name}",
                config.path.name,
                f"--bundle {name} is not declared in forge.toml",
                f"add a [bundles.{name}] table or drop the option",
            )
    targets: list[Target] = []
    notes: list[str] = []
    for name, bundle in sorted(config.bundles.items()):
        if bundles and name not in bundles:
            continue
        for surface in sorted(set(bundle.surfaces)):
            if surfaces and surface not in surfaces:
                continue
            if not config.enabled(surface):
                notes.append(
                    f"{surface}/{name}: skipped, surface disabled in forge.toml"
                )
                continue
            targets.append(Target(bundle, surface))
    return targets, notes


def _selection(target: Target) -> Selection:
    components = tuple(
        f"{kind}:{path}" for kind, path in sorted(target.bundle.component_paths())
    )
    paths = tuple(bundle_paths(target.bundle))
    body = json.dumps(
        {
            "surface": target.surface,
            "components": components,
            "paths": [str(p) for p in paths],
        },
        sort_keys=True,
    )
    return Selection(
        target.surface, components, paths, hashlib.sha256(body.encode()).hexdigest()
    )


def _no_policy(target: Target) -> Diagnostic:
    return Diagnostic(
        component=f"bundle {target.bundle.name}",
        surface=target.surface,
        capability=ADMISSION_GROUP,
        source=Location(ADMISSION_GROUP),
        message=f"{target.surface} is a hosted target and no admission policy is "
        f"registered in {ADMISSION_GROUP}; the target is refused",
        next_step=f"install the consumer's admission policy in {ADMISSION_GROUP}",
        rule="admission-policy-registered",
    )


def _accept(
    target: Target, staging: StagingDir, artifacts: object
) -> dict[PurePosixPath, Artifact]:
    if not isinstance(artifacts, list) or not all(
        isinstance(item, Artifact) and staging.files.get(item.path) is item
        for item in artifacts
    ):
        raise refuse(
            "adapter-contract",
            f"bundle {target.bundle.name}",
            target.surface,
            f"the {target.surface} adapter did not return the artifacts it staged",
            "return the list of Artifact objects made by out.artifact(...)",
            surface=target.surface,
        )
    return {item.path: item for item in artifacts}


def render(
    config: ForgeConfig,
    surfaces: tuple[str, ...] = (),
    bundles: tuple[str, ...] = (),
    registry: Registry | None = None,
) -> Rendered:
    """Render every selected target into memory; raise ForgeError on any error."""
    registry = registry or Registry.discover()
    targets, notes = _plan(config, surfaces, bundles)
    result = Rendered(notes=notes, full=not surfaces and not bundles)
    result.planned = {target.key for target in targets}
    errors: list[Diagnostic] = []
    adapters = {}
    for surface in sorted({target.surface for target in targets}):
        try:
            adapters[surface] = registry.load(surface)
        except ForgeError as error:
            errors.extend(error.diagnostics)
    if errors:
        raise ForgeError(errors)
    for target in targets:
        capabilities = adapters[target.surface].capabilities()
        for kind in kinds(target.bundle):
            if kind not in capabilities:
                errors.append(
                    Diagnostic(
                        component=f"bundle {target.bundle.name}",
                        surface=target.surface,
                        capability=kind,
                        source=Location(
                            config.path.name, f"[bundles.{target.bundle.name}]"
                        ),
                        message=f"{target.surface} has no {kind} capability in this "
                        "release",
                        next_step=f"remove the {_KIND_OF_LIST[kind]} entries or the "
                        f"{target.surface} surface from this bundle",
                        rule="surface-capability",
                    )
                )
    if errors:
        raise ForgeError(errors)
    policy = None
    if any(adapters[target.surface].hosted for target in targets):
        policy = load_admission_policy()
    admitted: list[Target] = []
    for target in targets:
        if not adapters[target.surface].hosted:
            admitted.append(target)
        elif policy is None:
            result.refused.append(_no_policy(target))
        else:
            denied = list(policy.admit_selection(_selection(target)))
            if denied:
                result.refused.extend(denied)
            else:
                admitted.append(target)
    tree = SourceTree.open_root(config.source_root)
    overlays = None
    needs_model = {
        target.bundle.name
        for target in admitted
        if not adapters[target.surface].owns_input_admission
    }
    model = None
    if needs_model:
        if config.overlay_dir is not None:
            overlays = SourceTree.open_root(config.overlay_dir, "overlay")
            check_private_overlays(config, overlays)
        model = load_model(config, tree, overlays, needs_model)
    for target in admitted:
        adapter = adapters[target.surface]
        staging = StagingDir(target.surface, target.bundle.name)
        try:
            if adapter.owns_input_admission:
                selection = _selection(target)
                reference = BundleRef(
                    target.bundle.name,
                    target.surface,
                    selection.paths,
                    selection.digest,
                )
                reader = tree.reader(
                    list(selection.paths), f"bundle {target.bundle.name}"
                )
                emitted = adapter.emit_from_reader(reader, reference, staging)
            else:
                emitted = adapter.emit(
                    model, model.bundles[target.bundle.name], staging
                )
            files = _accept(target, staging, emitted)
            problems = list(adapter.validate(staging))
        except ForgeError as error:
            errors.extend(error.diagnostics)
            continue
        if problems:
            errors.extend(problems)
            continue
        if adapter.hosted:
            denied = list(policy.admit_artifacts(target.surface, list(files.values())))
            if denied:
                result.refused.extend(denied)
                continue
        for path, artifact in files.items():
            placed = PurePosixPath(target.surface, target.bundle.name, path)
            result.files[placed] = Artifact(placed, artifact.data, artifact.executable)
        result.built.append(target.key)
    errors.extend(tree.drifted())
    if overlays is not None:
        errors.extend(overlays.drifted())
    if errors:
        raise ForgeError(errors)
    return result


def _manifest_targets(
    rendered: Rendered, prior: dict[str, dict[str, str]]
) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, str]]]:
    keep = {
        key: files
        for key, files in prior.items()
        if key not in rendered.built and (key in rendered.planned or not rendered.full)
    }
    built = {key: file_digests(rendered.files, f"{key}/") for key in rendered.built}
    return keep, keep | built


def build(
    config: ForgeConfig,
    out: Path,
    surfaces: tuple[str, ...] = (),
    bundles: tuple[str, ...] = (),
) -> tuple[Rendered, Changes]:
    rendered = render(config, surfaces, bundles)
    prior = read_manifest(out)
    if prior is None and out.is_dir() and any(out.iterdir()):
        raise refuse(
            "out-dir-owned",
            "output",
            str(out),
            f"{out} is not empty and holds no {MANIFEST}",
            "pick an empty --out directory or one an earlier build wrote",
        )
    prior = prior or {}
    keep, targets = _manifest_targets(rendered, prior)
    files = dict(rendered.files)
    files[MANIFEST] = manifest_artifact(targets)
    owned = {name for entry in prior.values() for name in entry} | {str(MANIFEST)}
    stale = {name for key, entry in prior.items() if key not in keep for name in entry}
    preflight(out, owned, files)
    out.mkdir(parents=True, exist_ok=True)
    return rendered, commit(out, files, stale)


def check(
    config: ForgeConfig,
    against: Path,
    surfaces: tuple[str, ...] = (),
    bundles: tuple[str, ...] = (),
) -> tuple[Rendered, list[str]]:
    rendered = render(config, surfaces, bundles)
    keep, targets = _manifest_targets(rendered, read_manifest(against) or {})
    files = dict(rendered.files)
    files[MANIFEST] = manifest_artifact(targets)
    ignored = {f"{key}/" for key in keep}
    if not rendered.full:
        ignored |= {
            f"{path.parts[0]}/{path.parts[1]}/"
            for path in _existing(against)
            if len(path.parts) > 2
            and f"{path.parts[0]}/{path.parts[1]}" not in rendered.planned
        }
    return rendered, compare(against, files, ignored)


def _existing(out: Path) -> list[PurePosixPath]:
    if not out.is_dir():
        return []
    return [
        PurePosixPath(path.relative_to(out).as_posix())
        for path in out.rglob("*")
        if path.is_file()
    ]
