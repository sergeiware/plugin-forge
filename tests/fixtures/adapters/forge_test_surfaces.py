"""Surface adapters a test distribution registers through the entry-point group."""

import json

CALLS = []


class Recording:
    contract = 1
    owns_input_admission = False

    def __init__(self, surface_id, hosted=False):
        self.id = surface_id
        self.hosted = hosted

    def capabilities(self):
        return frozenset({"skill", "agent", "mcp-server"})

    def emit(self, model, bundle, out):
        CALLS.append(("emit", self.id, bundle.name))
        listing = {
            "agents": [agent.name for agent in bundle.agents],
            "servers": [server.name for server in bundle.servers],
            "skills": [skill.name for skill in bundle.skills],
        }
        return [
            out.artifact("components.json", json.dumps(listing, sort_keys=True) + "\n")
        ]

    def emit_from_reader(self, reader, bundle, out):
        CALLS.append(("emit_from_reader", self.id, bundle.name))
        return []

    def validate(self, out):
        return []


class ReaderOwner(Recording):
    owns_input_admission = True

    def emit_from_reader(self, reader, bundle, out):
        CALLS.append(("emit_from_reader", self.id, bundle.name, reader, bundle))
        body = {
            "paths": [str(path) for path in reader.paths],
            "revision": reader.revision,
            "selection": bundle.selection_digest,
        }
        return [out.artifact("selection.json", json.dumps(body, sort_keys=True) + "\n")]


class Mutating(Recording):
    def emit(self, model, bundle, out):
        target = model.root / bundle.skills[0].path / "SKILL.md"
        target.write_text(
            target.read_text(encoding="utf-8") + "\nEdited mid-build.\n",
            encoding="utf-8",
        )
        return super().emit(model, bundle, out)


recording = Recording("recording-surface")
hosted = Recording("hosted-surface", hosted=True)
reader_owner = ReaderOwner("reader-surface")
mutating = Mutating("mutating-surface")
