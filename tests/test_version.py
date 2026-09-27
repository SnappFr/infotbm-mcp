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

# PEP 440 as this project uses it: three numbers, an optional pre-release
# suffix (``1.0.0rc1``, see tag_regex), then the local/dev suffix
# setuptools-scm appends between tags (``0.2.1.dev3+g9762d8f``).
VERSION = re.compile(r"^\d+\.\d+\.\d+((a|b|rc)\d+)?(\.dev\d+)?(\+[0-9a-zA-Z.]+)?$")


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


def test_tag_regex_accepts_the_pre_release_tags_release_yml_publishes() -> None:
    """An rc tag must build, since release.yml publishes it as a pre-release first."""
    raw = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    tag_regex = re.compile(raw["tool"]["hatch"]["version"]["raw-options"]["tag_regex"])

    for tag, version in [
        ("v1.2.3", "1.2.3"),
        ("v1.0.0rc1", "1.0.0rc1"),
        ("v1.0.0-rc1", "1.0.0-rc1"),
        ("v1.0.0a1", "1.0.0a1"),
    ]:
        match = tag_regex.match(tag)
        assert match is not None, tag
        assert match.group("version") == version
    for tag in ["v1.0.0-beta1", "v1.0", "1.0.0"]:
        assert tag_regex.match(tag) is None, tag
