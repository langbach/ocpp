"""Which session an OCPP 1.6 message belongs to."""

import subprocess
import sys
from pathlib import Path

import pytest

from custom_components.ocpp.session_lookup import (
    AMBIGUOUS,
    UNKNOWN,
    Match,
    Result,
    Session,
    SessionLookup,
)


def _on(connector: int, session: Session | None = None) -> Match:
    return Match(Result.MATCHED, connector, session)


def test_module_needs_no_home_assistant():
    """The lookup loads on its own, without Home Assistant or the OCPP library."""
    path = Path(sys.modules[SessionLookup.__module__].__file__)
    code = (
        "import runpy, sys; runpy.run_path(sys.argv[1]); "
        "assert not {'homeassistant', 'ocpp'} & set(sys.modules)"
    )
    subprocess.run([sys.executable, "-c", code, str(path)], check=True)


@pytest.mark.parametrize(
    ("active", "recorded", "expected"),
    [
        ({1: 7, 2: 8}, {}, _on(2)),
        # The running id decides, also when another connector's sensor shows it.
        ({2: 8}, {1: 8}, _on(2)),
        ({}, {2: 8}, _on(2)),
        ({1: 8, 2: 8}, {}, AMBIGUOUS),
        ({}, {1: 8, 2: 8}, AMBIGUOUS),
        # Unknown, even though only one connector is live.
        ({1: 7}, {1: 7}, UNKNOWN),
        # Connectors the charger does not have are not looked at.
        ({}, {3: 8}, UNKNOWN),
    ],
)
def test_stop(active, recorded, expected):
    """A stop belongs to the one connector that has its id."""
    sessions = SessionLookup(connectors=2, active=active, recorded=recorded)
    assert sessions.for_stop(8) == expected


@pytest.mark.parametrize(
    ("active", "past", "expected"),
    [
        ({1: 9}, {1: [7, 8]}, _on(1, Session.ENDED)),
        # A running session goes first when a charger uses an id twice.
        ({2: 8}, {1: [8]}, _on(2)),
        ({}, {1: [8], 2: [8]}, Match(Result.AMBIGUOUS, session=Session.ENDED)),
        ({1: 9}, {1: [7]}, UNKNOWN),
    ],
)
def test_stop_for_an_ended_session(active, past, expected):
    """A stop for a session that is over is recognised as such."""
    assert SessionLookup(active=active, past=past).for_stop(8) == expected


def test_stop_without_id():
    """No id is not an id that an idle connector has."""
    assert SessionLookup(active={1: 0}, recorded={1: 0}).for_stop(0) == UNKNOWN


def test_reading_of_an_older_session():
    """Only the last session that ended can still get readings."""
    sessions = SessionLookup(ended={1: 9}, past={1: [8, 9]})
    assert sessions.for_reading(1, 8, closing=False) == UNKNOWN


@pytest.mark.parametrize(
    ("known", "expected"),
    [
        ({"active": {1: 7, 2: 8}, "recorded": {1: 7, 2: 8}}, _on(2)),
        ({"recorded": {2: 8}}, _on(2)),
        ({"active": {1: 7}}, UNKNOWN),
        ({"active": {2: 8}, "ended": {2: 8}}, UNKNOWN),
        ({"active": {1: 8, 2: 8}}, AMBIGUOUS),
        ({"active": {2: 8}, "held": frozenset({2})}, AMBIGUOUS),
        ({"active": {2: 8}, "recorded": {2: 7}}, AMBIGUOUS),
        ({"active": {2: 7}, "recorded": {2: 8}}, AMBIGUOUS),
        ({"connectors": 1, "station_id": 8}, _on(1)),
        ({"connectors": 1, "station_id": 8, "held": frozenset({1})}, AMBIGUOUS),
        # Never when the connector's own session is known.
        ({"connectors": 1, "station_id": 8, "active": {1: 7}}, UNKNOWN),
    ],
)
def test_remote_stop(known, expected):
    """A remote stop needs an owner without any sign against it."""
    sessions = SessionLookup(**{"connectors": 2} | known)
    assert sessions.for_remote_stop(8, allow_station_id=True) == expected


