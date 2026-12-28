"""run_tick-level regression tests for offline convergence, a device's
first tick for a user, and observe-mode handling, using FakeTimekprDaemon
(already validated against the real daemon -- see fake_timekpr.py's module
docstring) behind a minimal fake enforcer, and a
scripted fake hub client instead of a real HubClient. (tests/e2e drives the
real HubClient/urllib and a real hub against this same run_tick -- see its
harness.py module docstring for why both are worth having.)
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from timekpr_hub_agent import state as state_mod
from timekpr_hub_agent.hubclient import DeviceRevokedError, HubUnreachableError
from timekpr_hub_agent.policy_push import _apply_policy_push
from timekpr_hub_agent.tick import DEFAULT_OFFLINE_CAP_S, DEFAULT_OFFLINE_GRACE_S, run_tick

from tests.e2e.harness import FakeEnforcer
from tests.fakes.fake_timekpr import FakeTimekprDaemon


class ScriptedHub:
    """`responses` is a list of callables (payload) -> dict, or an
    exception instance/class to raise, consumed one per `sync()` call."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.payloads = []

    def sync(self, payload: dict) -> dict:
        self.payloads.append(payload)
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, type) and issubclass(item, Exception):
            raise item("scripted failure")
        return item(payload) if callable(item) else item


def _sync_response(
    username: str, *, effective_limit_today_s: int, global_spent_s: int, enforcement: str = "enforce"
):
    return {
        "hub_time": datetime.now(UTC).isoformat(),
        "hub_tz": "UTC",
        "day": datetime.now(UTC).date().isoformat(),
        "iso_week": "2026-W01",
        "month": "2026-01",
        "next_poll_ms": 20000,
        "users": [
            {
                "username": username,
                "global_spent_s": global_spent_s,
                "remote_spent_s": 0,
                "effective_limit_today_s": effective_limit_today_s,
                "effective_week_limit_s": effective_limit_today_s * 7,
                "effective_month_limit_s": effective_limit_today_s * 30,
                "enforcement": enforcement,
                "suppressed": False,
                "policy_version": 1,
                "policy": None,
            }
        ],
    }


def test_pre_enrollment_usage_is_credited_not_forgiven():
    """A device's first tick for a user must report whatever
    timekpr already shows as spent today, not reset to 0."""
    daemon = FakeTimekprDaemon(limit_today_s=7200)
    daemon.tick(500, active=True)  # already used 500s before the agent ever ran
    enforcer = FakeEnforcer({"alice": daemon})
    hub = ScriptedHub([_sync_response("alice", effective_limit_today_s=7200, global_spent_s=500)])
    state = state_mod.AgentState()

    run_tick(
        enforcer=enforcer, hub=hub, state=state, managed_users=["alice"], agent_version="0.1.0", tz_name="UTC"
    )

    assert hub.payloads[0]["users"][0]["cumulative_spent_s"] == 500
    assert state.users["alice"].cum_local_s == 500


def test_observe_enforcement_never_writes_a_local_limit():
    """An unmapped user (or a device explicitly set to observe-only) must
    not be converged toward the hub's placeholder 0/0 target."""
    daemon = FakeTimekprDaemon(limit_today_s=86400)
    daemon.tick(300, active=True)
    balance_before = daemon.balance_s
    enforcer = FakeEnforcer({"alice": daemon})
    hub = ScriptedHub(
        [_sync_response("alice", effective_limit_today_s=0, global_spent_s=0, enforcement="observe")]
    )
    state = state_mod.AgentState()

    run_tick(
        enforcer=enforcer, hub=hub, state=state, managed_users=["alice"], agent_version="0.1.0", tz_name="UTC"
    )

    assert daemon.balance_s == balance_before
    assert state.users["alice"].last_enforcement == "observe"


