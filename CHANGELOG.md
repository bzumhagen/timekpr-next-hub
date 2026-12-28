# Changelog

Notable changes per release. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versioning is
[semantic](https://semver.org/), with the hub, the agent and the shared
core package released together under one version (see
`docs/releasing.md`).

Each released version's section here becomes that GitHub Release's notes
(plus an appended compare link) — write it for someone deciding whether
to upgrade.

## [Unreleased]

## [0.1.3] - 2026-12-28

Upgrade if a one-day allowed-hours override (or any other setting) has
sometimes not taken effect on a machine until it was fixed by hand, or if
an agent stopped applying anything after timekpr's service restarted.
Agents only: the hub is unchanged, but upgrade it too to keep the
versions matched.

### Fixed

- The agent now keeps checking that timekpr still holds the policy it
  applied, and puts back anything that changed. Previously, once a policy
  was applied the agent trusted it forever: if something on the machine
  reverted a setting afterwards — seen in practice as a user's one-day
  allowed-hours override being replaced by their normal hours — the agent
  kept reporting the policy as applied and the hub never resent it, so the
  override silently didn't apply until someone fixed it by hand. The check
  runs every poll (also while the hub is unreachable), costs one read when
  nothing has changed, and only rewrites — and only triggers timekpr's
  "policy changed" notification for — the settings that actually changed.
  Each repair is logged on the machine naming the settings it put back; if
  the same thing keeps getting reverted, the agent backs off (up to 10
  minutes between checks) and reports it on **Devices** as
  `drift: <setting>`. After upgrading, each agent fetches its current
  policy from the hub once to start checking against it; no notifications
  result unless something actually differs.
- The agent reconnects to timekpr after timekpr's service restarts.
  Previously every call failed from then on until the agent itself was
  restarted.

## [0.1.2] - 2026-09-28

Upgrade if any managed user's lockout type is `lock` (the default),
`suspend`, `terminate`, `kill` or `shutdown` — anything but
`suspendwake`. Those users were getting a "policy changed" desktop
notification every 20 seconds, indefinitely.

### Fixed

- The agent no longer fires timekpr's "policy changed" desktop
  notification on a loop for users whose lockout type is anything other
  than `suspendwake`. 0.1.1 stopped one rejected setting from dragging the
  other ~19 with it, but `setLockoutType` itself was rejected on every
  push for every such user, so one notification still fired every poll and
  the hub never stopped resending the policy. The cause: timekpr validates
  the suspend-wake window on *every* `setLockoutType` call, including for
  the lockout types that ignore it, and refuses the call outright unless
  both bounds are numeric — the agent sent empty strings whenever the hub
  had no window to send. It now sends the same `0`/`23` default timekpr's
  own `timekpra` substitutes. No configuration change is needed; the
  setting lands on the first poll after upgrading.

### Added

- A device whose agent cannot apply a policy now says so on **Devices**,
  naming the user and the setting timekpr refused, instead of being
  indistinguishable from one that simply hasn't applied it yet. Also on
  `GET /api/v1/devices` as `policy_push_errors`. It clears itself on the
  first clean push. This class of failure was previously visible only in
  the journal of the affected machine, which is why the bug above went
  unnoticed for two releases.
- The agent now logs timekpr's own explanation when a setting is refused,
  not just which call it was — a value timekpr will never accept used to
  look identical in the journal to a transient DBUS problem.
- README troubleshooting for repeated "policy changed" notifications and
  for reading the agent's journal, which the docs had never mentioned.

## [0.1.1] - 2026-09-21

### Fixed

- The agent no longer fires timekpr's "policy changed" desktop
  notification when nothing actually changed. timekpr notifies the user on
  every admin setter it is handed, changed or not, and a policy push is
  ~20 of them; because a push is all-or-nothing, a single setter the local
  timekpr build rejected meant the agent never told the hub the policy had
  landed, so the hub resent it and all ~20 notifications re-fired every
  20 seconds indefinitely. The agent now reads the device's current
  configuration back and writes only the fields that genuinely differ, so
  an unchanged policy touches DBUS zero times and a stuck field retries
  alone.

### Changed

- Dashboard quick actions are now grouped **Add** (+15 / +30 min) and
  **Remove** (-15 / -30 min) rows, with larger touch targets for phones.
  The one-click "-30 min tomorrow" button is gone; dated grants remain
  available through **Adjust a day** and the JSON API.
- Approval-gated days no longer describe themselves as being about chores
  specifically, since a day can be held for any reason: the badge now
  reads **Waiting on approval** / **Approved**, and the user's settings
  card is **Approval-gated days**.

## [0.1.0] - 2026-09-20

First tagged release. Pools a user's daily screen-time budget across every
machine they use, instead of `timekpr-next` tracking each one separately.

### Added

- **Hub** (`timekpr-hub`): FastAPI service over Postgres holding the
  household's users, devices, policies and usage. Web UI for the day's
  balance per user, per-device activity, enrollment codes, an audit log
  of every admin action, and support for more than one admin account
  (invite links, password changes, account removal).
- **Agent** (`timekpr-hub-agent`): systemd sidecar for each managed
  machine. Reports usage to the hub and applies the balance the hub hands
  back via `timekprd`'s DBUS interface. Stdlib-only (no third-party
  runtime dependency at all), survives reboots, and keeps enforcing on a
  per-user, admin-configurable offline-grace policy when the hub is
  unreachable.
- **Shared core** (`timekpr-hub-core`): the convergence, calendar and
  interval-union math, written once and property-tested, so the hub and
  the agent cannot drift apart on the safety-critical arithmetic.
- **Policies**: pooled daily, weekly and monthly limits, allowed-hours
  windows (including timekpr's "unaccounted" hours that don't count
  against the limit), per-weekday schedules, one-off per-date overrides,
  and a temporary override of the hours restriction — all append-only
  and versioned, with the agent gated on the policy version it has
  applied.
- **Enrollment**: one-time codes from the hub UI; `timekpr-hub-agent
  enroll` preflights the local timekpr install, redeems the code, writes
  its device token `0600`, and enables the service. Re-enrolling the same
  machine rebinds to the existing device row rather than duplicating it.
  A local account added to an already-enrolled machine's managed list is
  provisioned automatically on its first sync, no re-enrollment needed.
- **Deployment**: `deploy/docker-compose.yml` (hub + Postgres), and a
  native Proxmox LXC install (`deploy/proxmox/`) for the smallest
  footprint — Postgres from apt, the hub as a systemd unit, no Docker.
- **Packaging**: Arch/CachyOS package for the agent, installing into a
  Python-version-independent `/usr/lib/timekpr-hub-agent/` so a system
  Python upgrade needs no rebuild.

### Known limits

- The agent ships for Arch/CachyOS only. Other systemd distros work via
  the manual install path, but have no package yet.
- The hub serves plain HTTP: run it on your LAN or behind a
  Tailscale/WireGuard tunnel, and put your own reverse proxy in front of
  it if you want TLS.
- Anyone with `sudo` on a managed machine can stop the agent. The hub UI
  flags a device that stops checking in; it can't prevent it.

[Unreleased]: https://github.com/bzumhagen/timekpr-next-hub/compare/v0.1.3...HEAD
[0.1.3]: https://github.com/bzumhagen/timekpr-next-hub/releases/tag/v0.1.3
[0.1.2]: https://github.com/bzumhagen/timekpr-next-hub/releases/tag/v0.1.2
[0.1.1]: https://github.com/bzumhagen/timekpr-next-hub/releases/tag/v0.1.1
[0.1.0]: https://github.com/bzumhagen/timekpr-next-hub/releases/tag/v0.1.0