def test_remote_stop_station_id_needs_permission():
    """The station-wide id is only used when the caller allows it."""
    sessions = SessionLookup(station_id=8)
    assert sessions.for_remote_stop(8, allow_station_id=False) == UNKNOWN


def test_remote_stop_without_id():
    """No id is not an id that an idle connector has."""
    sessions = SessionLookup(active={1: 0}, recorded={1: 8})
    assert sessions.for_remote_stop(0, allow_station_id=True) == UNKNOWN


@pytest.mark.parametrize(
    ("active", "recorded", "ended", "closing", "expected"),
    [
        (8, 8, 0, False, _on(1, Session.RUNNING)),
        (0, 0, 0, False, _on(1, Session.NEW)),
        (0, 0, 7, False, _on(1, Session.NEW)),
        (0, 0, 8, False, _on(1, Session.ENDED)),
        (0, 0, 0, True, _on(1, Session.ENDED)),
        (8, 8, 0, True, _on(1, Session.ENDED)),
        (0, 8, 0, True, _on(1, Session.ENDED)),
        # Another session is known here, so these end nothing.
        (9, 9, 0, True, UNKNOWN),
        (9, 9, 8, False, UNKNOWN),
        (0, 9, 0, False, UNKNOWN),
        (0, 9, 0, True, UNKNOWN),
        (0, 8, 0, False, UNKNOWN),
    ],
)
def test_reading(active, recorded, ended, closing, expected):
    """A reading belongs to the running, a new or the ended session."""
    sessions = SessionLookup(
        active={1: active}, recorded={1: recorded}, ended={1: ended}
    )
    assert sessions.for_reading(1, 8, closing=closing) == expected


def test_reading_without_id():
    """A reading without a transaction id belongs to no session."""
    assert SessionLookup().for_reading(1, 0, closing=True) == UNKNOWN


def test_saved_session():
    """A saved id only counts for a lone session on a single connector."""
    assert SessionLookup(single_connector=True, saved={1: 8}).is_saved(1, 8)
    assert not SessionLookup(single_connector=True, saved={1: 8}).is_saved(1, 7)
    assert not SessionLookup(single_connector=True, saved={1: 8, 2: 9}).is_saved(1, 8)
    assert not SessionLookup(saved={1: 8}).is_saved(1, 8)


def test_reading_before_the_ended_session():
    """An older reading is recognised only once the saved session has ended."""
    sessions = SessionLookup(single_connector=True, saved={1: 8}, ended={1: 8})
    assert sessions.is_before_ended(1, 7)
    assert not sessions.is_before_ended(1, 8)
    assert not sessions.is_before_ended(1, 0)
    assert not SessionLookup(ended={1: 8}).is_before_ended(1, 7)
    sessions = SessionLookup(single_connector=True, saved={1: 7}, ended={1: 8})
    assert sessions.is_before_ended(1, 7)
    assert not sessions.is_before_ended(1, 6)


def test_saved_successor():
    """The store can confirm a later session than the restored one."""
    assert SessionLookup(active={1: 7}, saved={1: 8}).is_saved_successor(1, 8)
    assert not SessionLookup(active={1: 7}, saved={1: 9}).is_saved_successor(1, 8)
    assert not SessionLookup(active={1: 9}, saved={1: 8}).is_saved_successor(1, 8)
    assert not SessionLookup(saved={1: 8}).is_saved_successor(1, 8)


def test_live_and_unsafe():
    """Live covers both sources; unsafe covers both ids of a held connector."""
    sessions = SessionLookup(
        connectors=2, active={1: 7, 2: 0}, recorded={1: 6, 2: 9}, held=frozenset({1})
    )
    assert sessions.live_connectors() == [1, 2]
    assert sessions.unsafe_ids() == {6, 7}
