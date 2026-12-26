"""A second adapter claiming a surface id another test distribution already registers."""


class Duplicate:
    id = "recording-surface"
    contract = 1
    hosted = False
    owns_input_admission = False

    def capabilities(self):
        return frozenset({"skill", "agent", "mcp-server"})

    def emit(self, model, bundle, out):
        return [out.artifact("duplicate.txt", "the duplicate adapter ran\n")]

    def emit_from_reader(self, reader, bundle, out):
        return []

    def validate(self, out):
        return []


duplicate = Duplicate()
