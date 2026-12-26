"""Admission policies a test distribution registers through the entry-point group."""

from plugin_forge.errors import Diagnostic, Location

SEEN = []


class Deny:
    def admit_selection(self, selection):
        SEEN.append(("selection", selection))
        return [
            Diagnostic(
                component=f"selection {selection.digest[:12]}",
                surface=selection.surface,
                capability=None,
                source=Location("test policy"),
                message="the test policy denies every hosted selection",
                next_step="none; this is a test",
                rule="test-policy-denied",
            )
        ]

    def admit_artifacts(self, surface, artifacts):
        SEEN.append(("artifacts", surface, artifacts))
        return []


deny = Deny()
