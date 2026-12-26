"""The normalized model adapters render from, and the adapter-facing value types."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from plugin_forge.config import BundleConfig
from plugin_forge.errors import refuse
from plugin_forge.source import normalize


@dataclass(frozen=True)
class SourceFile:
    path: PurePosixPath
    data: bytes
    executable: bool = False


@dataclass(frozen=True)
class Skill:
    id: str
    name: str
    path: PurePosixPath
    meta: dict[str, str]
    body: str
    files: tuple[SourceFile, ...]
    overlays: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class Agent:
    id: str
    name: str
    path: PurePosixPath
    meta: dict[str, str]
    body: str
    overlays: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class LocalServer:
    command: str
    args: tuple[str, ...]
    env: tuple[str, ...]
    transport: str


@dataclass(frozen=True)
class RemoteServer:
    url: str
    transport: str
    auth: str
    headers: dict[str, str]


@dataclass(frozen=True)
class McpServer:
    id: str
    name: str
    path: PurePosixPath
    description: str
    local: LocalServer | None
    remote: RemoteServer | None
    files: tuple[SourceFile, ...]


@dataclass(frozen=True)
class HookManifest:
    id: str
    path: PurePosixPath
    data: dict


@dataclass(frozen=True)
class Bundle:
    config: BundleConfig
    skills: tuple[Skill, ...]
    agents: tuple[Agent, ...]
    servers: tuple[McpServer, ...]
    files: tuple[SourceFile, ...] = ()
    hooks: tuple[HookManifest, ...] = ()

    @property
    def name(self) -> str:
        return self.config.name


@dataclass(frozen=True)
class Model:
    root: Path
    bundles: dict[str, Bundle]


@dataclass(frozen=True)
class Artifact:
    path: PurePosixPath
    data: bytes
    executable: bool = False


@dataclass(frozen=True)
class BundleRef:
    name: str
    surface: str
    paths: tuple[PurePosixPath, ...]
    selection_digest: str


@dataclass(frozen=True)
class Selection:
    surface: str
    components: tuple[str, ...]
    paths: tuple[PurePosixPath, ...]
    digest: str


class StagingDir:
    """One target's output, held in memory until the build commits every target."""

    def __init__(self, surface: str, bundle: str):
        self.surface = surface
        self.bundle = bundle
        self.files: dict[PurePosixPath, Artifact] = {}

    def artifact(
        self, path: str | PurePosixPath, data: bytes | str, *, executable: bool = False
    ) -> Artifact:
        clean = normalize(
            str(path), component=f"{self.surface} adapter", origin=str(path)
        )
        if clean in self.files:
            raise refuse(
                "artifact-unique",
                f"bundle {self.bundle}",
                str(clean),
                f"the {self.surface} adapter emitted {clean} twice",
                "give each emitted file its own path",
                surface=self.surface,
            )
        blob = data.encode("utf-8") if isinstance(data, str) else data
        made = Artifact(clean, blob, executable)
        self.files[clean] = made
        return made

    def read(self, path: str) -> bytes | None:
        found = self.files.get(PurePosixPath(path))
        return found.data if found else None
