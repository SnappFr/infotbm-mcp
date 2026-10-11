"""Tests for stop and mode resolution.

This is the highest-risk module in the codebase: SIRI answers per platform,
never per station, so getting the wrong platform (or the station itself)
silently shows a fraction of the real traffic, or none of it.
"""

from __future__ import annotations

import pytest

from infotbm_mcp.models import TransportMode
from infotbm_mcp.resolve import AmbiguousStopError, mode_lookup, stop_group, stop_group_candidates

from .conftest import (
    AMBIGUOUS_SHORT_NAME,
    BUS_SHORT_NAME,
    BUS_STOP2_ID,
    GAMBETTA1_ID,
    GAMBETTA1_NAME,
    GAMBETTA2_NAME,
    ISOLATED_ID,
    PLAT_A_ID,
    PLAT_B_ID,
    PLAT_C_ID,
    STATION_ID,
    STATION_NAME,
    TRAM_ROUTE_ID,
    TRAM_SHORT_NAME,
)


class TestStopGroupPriority:
    """Resolution order matters: the wrong branch silently returns the wrong stop."""

    def test_exact_stop_id_wins_over_a_colliding_stop_code(self, mini_gtfs_engine) -> None:
        """A stop_id match must not be shadowed by another stop's stop_code.

        ``ISOLATED_ID`` was deliberately given ``stop_code == PLAT_A_ID``, so
        this only resolves to the platform itself if the exact stop_id branch
        runs before the stop_code branch.
        """
        group = stop_group(mini_gtfs_engine, PLAT_A_ID)
        assert group is not None
        assert group.ids == [PLAT_A_ID]

    def test_station_expands_to_its_platforms_never_itself(self, mini_gtfs_engine) -> None:
        """SIRI never answers for a parent station, only for its platforms."""
        group = stop_group(mini_gtfs_engine, STATION_ID)
        assert group is not None
        assert STATION_ID not in group.ids
        assert set(group.ids) == {PLAT_A_ID, PLAT_B_ID}

    def test_platforms_are_ranked_by_service_volume_descending(self, mini_gtfs_engine) -> None:
        """The busiest platform must be first, since it is used as the primary one."""
        group = stop_group(mini_gtfs_engine, STATION_ID)
        assert group is not None
        assert group.ids == [PLAT_A_ID, PLAT_B_ID]
        assert group.primary.id == PLAT_A_ID

    def test_unserved_platform_is_excluded_from_the_group(self, mini_gtfs_engine) -> None:
        """A platform with zero scheduled calls is never offered as an answer."""
        group = stop_group(mini_gtfs_engine, STATION_ID)
        assert group is not None
        assert PLAT_C_ID not in group.ids

    def test_exact_name_beats_a_partial_name_match(self, mini_gtfs_engine) -> None:
        """'Gambetta' must resolve to itself, not to 'Gambetta - Madère'."""
        group = stop_group(mini_gtfs_engine, GAMBETTA1_NAME)
        assert group is not None
        assert group.name == GAMBETTA1_NAME
        assert group.ids == [GAMBETTA1_ID]

    def test_partial_name_still_resolves_when_nothing_matches_exactly(
        self, mini_gtfs_engine
    ) -> None:
        """A substring of an unserved-elsewhere name still falls back to ILIKE."""
        group = stop_group(mini_gtfs_engine, "Madère")
        assert group is not None
        assert group.name == GAMBETTA2_NAME

    def test_accentless_lowercase_name_resolves_like_find_stop(self, mini_gtfs_engine) -> None:
        """'begles' must find 'Bègles Terminus', as find_stop already does."""
        group = stop_group(mini_gtfs_engine, "begles")
        assert group is not None
        assert group.name == "Bègles Terminus"
        assert group.ids == [BUS_STOP2_ID]

    def test_accentless_exact_name_still_beats_a_longer_partial(
        self, mini_gtfs_engine
    ) -> None:
        """'gambetta' is Gambetta itself, never the longer 'Gambetta - Madère'."""
        group = stop_group(mini_gtfs_engine, "GAMBETTA")
        assert group is not None
        assert group.ids == [GAMBETTA1_ID]

    def test_partial_name_reports_ambiguity(self, mini_gtfs_engine) -> None:
        """A weak name must not silently choose between different places."""
        with pytest.raises(AmbiguousStopError) as error:
            stop_group(mini_gtfs_engine, "gamb")
        assert [group.name for group in error.value.candidates] == [
            GAMBETTA1_NAME, GAMBETTA2_NAME,
        ]

    def test_partial_candidates_are_bounded(self, mini_gtfs_engine) -> None:
        """Candidate lookup exposes a small deterministic set of alternatives."""
        candidates = stop_group_candidates(mini_gtfs_engine, "gamb", limit=1)
        assert [group.name for group in candidates] == [GAMBETTA1_NAME]

    def test_partial_accentless_name_resolves(self, mini_gtfs_engine) -> None:
        """'madere' without its accent still reaches 'Gambetta - Madère'."""
        group = stop_group(mini_gtfs_engine, "madere")
        assert group is not None
        assert group.name == GAMBETTA2_NAME

    def test_unknown_reference_returns_none(self, mini_gtfs_engine) -> None:
        """A reference matching nothing at all must not raise, just return None."""
        assert stop_group(mini_gtfs_engine, "NoSuchPlaceInBordeaux") is None

    def test_blank_reference_returns_none(self, mini_gtfs_engine) -> None:
        """An empty or whitespace-only reference is rejected before any query."""
        assert stop_group(mini_gtfs_engine, "   ") is None

    def test_homonym_stop_is_a_group_of_its_own(self, mini_gtfs_engine) -> None:
        """The isolated stop sharing the station's name resolves by its own id."""
        group = stop_group(mini_gtfs_engine, ISOLATED_ID)
        assert group is not None
        assert group.ids == [ISOLATED_ID]
        assert group.name == STATION_NAME


class TestModeLookup:
    """Real-time feeds never say what kind of vehicle runs a line."""

    def test_maps_route_id_to_mode(self, mini_gtfs_engine) -> None:
        """Every route_id in the feed resolves to its GTFS route_type mode."""
        by_id, _ = mode_lookup(mini_gtfs_engine)
        assert by_id[TRAM_ROUTE_ID] == TransportMode.TRAM
        assert by_id["11"] == TransportMode.BUS

    def test_maps_unambiguous_short_name_to_mode(self, mini_gtfs_engine) -> None:
        """A short name carried by a single mode resolves to that mode."""
        _, by_name = mode_lookup(mini_gtfs_engine)
        assert by_name[TRAM_SHORT_NAME.lower()] == TransportMode.TRAM
        assert by_name[BUS_SHORT_NAME.lower()] == TransportMode.BUS

    def test_omits_short_name_shared_by_two_different_modes(self, mini_gtfs_engine) -> None:
        """An ambiguous short name must be absent, not guessed at."""
        _, by_name = mode_lookup(mini_gtfs_engine)
        assert AMBIGUOUS_SHORT_NAME.lower() not in by_name
