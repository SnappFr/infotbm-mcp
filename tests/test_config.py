"""Tests for :mod:`infotbm_mcp.config`.

Only ``load_settings``'s environment parsing is covered here: it is the one
place every ``INFOTBM_*`` / ``DATABASE_URL`` / ``TBM_API_KEY`` variable is
read, and a typo there silently falls back to a default instead of failing
loudly.
"""

from __future__ import annotations

from infotbm_mcp.config import Settings, load_settings


class TestLoadSettingsDefaults:
    """With no environment variable set, every field keeps its built-in default."""

    def test_transport_defaults_to_stdio(self, monkeypatch, tmp_path) -> None:
        """No INFOTBM_TRANSPORT means stdio, exactly as before this option existed."""
        monkeypatch.delenv("INFOTBM_TRANSPORT", raising=False)
        monkeypatch.delenv("INFOTBM_HOST", raising=False)
        monkeypatch.delenv("INFOTBM_PORT", raising=False)
        monkeypatch.setenv("INFOTBM_CACHE_DIR", str(tmp_path))
        settings = load_settings()
        assert (settings.transport, settings.host, settings.port) == ("stdio", "127.0.0.1", 8000)


class TestLoadSettingsFromEnv:
    """INFOTBM_TRANSPORT / INFOTBM_HOST / INFOTBM_PORT must reach Settings."""

    def test_env_vars_land_in_settings(self, monkeypatch, tmp_path) -> None:
        """Every one of the three new variables is read, not just transport."""
        monkeypatch.setenv("INFOTBM_CACHE_DIR", str(tmp_path))
        monkeypatch.setenv("INFOTBM_TRANSPORT", "http")
        monkeypatch.setenv("INFOTBM_HOST", "0.0.0.0")
        monkeypatch.setenv("INFOTBM_PORT", "9090")
        settings = load_settings()
        assert isinstance(settings, Settings)
        assert settings.transport == "http"
        assert settings.host == "0.0.0.0"
        assert settings.port == 9090

    def test_port_is_parsed_as_an_int(self, monkeypatch, tmp_path) -> None:
        """INFOTBM_PORT arrives as a string in os.environ; Settings.port is an int."""
        monkeypatch.setenv("INFOTBM_CACHE_DIR", str(tmp_path))
        monkeypatch.setenv("INFOTBM_PORT", "1234")
        settings = load_settings()
        assert settings.port == 1234
        assert isinstance(settings.port, int)
