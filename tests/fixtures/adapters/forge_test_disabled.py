"""An adapter for a surface the test's forge.toml disables; importing it is the failure."""


class Disabled:
    id = "disabled-surface"
    contract = 1
    hosted = False
    owns_input_admission = False

    def capabilities(self):
        return frozenset({"skill", "agent", "mcp-server"})

    def emit(self, model, bundle, out):
        return [out.artifact("imported.txt", "the disabled adapter ran\n")]

    def emit_from_reader(self, reader, bundle, out):
        return []

    def validate(self, out):
        return []


disabled = Disabled()
