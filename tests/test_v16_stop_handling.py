"""Late, repeated and unknown StopTransactions (OCPP 1.6)."""

from types import SimpleNamespace

import pytest

from custom_components.ocpp import ocppv16
from custom_components.ocpp.enums import HAChargerSession as Session

from .test_v16_periodic_register import _reading
from .test_v16_transaction_identity import _mk_cp, _settle, frozen_time  # noqa: F401

REGISTER = "Energy.Active.Import.Register"
REASON = "Stop.Reason"
UNKNOWN_ID = 4242


async def _charger(hass, *starts, connectors=2):
    """Return a charger, its transactions, and the session ends it reports."""
    cp = _mk_cp(hass, connectors=connectors)
    await _settle(hass, cp)
    ends = []
    cp.session_controller = SimpleNamespace(
        on_transaction_start=lambda *_: None,
        on_transaction_end=lambda *ended: ends.append(ended),
    )
    txs = [cp.on_start_transaction(c, "tag", c * 100000).transaction_id for c in starts]
    return cp, txs, ends


def _stop(cp, tx, kwh, reason=None):
    fields = {"reason": reason} if reason else {}
    result = cp.on_stop_transaction(
        round(kwh * 1000), "2026-12-19T17:04:59Z", tx, **fields
    )
    assert result.id_tag_info["status"] == "Accepted"


def _energy(cp, connector):
    return cp._metrics[(connector, Session.session_energy)].value


async def test_repeated_stop_does_not_end_another_session(hass):
    """The only session left is not the one a repeated stop names."""
    cp, (tx, other), ends = await _charger(hass, 1, 2)
    _stop(cp, tx, 106, "Local")
    _stop(cp, tx, 101)
    assert cp._active_tx == {1: 0, 2: other}
    assert not cp._tx_indeterminate
    assert ends == [(1, tx)]
    assert _energy(cp, 1) == 6
    assert cp._metrics[(1, REASON)].value == "Local"


@pytest.mark.parametrize("peer", [False, True])
@pytest.mark.parametrize("adopted", [False, True])
async def test_late_stop_does_not_end_a_newer_session(hass, peer, adopted):
    """A stop for a session that has ended leaves the next one alone."""
    cp, (tx, *other), ends = await _charger(hass, *((1, 2) if peer else (1,)))
    _stop(cp, tx, 101)
    newer = tx + 10
    if not adopted:
        newer = cp.on_start_transaction(1, "tag", 101000).transaction_id
    cp.on_meter_values(1, [_reading(10, 102)], transaction_id=newer)
    _stop(cp, tx, 101)
    assert cp._active_tx.get(2, 0) == (other[0] if peer else 0)
    assert cp._active_tx[1] == newer
    assert not cp._tx_indeterminate
    assert ends == [(1, tx)]


@pytest.mark.parametrize("starts", [(1,), (1, 2)])
async def test_unknown_stop_waits_for_evidence(hass, starts):
    """An unknown id ends no session, not even the only one."""
    cp, txs, ends = await _charger(hass, *starts)
    _stop(cp, UNKNOWN_ID, 105, "Local")
    assert list(cp._active_tx.values()) == txs
    assert cp._tx_indeterminate == set(starts)
    # The next reading shows that the session is running.
    cp.on_meter_values(1, [_reading(10, 106)], transaction_id=txs[0])
    assert 1 not in cp._tx_indeterminate
    assert cp._active_tx[1] == txs[0]
    assert ends == []


@pytest.mark.parametrize("repeats", [1, 2])
async def test_status_ends_the_session_of_an_unknown_stop(hass, repeats):
    """Once the charger reports idle, the stop supplies the final figures."""
    cp, (tx,), ends = await _charger(hass, 1, connectors=1)
    for _ in range(repeats):
        _stop(cp, UNKNOWN_ID, 105, "Local")
    cp.on_status_notification(1, "NoError", "Finishing")
    assert cp._active_tx[1] == 0
    assert ends == [(1, tx)]
    assert _energy(cp, 1) == 5
    assert cp._metrics[(1, REASON)].value == "Local"
    # It has been used, so it says nothing about the next session.
    newer = cp.on_start_transaction(1, "tag", 105000).transaction_id
    _stop(cp, UNKNOWN_ID, 105, "Local")
    assert cp._active_tx[1] == newer
    assert not cp._tx_indeterminate


async def test_stop_after_a_status_ended_its_session(hass):
    """The final figures still belong to that session, but only once."""
    cp, (tx, other), ends = await _charger(hass, 1, 2)
    _stop(cp, UNKNOWN_ID, 150)
    cp.on_status_notification(2, "NoError", "Charging")
    cp.on_status_notification(1, "NoError", "Finishing")
    token = cp._session_tokens[1]
    cp.on_meter_values(1, [_reading(54, 8, measurand="Current.Import", unit="A")])
    _stop(cp, tx, 106, "Local")
    _stop(cp, tx, 101, "Remote")
    assert cp._active_tx == {1: 0, 2: other}
    assert ends == [(1, tx)]
    assert _energy(cp, 1) == 6
    assert cp._metrics[(1, REASON)].value == "Local"
    assert cp._metrics[(1, "Current.Import")].value == 0
    # Nothing changed for a remote start that waits to be sent.
    assert cp._session_tokens[1] is token