def test_offline_capped_policy_never_refunds_local_activity():
    """Converging every offline-past-grace tick to the stale
    last_global_spent_s would refund whatever the user used
    locally since the last hub contact -- an offline device would stop
    counting time at all. The estimate must only ever grow while offline.

    Uses a small effective limit (400s) so the offline cap (1800s) doesn't
    bind and the test isolates the refund behavior specifically, not the
    cap. Manually backdates last_hub_contact_utc rather than sleeping, to
    actually exercise the post-grace branch instead of the (also correct,
    separately tested) in-grace early return.
    """
    daemon = FakeTimekprDaemon(limit_today_s=7200)
    enforcer = FakeEnforcer({"alice": daemon})
    state = state_mod.AgentState()

    # Tick 1: online, establishes last_global_spent_s=100 and the
    # cum_local_at_contact_s baseline.
    hub = ScriptedHub([_sync_response("alice", effective_limit_today_s=400, global_spent_s=100)])
    daemon.tick(100, active=True)
    run_tick(
        enforcer=enforcer, hub=hub, state=state, managed_users=["alice"], agent_version="0.1.0", tz_name="UTC"
    )
    assert state.users["alice"].last_global_spent_s == 100

    # Simulate grace having expired (well past DEFAULT_OFFLINE_GRACE_S).
    state.users["alice"].last_hub_contact_utc -= DEFAULT_OFFLINE_GRACE_S + 60

    # Tick 2: hub unreachable, 200s more local activity accrues.
    daemon.tick(200, active=True)
    hub2 = ScriptedHub([HubUnreachableError("connection refused")])
    run_tick(
        enforcer=enforcer,
        hub=hub2,
        state=state,
        managed_users=["alice"],
        agent_version="0.1.0",
        tz_name="UTC",
    )

    # Time left must reflect the full 300s used so far (100 known-good +
    # 200 accrued offline: last_effective_limit_today_s(400) - G_est(300)),
    # not regress toward the stale 100s figure (400 - 100 = 300, which
    # would refund the 200s offline and look like nothing happened).
    time_left = daemon.limit_today_s - daemon.balance_s
    assert time_left == 100


def test_offline_capped_policy_still_enforces_the_cap():
    """The cap itself (DEFAULT_OFFLINE_CAP_S) must still bind when the
    hub's real effective limit is generous -- "never refund" doesn't mean
    "never limit"."""
    daemon = FakeTimekprDaemon(limit_today_s=86400)
    enforcer = FakeEnforcer({"alice": daemon})
    state = state_mod.AgentState()

    hub = ScriptedHub([_sync_response("alice", effective_limit_today_s=86400, global_spent_s=0)])
    run_tick(
        enforcer=enforcer, hub=hub, state=state, managed_users=["alice"], agent_version="0.1.0", tz_name="UTC"
    )
    state.users["alice"].last_hub_contact_utc -= DEFAULT_OFFLINE_GRACE_S + 60

    daemon.tick(DEFAULT_OFFLINE_CAP_S + 600, active=True)  # well past the offline cap
    hub2 = ScriptedHub([HubUnreachableError("still down")])
    run_tick(
        enforcer=enforcer,
        hub=hub2,
        state=state,
        managed_users=["alice"],
        agent_version="0.1.0",
        tz_name="UTC",
    )

    time_left = daemon.limit_today_s - daemon.balance_s
    assert time_left == 0  # locked out at the cap, not left running on the 86400s device limit


