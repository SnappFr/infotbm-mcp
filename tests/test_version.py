"""The version is declared twice, and the two declarations must never drift.

``pyproject.toml`` is what the wheel and any dependency resolver see;
``infotbm_mcp.__version__`` is what the running process reports. Nothing keeps
them in step automatically, so a bump applied to one file and forgotten in the
other ships a package whose metadata contradicts itself. This test is the only
thing standing between that and a release.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import infotbm_mcp

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"

# Plain SemVer: three dot-separated numbers, no pre-release or build metadata,
# which is all this project has ever used.
SEMVER = re.compile(r"^\d+\.\d+\.\d+$")


def _declared_version() -> str:
    """Read the version from ``pyproject.toml``.

    Returns
    -------
    str
        The ``project.version`` value, as written in the file.
    """
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["version"]


def test_package_version_matches_pyproject() -> None:
    """Both declarations of the version agree."""
    assert infotbm_mcp.__version__ == _declared_version()


def test_version_is_plain_semver() -> None:
    """The version is three numbers, so a truncated bump ("0.2") fails here."""
    assert SEMVER.match(infotbm_mcp.__version__)
