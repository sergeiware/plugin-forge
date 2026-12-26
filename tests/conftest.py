from __future__ import annotations

import sys
from pathlib import Path

import pytest
from forge_helpers import TEST_MODULES


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A private site directory for test distributions, put on sys.path by ``activate``."""
    folder = tmp_path / "site"
    folder.mkdir()
    for name in TEST_MODULES:
        monkeypatch.delitem(sys.modules, name, raising=False)

    class Site:
        path = folder

        def activate(self) -> None:
            monkeypatch.syspath_prepend(str(folder))

    yield Site()
    for name in TEST_MODULES:
        sys.modules.pop(name, None)