def test_revoked_device_relinquishes_control_instead_of_locking_out():
    """An admin removing a device (revoke or delete -- either 403s or 401s
    /sync, both raised as DeviceRevokedError) is a deliberate, authoritative
    "stop managing this machine" action, not an error condition like the
    hub being unreachable. It must not lock the user to zero time (the
    previous behavior, reusing the offline "closed" policy) -- it must
    touch nothing at all, so the machine reverts to local self-management
    at exactly whatever limit/balance it already had."""
    daemon = FakeTimekprDaemon(limit_today_s=7200)
    enforcer = FakeEnforcer({"alice": daemon})
    state = state_mod.AgentState()

    # Tick 1: online and enforcing normally.
    hub = ScriptedHub([_sync_response("alice", effective_limit_today_s=3600, global_spent_s=1000)])
    run_tick(
        enforcer=enforcer, hub=hub, state=state, managed_users=["alice"], agent_version="0.1.0", tz_name="UTC"
    )
    balance_before_revoke = daemon.balance_s
    assert state.users["alice"].last_enforcement == "enforce"

    # Tick 2: the device has been revoked. More local activity accrues in
    # the same tick, exactly as it would under real self-management.
    daemon.tick(200, active=True)
    hub2 = ScriptedHub([DeviceRevokedError("device token rejected: 403")])
    run_tick(
        enforcer=enforcer,
        hub=hub2,
        state=state,
        managed_users=["alice"],
        agent_version="0.1.0",
        tz_name="UTC",
    )

    # No DBUS write happened: BALANCE only moved by the daemon's own
    # tick(), never touched by set_time_left.
    assert daemon.balance_s == balance_before_revoke + 200
    assert state.users["alice"].last_enforcement == "revoked"


def test_offline_within_grace_makes_no_new_write():
    """Still within the grace window: keep enforcing the frozen last-known
    target, no new DBUS write (and thus no risk of a spurious correction
    from a momentary blip)."""
    daemon = FakeTimekprDaemon(limit_today_s=7200)
    enforcer = FakeEnforcer({"alice": daemon})
    state = state_mod.AgentState()

    hub = ScriptedHub([_sync_response("alice", effective_limit_today_s=7200, global_spent_s=0)])
    run_tick(
        enforcer=enforcer, hub=hub, state=state, managed_users=["alice"], agent_version="0.1.0", tz_name="UTC"
    )
    balance_after_first_tick = daemon.balance_s

    hub2 = ScriptedHub([HubUnreachableError("blip")])
    run_tick(
        enforcer=enforcer,
        hub=hub2,
        state=state,
        managed_users=["alice"],
        agent_version="0.1.0",
        tz_name="UTC",
    )

    assert daemon.balance_s == balance_after_first_tick


def test_offline_grace_and_cap_defaults_are_positive():
    # Sanity check the module-level constants haven't been accidentally
    # zeroed -- the tests above rely on a real grace window existing.
    assert DEFAULT_OFFLINE_GRACE_S > 0
    assert DEFAULT_OFFLINE_CAP_S > 0


def test_active_span_start_never_overlaps_the_previous_ticks_end():
    """The hub-undercount fix: a span's start is clamped to the previous
    tick's own emitted end (state.last_tick_utc), not fabricated as
    `now - burned_s` from scratch every time. Real wall-clock time between
    the two run_tick() calls below is milliseconds, far less than the 300s
    burned each tick -- without the clamp, the second span's naive start
    (now2 - 300s) would land well BEFORE the first span's end, and the
    hub's range_agg union would silently swallow that overlap."""
    daemon = FakeTimekprDaemon(limit_today_s=7200)
    enforcer = FakeEnforcer({"alice": daemon})
    state = state_mod.AgentState()

    daemon.tick(300, active=True)
    hub = ScriptedHub([_sync_response("alice", effective_limit_today_s=7200, global_spent_s=300)])
    run_tick(
        enforcer=enforcer, hub=hub, state=state, managed_users=["alice"], agent_version="0.1.0", tz_name="UTC"
    )
    first_spans = hub.payloads[0]["users"][0]["active_spans"]
    assert len(first_spans) == 1
    first_end = datetime.fromisoformat(first_spans[0]["end"])

    daemon.tick(300, active=True)
    hub2 = ScriptedHub([_sync_response("alice", effective_limit_today_s=7200, global_spent_s=600)])
    run_tick(
        enforcer=enforcer,
        hub=hub2,
        state=state,
        managed_users=["alice"],
        agent_version="0.1.0",
        tz_name="UTC",
    )
    second_spans = hub2.payloads[0]["users"][0]["active_spans"]
    assert len(second_spans) == 1
    second_start = datetime.fromisoformat(second_spans[0]["start"])

    assert second_start >= first_end


