# plugin-forge

Generate plugins, skills and MCP servers for every AI client from one source.

You write each skill, agent and MCP server once, in the open formats the clients already read
(Agent Skills folders, role Markdown, one `server.toml` per server). A `forge.toml` file groups
them into bundles and names the client surfaces each bundle is built for. `plugin-forge build`
writes one native package per bundle per surface.

Built-in surface adapters ship for `claude-code`, `codex`, `agy`, `pi`, `gemini-cli`,
`chatgpt`, and `claude-app`. Further clients can register adapters from any installed
package (see [Adding a surface](#adding-a-surface)).

It needs Python 3.11 or later, and no other package.

## Install

Install it from PyPI with uv:

```sh
uv tool install plugin-forge
```

Or install directly from Git:

```sh
uv tool install git+https://github.com/sergeiware/plugin-forge
```

Check the install. `version` reads nothing and writes nothing:

```sh
plugin-forge version
```

## Try it on the example source

The package's tests carry a complete example source in `tests/fixtures/source/`: two skills, one
agent, one stdio MCP server and a `forge.toml`. Build it into a scratch directory:

```sh
cd tests/fixtures/source
plugin-forge build --out /tmp/forge-out
plugin-forge check --against /tmp/forge-out
plugin-forge list surfaces
plugin-forge explain skills/summarize --surface claude-code
```

The Claude Code plugin lands in `/tmp/forge-out/claude-code/research-tools/`. Check it with the
vendor validator and load it for one session:

```sh
claude plugin validate --strict /tmp/forge-out/claude-code/research-tools
claude --plugin-dir /tmp/forge-out/claude-code/research-tools
```

Inside the session, `/research-tools:summarize` runs the skill, `/mcp` lists the `echo` server's
tool, and `/agents` lists the `reviewer` agent.

## Source layout

| Kind | Source | Rules |
|---|---|---|
| skill | A folder holding `SKILL.md` and any supporting files | Frontmatter `name` equals the folder name, lowercase letters, digits and hyphens; `description` is required |
| agent | One Markdown file with frontmatter | `name`, when present, equals the file name; `description` is required |
| mcp-server | A folder holding `server.toml` and the server's files | `[server].id` equals the folder name; at least one of `[server.local]` and `[server.remote]` |

A `server.toml` looks like this:

```toml
[server]
id = "search"
description = "Search the project index"

[server.local]
command = "python3"
args = ["{server_dir}/search_server.py"]
env = ["SEARCH_TOKEN"]
transport = "stdio"

[server.remote]
url = "https://search.example.org/mcp"
transport = "streamable-http"
auth = "oauth2.1"
headers = { "X-Team" = "SEARCH_TEAM" }
```

`{server_dir}` is replaced with the folder the server's files are copied to on each surface.
`env` and `headers` name environment variables; the source never holds a value. On Claude Code a
server with a `local` block becomes a stdio entry in `.mcp.json`, and a server with only a
`remote` block becomes an `http` or `sse` entry.

## forge.toml

Start from `forge.example.toml` in this package. Every key is checked: an unknown key, an
unknown surface or a missing component stops the build with the rule it broke.

| Table | Key | Meaning |
|---|---|---|
| `[forge]` | `schema_version` | The integer `1` |
| `[forge]` | `source_root` | Folder the component paths are relative to, itself relative to `forge.toml`; default `.` |
| `[forge]` | `overlay_dir` | Optional private overlay folder, relative to `forge.toml` |
| `[surfaces.<id>]` | `enabled` | `true` (the default) or `false`. A disabled surface's adapter is never imported |
| `[bundles.<name>]` | `skills`, `agents`, `mcp_servers` | Relative paths of the bundle's components |
| `[bundles.<name>]` | `hooks` | Relative paths to hook manifests; rendered on surfaces with `hook` capability (`claude-code`, `agy`) with a portability report |
| `[bundles.<name>]` | `surfaces` | Surface ids the bundle is built for; each must have a `[surfaces.<id>]` table |
| `[bundles.<name>]` | `description`, `version`, `license`, `author` | Package metadata |
| `[bundles.<name>.overlay.<surface>]` | any | Keys merged into that surface's package manifest, for Claude Code `plugin.json` |

The bundle name becomes the plugin name. Claude Code reserves names that start with `claude-` or
`anthropic-`, so the build refuses them.

## Overlays

An overlay changes one surface's output without changing the source. Three layers apply in this
order, and a later layer wins:

1. A component's own overlay: `overlays/<surface>.md` inside a skill folder, or
   `overlays/<surface>/<name>.md` beside an agent file.
2. The bundle's `[bundles.<name>.overlay.<surface>]` table.
3. The private overlay folder: `<overlay_dir>/<surface>/skills/<name>.md` and
   `<overlay_dir>/<surface>/agents/<name>.md`.

A Markdown overlay's frontmatter keys replace the source's keys, and its `mode` says what happens
to the body: `append` (the default), `prepend` or `replace`. When both a component overlay and a
private overlay exist, the private one is applied to the result of the first. An overlay that
names an undeclared surface or a component no bundle lists stops the build.

## Commands

```text
plugin-forge build    [--surface S ...] [--bundle B ...] --out DIR
plugin-forge check    [--surface S ...] [--bundle B ...] --against DIR
plugin-forge install  --generation DIR --target DIR --state DIR [--surface S ...] [--dry-run]
plugin-forge rollback --state DIR
plugin-forge list     surfaces | bundles | components | generations [--state DIR]
plugin-forge explain  <component> --surface S
plugin-forge version
```

Every command but `version` reads `./forge.toml`, or the file `--config` names.

`build` writes `DIR/<surface>/<bundle>/` for each target and a `plugin-forge-build.json` manifest
listing every file it owns. It renders everything in memory first. If any component fails
validation, or a source file changes while the build runs, it writes nothing. Otherwise it writes
only the files whose bytes changed, through a temporary file and a rename, and deletes files an
earlier build wrote that this one no longer produces. A second build of an unchanged source
changes no bytes and no modification times and prints `no change`. It refuses a non-empty
directory that holds no manifest, and any file in its way that it did not write.

`check` renders the same way and compares the result with `DIR`, naming each path that is
missing, differs or was not produced by the build. It never writes.

`explain` takes a component's path (`skills/summarize`) or name (`summarize`, `skill:summarize`)
and says whether it reaches the surface, or which capability or setting stops it.

| Exit code | Meaning |
|---|---|
| 0 | Done; for `check`, the directory matches; for `explain`, the component reaches the surface |
| 1 | An error, a difference, or a component that does not reach the surface; nothing was written |
| 2 | The command line was not understood |
| 3 | Some targets were refused by admission and the others were built |

## Source safety

The build resolves the source root once and reads nothing outside it. Every component and overlay
path is a relative POSIX path. A path holding `..`, an absolute path, a symlink at any level, or a
device, socket or FIFO is refused before it is opened, with the path and the rule named. Two paths
that differ only by case are refused, because macOS and Windows would merge them. Each file is
read once and its digest recorded. Before anything is written, every file is read again, and a
changed file fails the build with its path named.

## Hosted targets and admission

A hosted target is a surface whose output is uploaded to a vendor service. A hosted adapter sets
`hosted = True`. Building one needs the consumer's admission policy, registered in the
`plugin_forge.admission.v1` entry-point group. With no policy installed, each hosted target is
refused with that group named, and the other targets still build (exit code 3). This package
ships no policy.

A policy has two methods. `admit_selection(selection)` runs before any file of the bundle is
opened and sees only the surface, the component ids, their paths and a digest. `admit_artifacts(
surface, artifacts)` runs after rendering and before any write. Either returns a list of
diagnostics; an empty list admits.

An adapter that does its own input admission sets `owns_input_admission = True`. For its bundles
plugin-forge opens no source file. It calls `emit_from_reader(reader, bundle_ref, out)`, where
`reader` holds the source root, the selected paths and a revision fingerprint taken from file
metadata alone.

## Adding a surface

A surface adapter is any object with this shape, exposed through the `plugin_forge.surfaces.v1`
entry-point group under its surface id:

```python
class MyAdapter:
    id = "my-client"
    contract = 1
    hosted = False
    owns_input_admission = False

    def capabilities(self) -> frozenset[str]: ...
    def emit(self, model, bundle, out) -> list[Artifact]: ...
    def emit_from_reader(self, reader, bundle_ref, out) -> list[Artifact]: ...
    def validate(self, out) -> list[Diagnostic]: ...


adapter = MyAdapter()
```

```toml
[project.entry-points."plugin_forge.surfaces.v1"]
my-client = "my_package.adapter:adapter"
```

`capabilities` returns the component kinds the adapter renders, from `skill`, `agent` and
`mcp-server`; a bundle holding any other kind is refused for that surface. `emit` makes each file
with `out.artifact(path, data, executable=False)` and returns the list.
The built-in Claude Code adapter registers the same way.

The loader follows these rules. It discovers adapters from package metadata without importing
them, in a fixed order. It imports an adapter only when `forge.toml` declares and enables its
surface and a build needs it. If two packages register one surface id, both are refused and both
are named. An adapter registered in another contract's group, such as `plugin_forge.surfaces.v2`,
is refused before import with its contract named. After import, `id` and `contract` must match.

## License

Apache-2.0. See `LICENSE`.
