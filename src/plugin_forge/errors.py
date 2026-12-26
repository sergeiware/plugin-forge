"""Diagnostics: what failed, where, under which rule, and what to do next."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Location:
    path: str
    detail: str = ""

    def __str__(self) -> str:
        return f"{self.path} {self.detail}".strip()


@dataclass(frozen=True)
class Diagnostic:
    component: str
    surface: str
    capability: str | None
    source: Location
    message: str
    next_step: str
    rule: str

    def format(self) -> str:
        surface = self.surface or "every surface"
        return (
            f"error: [{self.rule}] {self.component} ({surface}) at {self.source}: "
            f"{self.message}. Next: {self.next_step}"
        )


class ForgeError(Exception):
    """A refusal carrying one or more diagnostics."""

    def __init__(self, diagnostics: list[Diagnostic]):
        self.diagnostics = list(diagnostics)
        super().__init__("; ".join(item.format() for item in self.diagnostics))


def refuse(
    rule: str,
    component: str,
    path: str,
    message: str,
    next_step: str,
    *,
    detail: str = "",
    surface: str = "",
    capability: str | None = None,
) -> ForgeError:
    return ForgeError(
        [
            Diagnostic(
                component=component,
                surface=surface,
                capability=capability,
                source=Location(path, detail),
                message=message,
                next_step=next_step,
                rule=rule,
            )
        ]
    )