def test_failed_sync_buffers_the_span_and_the_next_success_replays_it():
    """A sync that fails to reach the hub must not lose that tick's
    activity from the wall-clock union forever -- it's buffered
    (UserState.pending_spans) and resent alongside the next successful
    tick's own span."""
    daemon = FakeTimekprDaemon(limit_today_s=7200)
    enforcer = FakeEnforcer({"alice": daemon})
    state = state_mod.AgentState()

    daemon.tick(300, active=True)
    hub_fail = ScriptedHub([HubUnreachableError("down")])
    run_tick(
        enforcer=enforcer,
        hub=hub_fail,
        state=state,
        managed_users=["alice"],
        agent_version="0.1.0",
        tz_name="UTC",
    )
    assert len(state.users["alice"].pending_spans) == 1

    daemon.tick(300, active=True)
    hub_ok = ScriptedHub([_sync_response("alice", effective_limit_today_s=7200, global_spent_s=600)])
    run_tick(
        enforcer=enforcer,
        hub=hub_ok,
        state=state,
        managed_users=["alice"],
        agent_version="0.1.0",
        tz_name="UTC",
    )

    sent_spans = hub_ok.payloads[0]["users"][0]["active_spans"]
    assert len(sent_spans) == 2  # the buffered one, then this tick's own
    assert state.users["alice"].pending_spans == []  # cleared once it reaches the hub


def test_now_override_is_ignored_without_debug_clock():
    """The `now=`/`debug_clock=` escape hatch (tests/e2e/harness.py) must be
    inert unless debug_clock=True is passed explicitly -- a caller that
    passes `now=` alone (accidentally or otherwise) must still get the real
    wall clock, so the guard can't be quietly bypassed later."""
    daemon = FakeTimekprDaemon(limit_today_s=7200)
    enforcer = FakeEnforcer({"alice": daemon})
    hub = ScriptedHub([_sync_response("alice", effective_limit_today_s=7200, global_spent_s=0)])
    state = state_mod.AgentState()

    far_future = datetime(2999, 1, 1, tzinfo=UTC)
    run_tick(
        enforcer=enforcer,
        hub=hub,
        state=state,
        managed_users=["alice"],
        agent_version="0.1.0",
        tz_name="UTC",
        now=far_future,  # debug_clock deliberately omitted (defaults False)
    )

    sent_agent_time = datetime.fromisoformat(hub.payloads[0]["agent_time"])
    assert sent_agent_time.year != 2999


def test_now_override_is_honored_with_debug_clock():
    daemon = FakeTimekprDaemon(limit_today_s=7200)
    enforcer = FakeEnforcer({"alice": daemon})
    hub = ScriptedHub([_sync_response("alice", effective_limit_today_s=7200, global_spent_s=0)])
    state = state_mod.AgentState()

    fixed = datetime(2030, 6, 15, 12, 0, 0, tzinfo=UTC)
    run_tick(
        enforcer=enforcer,
        hub=hub,
        state=state,
        managed_users=["alice"],
        agent_version="0.1.0",
        tz_name="UTC",
        debug_clock=True,
        now=fixed,
    )

    assert hub.payloads[0]["agent_time"] == fixed.isoformat()


def test_activity_state_is_draining_when_burning_and_idle_when_not():
    """Ground truth for draining vs. idle is the tick-over-tick burn delta,
    not a separate idle-hint field -- a tick with no new activity while
    still logged in must report 'idle', not 'draining'."""
    daemon = FakeTimekprDaemon(limit_today_s=7200)
    enforcer = FakeEnforcer({"alice": daemon})
    state = state_mod.AgentState()

    daemon.tick(300, active=True)
    hub = ScriptedHub([_sync_response("alice", effective_limit_today_s=7200, global_spent_s=300)])
    run_tick(
        enforcer=enforcer, hub=hub, state=state, managed_users=["alice"], agent_version="0.1.0", tz_name="UTC"
    )
    assert hub.payloads[0]["users"][0]["observed"]["activity_state"] == "draining"

    # No new daemon.tick() this time -- nothing burned.
    hub2 = ScriptedHub([_sync_response("alice", effective_limit_today_s=7200, global_spent_s=300)])
    run_tick(
        enforcer=enforcer,
        hub=hub2,
        state=state,
        managed_users=["alice"],
        agent_version="0.1.0",
        tz_name="UTC",
    )
    assert hub2.payloads[0]["users"][0]["observed"]["activity_state"] == "idle"