async def test_own_stop_replaces_figures_from_an_unknown_one(hass):
    """The stop that names the session knows its figures best."""
    cp, (tx, _), ends = await _charger(hass, 1, 2)
    _stop(cp, UNKNOWN_ID, 250)
    cp.on_status_notification(1, "NoError", "Finishing")
    _stop(cp, tx, 106, "Local")
    assert _energy(cp, 1) == 6
    assert cp._metrics[(1, REASON)].value == "Local"
    assert ends == [(1, tx)]


async def test_late_stop_leaves_the_figures_of_a_newer_session(hass):
    """The figures on display are the newer session's."""
    cp, (tx, _), _ = await _charger(hass, 1, 2)
    _stop(cp, UNKNOWN_ID, 150)
    cp.on_status_notification(1, "NoError", "Finishing")
    cp.on_meter_values(1, [_reading(1, 110)], transaction_id=tx + 10)
    cp.on_meter_values(1, [_reading(2, 111)], transaction_id=tx + 10)
    energy = _energy(cp, 1)
    _stop(cp, tx, 150, "Local")
    assert _energy(cp, 1) == energy
    assert cp._metrics[(1, REASON)].value != "Local"


async def test_repeated_stop_keeps_figures_a_status_has_claimed(hass):
    """A stop that was held and then claimed is not applied a second time."""
    cp, _, _ = await _charger(hass)
    cp.on_meter_values(1, [_reading(50, 100)], transaction_id=77)
    cp.on_meter_values(2, [_reading(50, 200)], transaction_id=77)
    _stop(cp, 77, 106, "Local")
    cp.on_status_notification(1, "NoError", "Finishing")
    cp.on_status_notification(2, "NoError", "Charging")
    _stop(cp, 77, 201, "Remote")
    assert cp._active_tx == {1: 0, 2: 0}
    _stop(cp, 77, 103)
    assert (_energy(cp, 1), _energy(cp, 2)) == (6, 1)
    assert cp._metrics[(1, REASON)].value == "Local"
    assert cp._metrics[(2, REASON)].value == "Remote"


@pytest.mark.parametrize("late", [101, 104])
@pytest.mark.parametrize("last", [103, None])
async def test_late_reading_keeps_the_final_energy(hass, late, last):
    """A reading from before the stop can't take energy from the session."""
    cp, (tx,), _ = await _charger(hass, 1, connectors=1)
    if last:
        cp.on_meter_values(1, [_reading(50, last)], transaction_id=tx)
    _stop(cp, tx, 105)
    second = 40 if last and late < last else 55
    cp.on_meter_values(1, [_reading(second, late)], transaction_id=tx)
    assert _energy(cp, 1) == 5
    assert cp._metrics[(1, REGISTER)].value == max(last or 0, late)
    assert cp._active_tx[1] == 0


async def test_closing_values_can_still_add_energy(hass):
    """Session energy from the closing values is final, whatever its order."""
    cp, _, _ = await _charger(hass, connectors=1)
    tx = cp.on_start_transaction(1, "tag", 0).transaction_id
    cp.on_meter_values(1, [_reading(10, 4)], transaction_id=tx)
    _stop(cp, tx, 5)
    cp.on_meter_values(
        1, [_reading(20, 5, context="Transaction.End")], transaction_id=tx
    )
    assert _energy(cp, 1) == 5


async def test_reading_of_an_older_session_does_not_reopen_it(hass):
    """Not only the last session is remembered as over."""
    cp, (first,), _ = await _charger(hass, 1, connectors=1)
    _stop(cp, first, 105)
    second = cp.on_start_transaction(1, "tag", 105000).transaction_id
    _stop(cp, second, 107)
    cp.on_meter_values(1, [_reading(10, 104)], transaction_id=first)
    assert cp._active_tx[1] == 0
    assert _energy(cp, 1) == 2


async def test_new_session_never_gets_the_id_of_a_stop(hass, frozen_time):  # noqa: F811
    """Within one second, a new session still gets an id of its own."""
    cp, (tx,), _ = await _charger(hass, 1)
    _stop(cp, tx, 101)
    _stop(cp, tx + 1, 101)
    newer = cp.on_start_transaction(1, "tag", 101000).transaction_id
    assert newer != tx + 1
    assert cp._stop_owner(newer, allow_legacy=False) == 1


async def test_ended_sessions_are_forgotten_in_time(hass):
    """The number of remembered sessions is limited."""
    cp, _, _ = await _charger(hass)
    for _ in range(ocppv16._PAST_TX_KEPT + 5):
        _stop(cp, cp.on_start_transaction(1, "tag", 0).transaction_id, 1)
    assert len(cp._past_tx[1]) == ocppv16._PAST_TX_KEPT


async def test_stop_without_an_id_is_unknown(hass):
    """An idle connector has no id, which is not the same as the id 0."""
    cp, (tx,), ends = await _charger(hass, 2)
    _stop(cp, 0, 201)
    assert cp._active_tx[2] == tx
    assert cp._tx_indeterminate == {2}
    assert ends == []
