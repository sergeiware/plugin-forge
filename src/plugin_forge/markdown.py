"""Frontmatter Markdown: split, overlay and render, with the layered skill compiler's rules."""

from __future__ import annotations

import json
from collections.abc import Mapping

_MIN_QUOTED_LEN = 2
OVERLAY_MODES = ("append", "prepend", "replace")


def unquote(raw: str) -> str:
    text = raw.strip()
    if len(text) >= _MIN_QUOTED_LEN and text[0] == text[-1] and text[0] in {"'", '"'}:
        return text[1:-1]
    return text


class _YamlFragment(str):
    """A structured YAML value retained verbatim from source frontmatter."""


def _keep_scalar_blanks(
    meta: dict[str, str], key: str | None, blanks: list[str]
) -> None:
    if key is not None and blanks and meta[key].lstrip().startswith(("|", ">")):
        meta[key] = _YamlFragment("\n".join([meta[key], *blanks]))


def yaml_scalar(value: str) -> str:
    if isinstance(value, _YamlFragment):
        return value
    cleaned = value.strip()
    if (
        len(cleaned) >= _MIN_QUOTED_LEN
        and cleaned[0] == cleaned[-1]
        and cleaned[0] in {'"', "'"}
    ):
        return cleaned
    if any(ch in cleaned for ch in (":", "#", "{", "}", "[", "]", '"', "'")):
        return json.dumps(cleaned, ensure_ascii=False)
    return cleaned


def split_frontmatter(text: str) -> tuple[dict[str, str], str, bool]:
    """Return the top-level frontmatter keys, the body, and whether a block was found."""
    normalized = text.replace("\r\n", "\n")
    lines = normalized.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, normalized, False
    for index in range(1, len(lines)):
        if lines[index].rstrip() == "---":
            meta: dict[str, str] = {}
            current: str | None = None
            blanks: list[str] = []
            for raw in lines[1:index]:
                stripped = raw.strip()
                if not stripped:
                    blanks.append(raw)
                    continue
                if current is not None and raw.startswith((" ", "\t", "- ")):
                    meta[current] = _YamlFragment(
                        "\n".join([meta[current], *blanks, raw])
                    )
                    blanks.clear()
                    continue
                _keep_scalar_blanks(meta, current, blanks)
                blanks.clear()
                if stripped.startswith("#"):
                    continue
                if ":" in raw and not raw.startswith((" ", "\t")):
                    key, value = raw.split(":", 1)
                    current = key.strip()
                    value = value.strip()
                    meta[current] = (
                        _YamlFragment(value) if value.startswith(("[", "{")) else value
                    )
            _keep_scalar_blanks(meta, current, blanks)
            body = "\n".join(lines[index + 1 :]).lstrip("\n")
            return meta, body, True
    return {}, normalized, False


def overlay_mode(overlay_text: str) -> str:
    meta, _body, _found = split_frontmatter(overlay_text)
    return unquote(meta.get("mode", "append")).lower()


def apply_overlay(
    base_meta: dict[str, str], base_body: str, overlay_text: str
) -> tuple[dict[str, str], str]:
    overlay_meta, overlay_body, _found = split_frontmatter(overlay_text)
    mode = unquote(overlay_meta.pop("mode", "append")).lower()
    merged = dict(base_meta)
    merged.update(overlay_meta)
    stripped = overlay_body.strip()
    if mode == "replace":
        return merged, stripped + "\n"
    if not stripped:
        return merged, base_body
    if mode == "prepend":
        return merged, f"{stripped}\n\n{base_body.lstrip()}"
    return merged, f"{base_body.rstrip()}\n\n{stripped}\n"


def render_frontmatter(meta: Mapping[str, str | list[str]]) -> str:
    lines = ["---"]
    for key, value in meta.items():
        if isinstance(value, list):
            lines.append(f"{key}:")
            lines.extend(f"  - {item}" for item in value)
        else:
            rendered = yaml_scalar(value)
            separator = "" if rendered.startswith("\n") else " "
            lines.append(f"{key}:{separator}{rendered}")
    lines.append("---")
    return "\n".join(lines)


def render_skill(meta: Mapping[str, str], body: str) -> str:
    header = render_frontmatter(meta) if meta else ""
    parts = [part for part in (header, body.strip()) if part]
    return "\n\n".join(parts) + "\n"


def render_agent(
    meta: Mapping[str, str], body: str, name: str, allowed_keys: frozenset[str]
) -> str:
    description = meta.get("description", "").strip() or f"Shared {name} role profile."
    out: dict[str, str | list[str]] = {"name": name, "description": description}
    if "model" in meta and "model" in allowed_keys:
        out["model"] = meta["model"]
    effort = meta.get("effort", "").strip()
    if effort and "effort" in allowed_keys:
        out["effort"] = effort
    for key in ("tools", "disallowedTools"):
        value = meta.get(key, "").strip()
        if value and key in allowed_keys:
            out[key] = value
    handled = {"name", "description", "model", "effort", "tools", "disallowedTools"}
    for key in sorted(meta):
        if key not in handled and key in allowed_keys:
            out[key] = meta[key]
    parts = [render_frontmatter(out)]
    stripped = body.rstrip("\n")
    if stripped:
        parts.append(stripped)
    return "\n\n".join(parts) + "\n"