_MINIMAL_POLICY = {
    "daily_limits_s": [3600] * 7,
    "allowed_weekdays": ["1", "2", "3", "4", "5", "6", "7"],
    "weekly_limit_s": 25200,
    "monthly_limit_s": 108000,
    "lockout_type": "lock",
    "track_inactive": False,
    "hide_tray_icon": False,
    "allowed_hours": {str(d): [{"hour": h, "start_min": 0, "end_min": 60}] for d in range(1, 8) for h in [0]},
    "playtime": {
        "enabled": False,
        "override_enabled": False,
        "unaccounted_intervals_enabled": True,
        "allowed_weekdays": [],
        "daily_limits_s": [0] * 7,
        "activities": [],
    },
}


def _sync_response_with_policy(
    username: str, *, policy_version: int, policy_revision: str, policy: dict | None
) -> dict:
    resp = _sync_response(username, effective_limit_today_s=3600, global_spent_s=0)
    resp["users"][0]["policy_version"] = policy_version
    resp["users"][0]["policy_revision"] = policy_revision
    resp["users"][0]["policy"] = policy
    return resp


def test_policy_revision_is_echoed_only_after_a_successful_push():
    """See `SyncUserRequest.policy_revision_applied`'s docstring: both the
    int version and the revision only advance together, on success -- a
    push that never reaches DBUS must not be silently marked applied
    (the exact bug tick.py's run_tick comment records having fixed for the int)."""
    daemon = FakeTimekprDaemon(limit_today_s=3600)
    enforcer = FakeEnforcer({"alice": daemon})
    state = state_mod.AgentState()
    response = _sync_response_with_policy(
        "alice", policy_version=1, policy_revision="1-abc", policy=_MINIMAL_POLICY
    )
    hub = ScriptedHub([response])

    run_tick(
        enforcer=enforcer, hub=hub, state=state, managed_users=["alice"], agent_version="0.1.0", tz_name="UTC"
    )

    assert state.users["alice"].policy_version_applied == 1
    assert state.users["alice"].policy_revision_applied == "1-abc"


def test_no_repush_when_the_echoed_revision_already_matches():
    """Once the agent has echoed the current revision back, an unchanged
    hub response (revision unchanged) must send no policy at all next tick
    -- exactly what sync.py's gate is for, exercised end-to-end from the
    agent's perspective via what it reports on tick 2."""
    daemon = FakeTimekprDaemon(limit_today_s=3600)
    enforcer = FakeEnforcer({"alice": daemon})
    assert _apply_policy_push(enforcer, "alice", _MINIMAL_POLICY).ok
    enforcer.write_calls.clear()
    state = state_mod.AgentState()
    state.users["alice"] = state_mod.UserState(
        policy_version_applied=1, policy_revision_applied="1-abc", policy_applied=_MINIMAL_POLICY
    )

    response = _sync_response_with_policy("alice", policy_version=1, policy_revision="1-abc", policy=None)
    hub = ScriptedHub([response])
    run_tick(
        enforcer=enforcer, hub=hub, state=state, managed_users=["alice"], agent_version="0.1.0", tz_name="UTC"
    )

    assert hub.payloads[0]["users"][0]["policy_revision_applied"] == "1-abc"
    assert hub.payloads[0]["users"][0]["policy_version_applied"] == 1
    # Nothing written to the enforcer -- no push happened, matching the
    # `policy: None` in the scripted response, and the drift check found
    # the device already matching.
    assert enforcer.write_calls == []


