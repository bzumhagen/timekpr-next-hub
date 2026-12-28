"""TimekprEnforcer reconnecting after timekprd goes away.

timekpr's own connector, on a failed call, clears its interface and
schedules its retries on a GLib timer -- which never fires in the agent,
since it runs no main loop. The enforcer used to cache "connected" forever,
so every call after a timekprd restart failed until the agent itself was
restarted.

Built with `__new__` around a fake connector: constructing a real
TimekprEnforcer imports timekpr itself, which CI doesn't have.
"""

from __future__ import annotations

from timekpr_hub_agent.enforcer import TimekprEnforcer


class FakeConnector:
    """Mimics `timekprAdminConnector`'s connection bookkeeping: a call on a
    dead connection returns an error and clears the interface (as its
    `initTimekprConnection(False, True)` reschedule does), and
    `initTimekprConnection` only succeeds while the daemon is up."""

    def __init__(self) -> None:
        self.daemon_up = True
        self._timekprUserAdminDbusInterface = None
        self.connect_attempts = 0
        self.calls = 0

    def initTimekprConnection(self, pTryOnce, pRescheduleConnection=False, pCLI=None):
        self.connect_attempts += 1
        self._timekprUserAdminDbusInterface = object() if self.daemon_up else None

    def setTimeLimitForWeek(self, username, limit_s):
        self.calls += 1
        if not self.daemon_up or self._timekprUserAdminDbusInterface is None:
            self._timekprUserAdminDbusInterface = None
            return -1, "connection lost"
        return 0, ""


def _enforcer(connector: FakeConnector) -> TimekprEnforcer:
    enforcer = TimekprEnforcer.__new__(TimekprEnforcer)
    enforcer._admin = connector
    enforcer._connected = False
    return enforcer


def test_connects_on_first_use():
    connector = FakeConnector()
    enforcer = _enforcer(connector)

    assert enforcer.set_time_limit_for_week("alice", 100) is True
    assert connector.connect_attempts == 1


def test_stays_connected_without_reconnecting_every_call():
    connector = FakeConnector()
    enforcer = _enforcer(connector)

    for _ in range(3):
        assert enforcer.set_time_limit_for_week("alice", 100) is True
    assert connector.connect_attempts == 1


def test_reconnects_once_timekprd_is_back_after_a_restart():
    connector = FakeConnector()
    enforcer = _enforcer(connector)
    assert enforcer.set_time_limit_for_week("alice", 100) is True

    # timekprd restarts: the call that hits the dead connection fails ...
    connector.daemon_up = False
    assert enforcer.set_time_limit_for_week("alice", 100) is False
    # ... calls while it's still down keep failing, without crashing ...
    assert enforcer.set_time_limit_for_week("alice", 100) is False

    # ... and the first call after it's back reconnects and succeeds.
    connector.daemon_up = True
    assert enforcer.set_time_limit_for_week("alice", 100) is True
    assert enforcer.set_time_limit_for_week("alice", 100) is True
