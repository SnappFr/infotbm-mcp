"""MCP server exposing Bordeaux Métropole public transport data (TBM network).

The package is organised in three layers:

- ``sources``: one module per upstream protocol (GTFS static, GTFS-RT, SIRI-Lite,
  SAEIV). Each returns typed models from :mod:`infotbm_mcp.models` and knows
  nothing about MCP.
- ``db``: the relational cache holding the GTFS static feed, portable across
  SQLite, PostgreSQL and MySQL.
- ``server``: thin FastMCP tool wrappers composing the sources.
"""

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _package_version

try:
    __version__ = _package_version("infotbm-mcp")
except PackageNotFoundError:  # pragma: no cover - only when run from an uninstalled tree
    # The package is normally installed (``uv sync`` does it editable), so this
    # branch only triggers when someone puts ``src/`` on PYTHONPATH by hand.
    __version__ = "0.0.0"
