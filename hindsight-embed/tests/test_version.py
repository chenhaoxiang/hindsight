"""The embed package identity must match its distribution metadata."""

import tomllib
from pathlib import Path

from hindsight_embed import __version__


def test_version_matches_pyproject() -> None:
    project = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())["project"]
    assert __version__ == project["version"]
