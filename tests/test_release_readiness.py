"""Neutral packaging and metadata checks for plugin-forge."""

from __future__ import annotations

import tomllib

import plugin_forge
from forge_helpers import PACKAGE


def test_package_metadata_and_license_are_release_ready() -> None:
    assert (PACKAGE / "LICENSE").is_file()
    assert (PACKAGE / "README.md").is_file()
    pyproject = tomllib.loads((PACKAGE / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]
    assert project["name"] == "plugin-forge"
    assert project["license"] == "Apache-2.0"
    assert project["dependencies"] == []
    assert plugin_forge.__version__
