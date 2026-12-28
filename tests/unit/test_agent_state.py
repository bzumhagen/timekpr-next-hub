"""Reboot-survival regression tests for agent state persistence: the
offline-grace timer must not use `time.monotonic()`, and an unknown key in
state.json must not crash-loop the agent.
"""

from __future__ import annotations

import json

from timekpr_hub_agent.state import AgentState, UserState, load, save


def test_load_missing_file_returns_empty_state(tmp_path):
    state = load(tmp_path / "does-not-exist.json")
    assert state.users == {}
    assert state.hub_tz == ""


def test_load_corrupted_json_starts_fresh_instead_of_crashing(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{not valid json")
    state = load(path)
    assert state.users == {}


def test_load_ignores_unknown_keys_instead_of_crashing(tmp_path):
    """A field removed between agent versions (e.g. the retired
    last_hub_contact_monotonic) must never TypeError -- that would
    crash-loop the agent forever after an upgrade, since state.json is
    reloaded on every restart."""
    path = tmp_path / "state.json"
    path.write_text(
        json.dumps(
            {
                "users": {
                    "alice": {
                        "day": "2026-01-01",
                        "cum_local_s": 100,
                        "last_hub_contact_monotonic": 12345.0,  # removed field
                        "some_future_field": "not yet invented",
                    }
                }
            }
        )
    )
    state = load(path)
    assert state.users["alice"].day == "2026-01-01"
    assert state.users["alice"].cum_local_s == 100
    # Fields not present in the old file fall back to UserState's defaults.
    assert state.users["alice"].last_hub_contact_utc == 0.0


def test_load_defaults_policy_revision_applied_when_state_predates_the_field(tmp_path):
    """A state.json written by an agent version before the one-day
    allowed-hours override feature has no `policy_revision_applied` key --
    it must load with the field's default ("") rather than crash, and that
    default is itself meaningful: it's indistinguishable from a brand-new
    user, so the very next sync report goes out with revision "" and the
    hub treats it as "a new-enough agent, first tick" (see
    `SyncUserRequest.policy_revision_applied`'s docstring)."""
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"users": {"alice": {"day": "2026-01-01", "policy_version_applied": 3}}}))
    state = load(path)
    assert state.users["alice"].policy_version_applied == 3
    assert state.users["alice"].policy_revision_applied == ""


def test_load_skips_non_dict_user_entries(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"users": {"alice": "not a dict"}}))
    state = load(path)
    assert "alice" not in state.users


def test_save_and_load_round_trip_including_hub_tz(tmp_path):
    path = tmp_path / "sub" / "state.json"
    original = AgentState(hub_tz="America/Denver")
    original.user("alice").cum_local_s = 500
    original.user("alice").last_hub_contact_utc = 1_700_000_000.0

    save(original, path)
    loaded = load(path)

    assert loaded.hub_tz == "America/Denver"
    assert loaded.users["alice"].cum_local_s == 500
    assert loaded.users["alice"].last_hub_contact_utc == 1_700_000_000.0


def test_save_is_atomic_no_leftover_tmp_file_on_success(tmp_path):
    path = tmp_path / "state.json"
    save(AgentState(), path)
    leftovers = list(tmp_path.glob(".state-*.tmp"))
    assert leftovers == []
    assert path.exists()


def test_user_creates_default_state_on_first_access():
    state = AgentState()
    assert state.user("bob") == UserState()
    assert "bob" in state.users


def test_save_and_load_round_trip_pending_spans_and_last_tick_utc(tmp_path):
    """The A1/A2 accuracy fix's new fields: a buffered span (from a failed
    sync) and the previous tick's end must survive a restart just like
    everything else in state.json."""
    path = tmp_path / "state.json"
    original = AgentState()
    original.user("alice").last_tick_utc = 1_700_000_100.0
    original.user("alice").pending_spans = [
        {"start": "2026-01-01T00:00:00+00:00", "end": "2026-01-01T00:05:00+00:00", "burned_s": 300}
    ]

    save(original, path)
    loaded = load(path)

    assert loaded.users["alice"].last_tick_utc == 1_700_000_100.0
    assert loaded.users["alice"].pending_spans == [
        {"start": "2026-01-01T00:00:00+00:00", "end": "2026-01-01T00:05:00+00:00", "burned_s": 300}
    ]


def test_load_defaults_policy_push_error_when_state_predates_the_field(tmp_path):
    """A state.json written before push-failure reporting existed has no
    `last_policy_push_error` key. It must load with the default (None,
    meaning "nothing to report") rather than crash the agent on upgrade --
    the same guarantee every other added field gets here."""
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"users": {"alice": {"day": "2026-01-01", "policy_version_applied": 3}}}))
    state = load(path)
    assert state.users["alice"].last_policy_push_error is None


def test_save_and_load_round_trip_policy_push_error(tmp_path):
    """Persisted, not just held in memory: a crash-restart loop is the one
    case where the agent never reaches its own next sync, and it is exactly
    the case where knowing which setter is stuck matters most."""
    path = tmp_path / "state.json"
    state = AgentState()
    state.user("alice").last_policy_push_error = "setLockoutType"
    save(state, path)
    assert load(path).users["alice"].last_policy_push_error == "setLockoutType"


def test_save_and_load_round_trip_applied_policy_and_repair_backoff(tmp_path):
    path = tmp_path / "state.json"
    state = AgentState()
    state.users["alice"] = UserState(
        policy_applied={"weekly_limit_s": 25200, "allowed_hours": {"1": [{"hour": 0}]}},
        drift_streak=2,
        next_repair_utc=1798224318.5,
    )
    save(state, path)

    loaded = load(path).users["alice"]
    assert loaded.policy_applied == {"weekly_limit_s": 25200, "allowed_hours": {"1": [{"hour": 0}]}}
    assert loaded.drift_streak == 2
    assert loaded.next_repair_utc == 1798224318.5


def test_load_defaults_applied_policy_when_state_predates_the_field(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"users": {"alice": {"policy_revision_applied": "3-abc"}}}))
    loaded = load(path).users["alice"]
    assert loaded.policy_applied is None
    assert loaded.drift_streak == 0
    assert loaded.next_repair_utc == 0.0


def test_load_drops_an_applied_policy_that_is_not_a_dict(tmp_path):
    """Nothing but a dict can be re-applied; anything else just means the
    agent asks the hub for the payload again."""
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"users": {"alice": {"policy_applied": ["not", "a", "policy"]}}}))
    assert load(path).users["alice"].policy_applied is None