def test_repush_when_only_the_revision_changed_not_the_int_version():
    """The whole point of the revision gate: a one-day hours override
    changes what belongs on the device WITHOUT bumping `policy.version` --
    the agent must still re-push when only the revision differs."""
    daemon = FakeTimekprDaemon(limit_today_s=3600)
    enforcer = FakeEnforcer({"alice": daemon})
    state = state_mod.AgentState()
    state.users["alice"] = state_mod.UserState(policy_version_applied=1, policy_revision_applied="1-abc")

    # Same int version (1), different revision -- e.g. today picked up a
    # one-day allowed-hours override.
    response = _sync_response_with_policy(
        "alice", policy_version=1, policy_revision="1-def", policy=_MINIMAL_POLICY
    )
    hub = ScriptedHub([response])
    run_tick(
        enforcer=enforcer, hub=hub, state=state, managed_users=["alice"], agent_version="0.1.0", tz_name="UTC"
    )

    assert state.users["alice"].policy_revision_applied == "1-def"
    assert state.users["alice"].policy_version_applied == 1
    assert "alice" in enforcer._allowed_hours  # the push actually happened


def test_a_failed_push_reports_the_stuck_setter_to_the_hub_next_tick():
    """A push timekpr refuses is invisible hub-side otherwise: an unadvanced
    revision looks identical to "not applied yet". The agent names the
    setter so /devices can show it instead of an admin reading this
    machine's journal (see `SyncUserRequest.policy_push_error`).

    The report necessarily lands one tick late -- the push runs after the
    response that carried the policy -- which is why tick 2's payload, not
    tick 1's, is what carries it.
    """
    daemon = FakeTimekprDaemon(limit_today_s=3600)
    enforcer = FakeEnforcer({"alice": daemon})
    enforcer.set_time_limit_for_week = lambda *_a, **_kw: False
    state = state_mod.AgentState()

    pushed = _sync_response_with_policy(
        "alice", policy_version=1, policy_revision="1-abc", policy=_MINIMAL_POLICY
    )
    hub = ScriptedHub([pushed, pushed])
    run_tick(
        enforcer=enforcer, hub=hub, state=state, managed_users=["alice"], agent_version="0.1.0", tz_name="UTC"
    )

    assert state.users["alice"].last_policy_push_error == "setTimeLimitForWeek"
    # The failure must not be mistaken for success: the revision stays put,
    # so the hub keeps re-sending until the setter actually lands.
    assert state.users["alice"].policy_revision_applied == ""
    assert hub.payloads[0]["users"][0]["policy_push_error"] is None

    run_tick(
        enforcer=enforcer, hub=hub, state=state, managed_users=["alice"], agent_version="0.1.0", tz_name="UTC"
    )
    assert hub.payloads[1]["users"][0]["policy_push_error"] == "setTimeLimitForWeek"


def test_a_recovered_push_clears_the_reported_error():
    """A resolved failure has to disappear by itself -- the hub only ever
    stores what the last sync reported, so a stale label would otherwise
    accuse a healthy device forever."""
    daemon = FakeTimekprDaemon(limit_today_s=3600)
    enforcer = FakeEnforcer({"alice": daemon})
    state = state_mod.AgentState()
    state.users["alice"] = state_mod.UserState(last_policy_push_error="setLockoutType")

    response = _sync_response_with_policy(
        "alice", policy_version=1, policy_revision="1-abc", policy=_MINIMAL_POLICY
    )
    hub = ScriptedHub([response])
    run_tick(
        enforcer=enforcer, hub=hub, state=state, managed_users=["alice"], agent_version="0.1.0", tz_name="UTC"
    )

    assert state.users["alice"].last_policy_push_error is None
    assert state.users["alice"].policy_revision_applied == "1-abc"


# --- Drift repair (tick.py's `_repair_drift`) --------------------------------
#
# The revision gate alone trusted that a policy, once applied, stayed
# applied. On one real machine something kept putting a user's standing
# allowed hours back after the agent had applied a one-day override, the
# agent still reported the override's revision, and the hub therefore never
# resent it. These pin that every tick without a new policy re-checks
# timekpr against the cached one and puts back only what drifted.

