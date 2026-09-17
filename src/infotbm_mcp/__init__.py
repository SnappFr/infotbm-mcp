"""MCP server exposing Bordeaux Métropole public transport data (TBM network).

The package is organised in three layers:

- ``sources``: one module per upstream protocol (GTFS static, GTFS-RT, SIRI-Lite,
  SAEIV). Each returns typed models from :mod:`infotbm_mcp.models` and knows
  nothing about MCP.
- ``db``: the relational cache holding the GTFS static feed, portable across
  SQLite, PostgreSQL and MySQL.
- ``server``: thin FastMCP tool wrappers composing the sources.
"""

__version__ = "0.1.0"
