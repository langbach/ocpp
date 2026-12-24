"""Decide which charging session an OCPP 1.6 message belongs to.

Everything here is read-only and free of Home Assistant: the caller takes a
snapshot of what it knows, asks one question, and decides itself what to do with
an answer that is not a match.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from enum import Enum


class Result(Enum):
    """How certain the lookup is."""

    MATCHED = "matched"
    UNKNOWN = "unknown"
    AMBIGUOUS = "ambiguous"


class Session(Enum):
    """Which session on its connector a message belongs to."""

    RUNNING = "running"
    NEW = "new"
    ENDED = "ended"


@dataclass(frozen=True)
class Match:
    """The answer to a lookup; the details are only set when it matched."""

    result: Result
    connector: int | None = None
    session: Session | None = None


UNKNOWN = Match(Result.UNKNOWN)
AMBIGUOUS = Match(Result.AMBIGUOUS)


@dataclass(frozen=True)
class SessionLookup:
    """A snapshot of the transaction ids known per connector; 0 means none."""

    connectors: int = 1
    # The configured and the reported number of connectors are both 1.
    single_connector: bool = False
    active: Mapping[int, int] = field(default_factory=dict)
    # The ids the transaction sensors show.
    recorded: Mapping[int, int] = field(default_factory=dict)
    # The last transaction seen to stop.
    ended: Mapping[int, int] = field(default_factory=dict)
    # Recent transactions known to be over, the last one included.
    past: Mapping[int, Collection[int]] = field(default_factory=dict)
    # The transactions that were running when the store was last written.
    saved: Mapping[int, int] = field(default_factory=dict)
    # Connectors whose session may or may not have ended.
    held: frozenset[int] = frozenset()
    # The station-wide id; only older single-connector stations need it.
    station_id: int = 0

    def live_connectors(self) -> list[int]:
        """Return the connectors that have a transaction recorded anywhere."""
        live = {c for c, tx in self.active.items() if tx}
        live.update(c for c in self._numbered() if self.recorded.get(c))
        return sorted(live)

    def unsafe_ids(self) -> set[int]:
        """Return the ids a held connector may still own."""
        ids = {ids.get(c, 0) for c in self.held for ids in (self.active, self.recorded)}
        return ids - {0}

    def is_saved(self, connector: int, tx: int) -> bool:
        """Match a single saved transaction before connector discovery completes."""
        return (
            self.single_connector
            and connector == 1
            and tx > 0
            and len(self.saved) == 1
            and self.saved.get(connector) == tx
        )

    def for_stop(self, tx: int) -> Match:
        """Find the connector whose transaction a StopTransaction names.

        A session that is over is an answer too (`Session.ENDED`), also when
        several had the id: such a stop must never affect another session.
        """
        if not tx:
            return UNKNOWN
        for owners in (
            [c for c, active in self.active.items() if active and active == tx],
            [c for c in self._numbered() if self.recorded.get(c, 0) == tx],
        ):
            if len(owners) == 1:
                return Match(Result.MATCHED, owners[0])
            if owners:
                return AMBIGUOUS
        over = [c for c, ids in self.past.items() if tx in ids]
        if len(over) == 1:
            return Match(Result.MATCHED, over[0], Session.ENDED)
        if over:
            return Match(Result.AMBIGUOUS, session=Session.ENDED)
        return UNKNOWN

    def for_remote_stop(self, tx: int, *, allow_station_id: bool) -> Match:
        """Find the connector a RemoteStopTransaction would stop.

        Stricter than a stop the charger reports: any sign that the transaction
        has ended, or that the id is not the connector's own, rules it out.
        """
        if not tx:
            return UNKNOWN
        live = self.live_connectors()
        owners = [
            c for c in live if tx in (self.active.get(c, 0), self.recorded.get(c, 0))
        ]
        if not live and allow_station_id and self.station_id == tx:
            owners = [1]
        if not owners:
            return UNKNOWN
        owner = owners[0]
        if (
            len(owners) > 1
            or owner in self.held
            or tx in self.unsafe_ids()
            or self.active.get(owner, 0) not in (0, tx)
            or self.recorded.get(owner, 0) not in (0, tx)
        ):
            return AMBIGUOUS
        if self.ended.get(owner) == tx:
            return UNKNOWN
        return Match(Result.MATCHED, owner)

    def is_before_ended(self, connector: int, tx: int) -> bool:
        """Return whether a reading is from before the saved session that ended.

        Our allocated ids increase, so an older queued reading cannot be the
        first sighting of a new session.
        """
        ended = self.ended.get(connector, 0)
        return 0 < tx < ended and (
            self.is_saved(connector, ended) or self.is_saved(connector, tx)
        )

    def is_saved_successor(self, connector: int, tx: int) -> bool:
        """Return whether the store confirms a later session than the active one."""
        return tx > self.active.get(connector, 0) > 0 and tx == self.saved.get(
            connector, 0
        )

    def for_reading(self, connector: int, tx: int, *, closing: bool) -> Match:
        """Find the session on the connector that a meter reading belongs to.

        A transaction's closing values arrive after its StopTransaction, so
        taking their id for a new session would revive the one that just ended.
        A charger says so with a Transaction.End context (`closing`), but OCPP
        leaves that field optional, so fall back to the id of the transaction
        last seen to stop on this connector. The context speaks only for the id
        it comes with: closing values for some other transaction, arriving while
        one is known on this connector, end nothing here. Readings of a session
        before the last one are too old to say anything.
        """
        active = self.active.get(connector, 0)
        recorded = self.recorded.get(connector, 0)
        if not tx:
            return UNKNOWN
        if (active or recorded) in (0, tx) and (
            closing or tx == self.ended.get(connector, 0)
        ):
            session = Session.ENDED
        elif tx == active:
            session = Session.RUNNING
        elif not active and not recorded and tx not in self.past.get(connector, ()):
            session = Session.NEW
        else:
            return UNKNOWN
        return Match(Result.MATCHED, connector, session)

    def _numbered(self) -> range:
        return range(1, self.connectors + 1)