_DAY1_OVERRIDE_DBUS = {"0": {"STARTMIN": 0, "ENDMIN": 60, "UACC": False}}
_DAY1_REVERTED_DBUS = {"16": {"STARTMIN": 0, "ENDMIN": 60, "UACC": False}}
_T0 = datetime(2030, 6, 17, 12, 0, 0, tzinfo=UTC)


def _applied_alice() -> tuple[FakeEnforcer, state_mod.AgentState]:
    """alice with `_MINIMAL_POLICY` already applied at revision 1-abc."""
    enforcer = FakeEnforcer({"alice": FakeTimekprDaemon(limit_today_s=3600)})
    state = state_mod.AgentState()
    pushed = _sync_response_with_policy(
        "alice", policy_version=1, policy_revision="1-abc", policy=_MINIMAL_POLICY
    )
    _tick(enforcer, ScriptedHub([pushed]), state, _T0)
    assert state.users["alice"].policy_applied == _MINIMAL_POLICY
    enforcer.write_calls.clear()
    return enforcer, state


def _settled() -> dict:
    """The hub's answer once the device has echoed the current revision."""
    return _sync_response_with_policy("alice", policy_version=1, policy_revision="1-abc", policy=None)


def _tick(enforcer, hub, state, now: datetime) -> None:
    run_tick(
        enforcer=enforcer,
        hub=hub,
        state=state,
        managed_users=["alice"],
        agent_version="0.1.0",
        tz_name="UTC",
        debug_clock=True,
        now=now,
    )


def _revert_day1(enforcer: FakeEnforcer) -> None:
    enforcer._allowed_hours["alice"]["1"] = dict(_DAY1_REVERTED_DBUS)


def test_a_reverted_setting_is_re_applied_without_a_new_policy():
    enforcer, state = _applied_alice()
    _revert_day1(enforcer)

    _tick(enforcer, ScriptedHub([_settled()]), state, _T0 + timedelta(seconds=20))

    assert enforcer._allowed_hours["alice"]["1"] == _DAY1_OVERRIDE_DBUS
    # Only the drifted setting -- every other write is a needless popup.
    assert enforcer.write_calls == ["set_allowed_hours"]
    assert state.users["alice"].drift_streak == 1
    assert state.users["alice"].policy_revision_applied == "1-abc"


def test_a_clean_check_writes_nothing():
    enforcer, state = _applied_alice()

    for i in range(1, 4):
        _tick(enforcer, ScriptedHub([_settled()]), state, _T0 + timedelta(seconds=20 * i))

    assert enforcer.write_calls == []
    assert state.users["alice"].drift_streak == 0


def test_an_unreadable_config_repairs_nothing():
    """Can't tell what drifted, so it must not fall back to "push every
    field" the way a new policy does -- that would rewrite, and notify,
    every tick for as long as the readback keeps failing."""
    enforcer, state = _applied_alice()
    _revert_day1(enforcer)
    enforcer._read_fails = True

    _tick(enforcer, ScriptedHub([_settled()]), state, _T0 + timedelta(seconds=20))

    assert enforcer.write_calls == []
    assert state.users["alice"].drift_streak == 0


