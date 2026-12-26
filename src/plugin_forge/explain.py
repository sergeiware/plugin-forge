"""Why a component does or does not reach a surface, and the listings."""

from __future__ import annotations

from plugin_forge.build import kinds
from plugin_forge.config import ForgeConfig
from plugin_forge.errors import ForgeError
from plugin_forge.registry import ADMISSION_GROUP, Registry, load_admission_policy


def _matches(kind: str, path, wanted: str) -> bool:
    name = path.stem if kind == "agent" else path.name
    return wanted in (str(path), name, f"{kind}:{name}", f"{kind}:{path}")


def explain(
    config: ForgeConfig, registry: Registry, component: str, surface: str
) -> tuple[bool, list[str]]:
    holders = [
        (bundle, kind, path)
        for bundle in config.bundles.values()
        for kind, path in bundle.component_paths()
        if _matches(kind, path, component)
    ]
    if not holders:
        return False, [f"{component}: no bundle in forge.toml lists this component"]
    if surface not in config.surfaces:
        return False, [f"{component}: surface {surface} is not declared in forge.toml"]
    if not config.enabled(surface):
        return False, [
            f"{component}: surface {surface} is disabled in forge.toml, so its adapter "
            "is not loaded"
        ]
    refusal = registry.refusal(surface)
    if refusal is not None:
        return False, [f"{component}: {refusal.diagnostics[0].message}"]
    adapter = registry.load(surface)
    capabilities = adapter.capabilities()
    lines: list[str] = []
    reaches = False
    for bundle, kind, path in holders:
        head = f"{kind} {path} in bundle {bundle.name}"
        if surface not in bundle.surfaces:
            lines.append(
                f"{head}: does not reach {surface}; the bundle is not built for it"
            )
            continue
        if kind not in capabilities:
            lines.append(f"{head}: does not reach {surface}; missing capability {kind}")
            continue
        blocked = [k for k in kinds(bundle) if k not in capabilities]
        if blocked:
            lines.append(
                f"{head}: does not reach {surface}; the bundle also holds "
                f"{', '.join(blocked)}, which {surface} lacks"
            )
            continue
        if adapter.hosted:
            try:
                policy = load_admission_policy()
            except ForgeError as error:
                lines.append(
                    f"{head}: does not reach {surface}; {error.diagnostics[0].message}"
                )
                continue
            if policy is None:
                lines.append(
                    f"{head}: does not reach {surface}; missing capability "
                    f"{ADMISSION_GROUP} (a hosted target needs an admission policy)"
                )
                continue
        lines.append(
            f"{head}: reaches {surface} through adapter {registry.surfaces[surface][0].label}"
        )
        reaches = True
    return reaches, lines


def list_surfaces(config: ForgeConfig, registry: Registry) -> list[str]:
    rows = []
    for surface in sorted(set(registry.surfaces) | set(config.surfaces)):
        providers = registry.surfaces.get(surface, [])
        provider = ", ".join(p.label for p in providers) or "none installed"
        if surface not in config.surfaces:
            state = "not declared in forge.toml"
        elif not config.enabled(surface):
            state = "disabled"
        else:
            refusal = registry.refusal(surface)
            state = (
                "enabled"
                if refusal is None
                else f"refused: {refusal.diagnostics[0].message}"
            )
        rows.append(f"{surface}\t{state}\t{provider}")
    return rows


def list_bundles(config: ForgeConfig) -> list[str]:
    rows = []
    for name, bundle in sorted(config.bundles.items()):
        counts = ", ".join(
            f"{key} {len(getattr(bundle, key))}"
            for key in ("skills", "agents", "mcp_servers", "hooks")
            if getattr(bundle, key)
        )
        rows.append(f"{name}\t{', '.join(bundle.surfaces) or 'no surfaces'}\t{counts}")
    return rows


def list_components(config: ForgeConfig) -> list[str]:
    owners: dict[tuple[str, str], list[str]] = {}
    for name, bundle in sorted(config.bundles.items()):
        for kind, path in bundle.component_paths():
            owners.setdefault((kind, str(path)), []).append(name)
    return [
        f"{kind}\t{path}\t{', '.join(names)}"
        for (kind, path), names in sorted(owners.items())
    ]
