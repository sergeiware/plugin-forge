"""Surface adapter and admission policy discovery through entry points.

Discovery reads distribution metadata only. A module is imported only when its surface
is selected, enabled, registered once and declares the contract this release reads.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from importlib import metadata

from plugin_forge.errors import ForgeError, refuse

SURFACE_GROUP_PREFIX = "plugin_forge.surfaces."
ADMISSION_GROUP_PREFIX = "plugin_forge.admission."
CONTRACT = 1
SURFACE_GROUP = f"{SURFACE_GROUP_PREFIX}v{CONTRACT}"
ADMISSION_GROUP = f"{ADMISSION_GROUP_PREFIX}v{CONTRACT}"
_VERSIONED = re.compile(r"^v(\d+)$")
_ADAPTER_MEMBERS = (
    "capabilities",
    "emit",
    "emit_from_reader",
    "validate",
    "hosted",
    "owns_input_admission",
)
_POLICY_MEMBERS = ("admit_selection", "admit_artifacts")


@dataclass(frozen=True)
class Provider:
    name: str
    distribution: str
    value: str
    group: str
    contract: int | None

    @property
    def label(self) -> str:
        return f"{self.distribution} ({self.value})"


def _contract(group: str, prefix: str) -> int | None:
    match = _VERSIONED.match(group[len(prefix) :])
    return int(match.group(1)) if match else None


def _discover(prefix: str) -> dict[str, list[Provider]]:
    found: dict[str, set[Provider]] = {}
    eps = metadata.entry_points()
    for group in eps.groups:
        if not group.startswith(prefix):
            continue
        for entry in eps.select(group=group):
            dist = entry.dist.metadata["Name"] if entry.dist is not None else "unknown"
            provider = Provider(
                entry.name,
                dist,
                entry.value,
                entry.group,
                _contract(entry.group, prefix),
            )
            found.setdefault(entry.name, set()).add(provider)
    return {
        name: sorted(providers, key=lambda p: (p.distribution, p.value, p.group))
        for name, providers in sorted(found.items())
    }


def _load(provider: Provider):
    for entry in metadata.entry_points(group=provider.group):
        if entry.name == provider.name and entry.value == provider.value:
            loaded = entry.load()
            return loaded() if isinstance(loaded, type) else loaded
    raise refuse(
        "adapter-registered",
        provider.name,
        provider.label,
        f"{provider.label} is no longer installed",
        "reinstall the package that provides it",
    )


@dataclass(frozen=True)
class Registry:
    surfaces: dict[str, list[Provider]]

    @classmethod
    def discover(cls) -> Registry:
        return cls(_discover(SURFACE_GROUP_PREFIX))

    def refusal(self, surface: str) -> ForgeError | None:
        """Why ``surface`` cannot load, from metadata alone; None when it can."""
        providers = self.surfaces.get(surface, [])
        if not providers:
            return refuse(
                "adapter-registered",
                f"surface {surface}",
                SURFACE_GROUP,
                f"no installed package registers surface {surface!r}",
                f"install a package that declares {surface} in the "
                f"{SURFACE_GROUP} entry-point group, or disable the surface",
                surface=surface,
            )
        if len(providers) > 1:
            first, second = providers[0], providers[1]
            return refuse(
                "adapter-unique",
                f"surface {surface}",
                SURFACE_GROUP,
                f"surface {surface!r} is registered by {first.label} and by "
                f"{second.label}; both are refused",
                "uninstall one of the two packages",
                surface=surface,
            )
        provider = providers[0]
        if provider.contract != CONTRACT:
            found = (
                f"contract {provider.contract}"
                if provider.contract is not None
                else f"group {provider.group}"
            )
            return refuse(
                "adapter-contract",
                f"surface {surface}",
                provider.label,
                f"{provider.label} declares {found}; this release reads contract "
                f"{CONTRACT}",
                f"install a release of the package built for {SURFACE_GROUP}",
                surface=surface,
            )
        return None

    def state(self, surface: str) -> str:
        refusal = self.refusal(surface)
        return "loadable" if refusal is None else refusal.diagnostics[0].message

    def load(self, surface: str):
        refusal = self.refusal(surface)
        if refusal is not None:
            raise refusal
        provider = self.surfaces[surface][0]
        adapter = _load(provider)
        missing = [m for m in _ADAPTER_MEMBERS if not hasattr(adapter, m)]
        if (
            getattr(adapter, "id", None) != surface
            or getattr(adapter, "contract", None) != CONTRACT
            or missing
        ):
            raise refuse(
                "adapter-contract",
                f"surface {surface}",
                provider.label,
                f"{provider.label} does not meet adapter contract {CONTRACT}: id "
                f"{getattr(adapter, 'id', None)!r}, contract "
                f"{getattr(adapter, 'contract', None)!r}, missing "
                f"{', '.join(missing) or 'nothing'}",
                "fix the adapter so id, contract and every protocol member match",
                surface=surface,
            )
        return adapter


def load_admission_policy():
    """The one registered admission policy, or None; two or more refuse."""
    policies = [
        p for group in _discover(ADMISSION_GROUP_PREFIX).values() for p in group
    ]
    policies = [p for p in policies if p.contract == CONTRACT]
    if not policies:
        return None
    if len(policies) > 1:
        raise refuse(
            "admission-policy-unique",
            "admission policy",
            ADMISSION_GROUP,
            f"admission policies are registered by {policies[0].label} and by "
            f"{policies[1].label}; both are refused",
            "keep one admission policy installed",
        )
    policy = _load(policies[0])
    missing = [m for m in _POLICY_MEMBERS if not hasattr(policy, m)]
    if missing:
        raise refuse(
            "admission-policy-contract",
            "admission policy",
            policies[0].label,
            f"{policies[0].label} lacks {', '.join(missing)}",
            "implement admit_selection and admit_artifacts",
        )
    return policy