def test_drift_that_keeps_coming_back_backs_off_and_is_reported():
    enforcer, state = _applied_alice()
    user = state.users["alice"]
    t = _T0

    # 1st repair: re-checked on the very next tick.
    _revert_day1(enforcer)
    t += timedelta(seconds=20)
    _tick(enforcer, ScriptedHub([_settled()]), state, t)
    assert user.drift_streak == 1
    assert user.last_policy_push_error is None

    # 2nd in a row: now wait 60s before checking again.
    _revert_day1(enforcer)
    t += timedelta(seconds=20)
    _tick(enforcer, ScriptedHub([_settled()]), state, t)
    assert user.drift_streak == 2

    _revert_day1(enforcer)
    enforcer.write_calls.clear()
    _tick(enforcer, ScriptedHub([_settled()]), state, t + timedelta(seconds=20))
    assert enforcer.write_calls == [], "still inside the back-off window"
    assert enforcer._allowed_hours["alice"]["1"] == _DAY1_REVERTED_DBUS

    # 3rd in a row: repaired, and reported to the hub on the next sync.
    t += timedelta(seconds=61)
    _tick(enforcer, ScriptedHub([_settled()]), state, t)
    assert user.drift_streak == 3
    assert user.last_policy_push_error == "drift: setAllowedHours(day=1)"
    hub = ScriptedHub([_settled()])
    _tick(enforcer, hub, state, t + timedelta(seconds=20))
    assert hub.payloads[0]["users"][0]["policy_push_error"] == "drift: setAllowedHours(day=1)"

    # Once a check finds everything in place, the streak and report clear.
    t += timedelta(seconds=121)
    _tick(enforcer, ScriptedHub([_settled()]), state, t)
    assert user.drift_streak == 0
    assert user.next_repair_utc == 0.0
    assert user.last_policy_push_error is None


def test_a_rejected_repair_reports_the_setter():
    enforcer, state = _applied_alice()
    enforcer._weekly_limits["alice"] = 1
    enforcer.set_time_limit_for_week = lambda *_a, **_kw: False

    _tick(enforcer, ScriptedHub([_settled()]), state, _T0 + timedelta(seconds=20))

    assert state.users["alice"].last_policy_push_error == "setTimeLimitForWeek"
    # The policy itself is unchanged, so neither is what the hub is told
    # was applied.
    assert state.users["alice"].policy_revision_applied == "1-abc"


def test_a_new_policy_resets_the_drift_streak():
    enforcer, state = _applied_alice()
    state.users["alice"].drift_streak = 4
    state.users["alice"].next_repair_utc = (_T0 + timedelta(minutes=10)).timestamp()

    changed = dict(_MINIMAL_POLICY, weekly_limit_s=30000)
    pushed = _sync_response_with_policy("alice", policy_version=2, policy_revision="2-xyz", policy=changed)
    _tick(enforcer, ScriptedHub([pushed]), state, _T0 + timedelta(seconds=20))

    assert state.users["alice"].policy_applied == changed
    assert state.users["alice"].drift_streak == 0
    assert state.users["alice"].next_repair_utc == 0.0


def test_drift_is_repaired_while_the_hub_is_unreachable():
    enforcer, state = _applied_alice()
    _revert_day1(enforcer)

    _tick(enforcer, ScriptedHub([HubUnreachableError]), state, _T0 + timedelta(seconds=20))

    assert enforcer._allowed_hours["alice"]["1"] == _DAY1_OVERRIDE_DBUS


def test_observe_mode_never_repairs():
    enforcer, state = _applied_alice()
    _revert_day1(enforcer)
    observe = _settled()
    observe["users"][0]["enforcement"] = "observe"

    _tick(enforcer, ScriptedHub([observe]), state, _T0 + timedelta(seconds=20))

    assert enforcer.write_calls == []
    assert enforcer._allowed_hours["alice"]["1"] == _DAY1_REVERTED_DBUS


def test_without_a_cached_policy_the_agent_asks_for_it_again():
    """A state.json from before `policy_applied` existed has a revision but
    nothing to check against. Reporting an empty revision makes the hub
    resend the payload; a device that already matches applies it with zero
    writes."""
    enforcer, state = _applied_alice()
    state.users["alice"].policy_applied = None

    resend = _sync_response_with_policy(
        "alice", policy_version=1, policy_revision="1-abc", policy=_MINIMAL_POLICY
    )
    hub = ScriptedHub([resend])
    _tick(enforcer, hub, state, _T0 + timedelta(seconds=20))

    assert hub.payloads[0]["users"][0]["policy_revision_applied"] == ""
    assert state.users["alice"].policy_applied == _MINIMAL_POLICY
    assert enforcer.write_calls == []
