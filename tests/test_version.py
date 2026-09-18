"""The git tag is the only place the version is written down.

``hatch-vcs`` derives the distribution version from the latest ``vX.Y.Z`` tag and
``infotbm_mcp.__version__`` reads it back out of the installed metadata. Nothing
has to be bumped by hand, so the failure this file guards against is no longer a
drift between two declarations: it is someone helpfully "fixing" the build by
pinning a static ``version`` in ``pyproject.toml`` again, which would silently
override the tag and ship a wheel whose version contradicts its own release.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import infotbm_mcp

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"

# PEP 440 as this project uses it: three numbers, optionally followed by the
# local/dev suffix setuptools-scm appends between tags (``0.2.1.dev3+g9762d8f``).
VERSION = re.compile(r"^\d+\.\d+\.\d+(\.dev\d+)?(\+[0-9a-zA-Z.]+)?$")


def _project_table() -> dict:
    """Read the ``[project]`` table from ``pyproject.toml``.

    Returns
    -------
    dict
        The parsed table, as written in the file.
    """
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]


def test_version_is_declared_dynamic() -> None:
    """``pyproject.toml`` defers the version to the VCS instead of hardcoding it."""
    project = _project_table()
    assert "version" not in project, "the version must come from the git tag, not this file"
    assert "version" in project.get("dynamic", [])


def test_package_version_is_readable() -> None:
    """``__version__`` resolves to a version of the shape hatch-vcs produces."""
    assert VERSION.match(infotbm_mcp.__version__), infotbm_mcp.__version__
