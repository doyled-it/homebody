# Litter box: status, controls and cat weights on the house page

Status: design. Building waits on the roadmap (after frame crop editing and star-song).

Labels used below: **Owner** marks a decision the owner made. **Proposed** marks a choice the
design author made and the owner approved as part of the whole. **Builder's call** marks
something left to the builder.

## Intent and why

The owner has a Whisker Litter-Robot 5 (not the Pro; no camera). They want it on the house page
for the same reason as the garage: one place for the house instead of a separate app.

**Owner:** show a status card, the controls, cat weight history, and anything else the robot
reports. **Owner:** no new alerts; the Whisker app already sends them.

This crosses two repos:

- **homebody** (this repo): the litter module, the Whisker cloud client, the sign-in flow, the
  API endpoints, the `litter` block in `homebody.json`, tests, docs.
- **snaphouse** (hub repo): the Litter card on the house page (phone, panel, desktop), a Home
  tile on the desktop layout, nginx routing for the new API paths, ansible and docs, and the
  cross-repo contract entry.

## Goals

1. A Litter card with: robot state (ready, cleaning, cat detected, drawer full, fault, offline),
   waste drawer level, litter level, last clean and cycles today, clean wait time, night light,
   panel lock, sleep schedule, volume, each cat's latest weight with a trend, and recent activity.
2. Controls: start a clean, reset the drawer gauge after emptying, night light mode and
   brightness, panel lock, sleep mode on or off, clean wait time, volume.
3. Works at home and away (through the existing tunnel), like the Whisker app.
4. A one-time sign-in from the page; after that it keeps working without the password.
5. If Whisker is down or the sign-in lapses, the card says so plainly and nothing else in the
   house is affected.

## Non-goals

- Alerts of any kind (**Owner**).
- Camera, privacy mode, firmware updates, filter tracking beyond what the status shows.
- Local (LAN) control. The robot has no open ports; it talks only to Whisker's cloud.
- Storing a long weight history on the hub. Whisker keeps it.
- Supporting other Whisker devices (Feeder-Robot, older Litter-Robots). The module should not
  break if one appears on the account, but it shows only the Litter-Robot 5.

## Anti-goals (a failure even if it works)

- The Whisker password stored anywhere on the hub, in logs, or in the repo.
- A Whisker outage, a slow cloud call, or a library crash that delays or breaks presence,
  the thermostat or the garage.
- Any personal data in either public repo: no email, cat names, serial numbers, robot names,
  addresses or tokens in code, tests, fixtures or docs. Fixtures use invented values.
- A control that looks applied on the page when Whisker refused it.

## Constraints

- The only working client is **pylitterbot** (unofficial, reverse engineered, maintained; it is
  what Home Assistant uses). Version 2025.9.0 (released 2026-11-20) supports the Litter-Robot 5.
  Whisker can break it at any time, so the module must fail soft.
- pylitterbot's Litter-Robot 5 support polls `GET robots/{serial}` every 30 s; there is no push.
- Sign-in uses AWS Cognito (via pycognito). The session takes saved tokens
  (`access_token`, `id_token`, `refresh_token`), refreshes the id token itself, and emits an
  update event after login and refresh, so new tokens can be saved.
- Outbound hosts: `ub.prod.iothings.site` (robot, commands, activity),
  `pet-profile.iothings.site` (pets and weights), and AWS Cognito's sign-in endpoint.
- homebody is Python managed with uv; the dependency is pinned in `uv.lock`.
- homebody runs as the `homebody` service user; its state lives in `state_dir`.
- Existing patterns to follow: the garage module (attach a source to the status document,
  request an early publish on change, isolate failures), `X-Snaphouse-Origin` for home or
  tunnel, and the loopback API behind nginx.

## Approaches

**A. A litter module inside homebody (Owner picked).** homebody already runs the thermostat and
garage, publishes `homebody.json` and serves commands with the origin check. The litter box
becomes a third module. Least new machinery, and it matches "one place". Cost: a cloud login
lives in the daemon that also drives the thermostat and garage door. Contained by keeping only
the refresh token, running every Whisker call in its own task with timeouts, and never letting
an exception leave the module.

**B. A separate service on the hub.** Same features, with the Whisker login and outbound access
in their own process and user. Cleaner isolation, but a new service, status file and command
path for the page. Not picked.

Rejected: Home Assistant just for this (too heavy for the hub, a second "one place"); our own
Whisker client (re-doing the library's reverse engineering).

## Design

### Whisker link

A `LitterLink` protocol in homebody (like `GarageLink`) wraps pylitterbot so tests use a fake:

- `start(tokens)`: open a pylitterbot session from saved tokens and load robots.
- `sign_in(email, password)`: log in once; return the tokens. The password is never stored.
- `refresh()`: poll the robot (every 30 s, **Proposed**) and the pet profiles (every 15 min,
  **Proposed**; weights change only on visits). Each call has a 20 s timeout.
- `command(name, value)`: run one control (list below). Raises a `LitterError` with a short
  reason when Whisker refuses or times out.
- On every token refresh, the new tokens go to the token store.

The poll loop backs off after failures (30 s, 1, 2, 5 min cap; **Builder's call** on the exact
steps) and logs one line per state change, not per failure.

### Token storage (security)

- **Proposed:** only the token set is stored, in `state_dir/litter-tokens.json`, mode 0600,
  owned by the `homebody` user, written atomically. Never in `local.toml`, logs, the status
  document or API responses.
- The password passes through memory once during sign-in and is dropped.
- When Whisker rejects the refresh token, the module clears the stored tokens and reports
  `signed_in: false`. The card shows "Sign in again".
- Sign out (Settings) deletes the token file and closes the session.

### Sign-in flow

- A "Litter box" section in the page's Settings with email and password fields and a Sign in
  button. **Proposed:** sign-in and sign-out are refused from the tunnel (home Wi-Fi only), the
  same rule as turning on garage remote control.
- `POST /api/homebody/litter/sign-in` with `{email, password}`: 200 with the robot found, or
  401 with "Whisker did not accept that sign-in". Rate-limited (**Builder's call**, e.g. 5 per
  10 min) so the endpoint cannot be used to guess passwords.
- If Whisker requires an extra verification step, the builder reports it; the design does not
  cover multi-factor sign-in.
- If the account has more than one Litter-Robot 5, the module uses the first and logs that;
  choosing one is out of scope.

### Controls

All under `POST /api/homebody/litter/command` with `{"action": ..., "value": ...}`:

| Action | Value | pylitterbot call |
|---|---|---|
| `clean` | none | start a clean cycle |
| `reset_drawer` | none | `reset_waste_drawer` |
| `night_light_mode` | on, off, auto | `set_night_light_mode` |
| `night_light_brightness` | 0 to 100 | `set_night_light_brightness` |
| `panel_lock` | bool | `set_panel_lockout` |
| `sleep_mode` | bool (keeps the existing schedule) | `set_sleep_mode` |
| `wait_time` | 3, 7, 15, 25 or 30 minutes | `set_wait_time` |
| `volume` | 0 to 100 | `set_volume` |

- **Owner:** every control works at home and away. **Proposed:** `clean` and `reset_drawer`
  need a confirm tap on the page; the robot's own cat sensor still blocks a clean while a cat is
  inside.
- A command returns 200 only after Whisker accepts it, then the module polls once early and
  publishes. On refusal: 502 with the reason; the page puts the control back and says why.
- Every command is written to the existing audit log with origin (home or tunnel), the same as
  garage commands.
- Editing the sleep schedule times is out of scope; the card shows the schedule and the on/off.

### Status JSON

A new `litter` key in `homebody.json`, null when the module is not configured:

```json
"litter": {
  "signed_in": true,
  "link": {"ok": true, "last_seen": "2026-11-25T21:14:00Z", "error": null},
  "robot": {
    "model": "Litter-Robot 5",
    "online": true,
    "state": "ready",
    "state_text": "Ready",
    "drawer_percent": 72,
    "drawer_full": false,
    "litter_percent": 91,
    "cat_detected": false,
    "last_clean": "2026-11-25T20:32:00Z",
    "cycles_today": 9,
    "wait_minutes": 7,
    "night_light": {"mode": "auto", "brightness": 60},
    "panel_lock": false,
    "sleep": {"on": true, "start": "23:00", "end": "07:00"},
    "volume": 40
  },
  "cats": [
    {"id": "p1", "name": "<cat name>", "weight_lb": 11.4,
     "weights": [{"at": "...", "lb": 11.3}], "last_visit": "..."}
  ],
  "recent": [{"at": "...", "event": "visit", "cat": "p1"}]
}
```

- `state` is a small fixed set (ready, cleaning, cat_detected, drawer_full, paused, fault,
  offline, unknown) mapped from pylitterbot's status; `state_text` carries Whisker's wording.
- Cat names come from Whisker at run time and live only on the hub.
- `recent` holds the last 10 activity entries; `weights` the last 50 readings per cat.
- The robot serial and name are not published.

### Page card (snaphouse)

```
 Litter box                         Ready  ·  online
 Drawer  ███████░░░  72%    Litter  █████████░  91%
 Last clean 14:32 · 9 cycles today · wait 7 min
 [ Clean now ]  [ Empty drawer reset ]
 Night light  Auto ▾   Brightness ━━●━━   Panel lock ○
 Sleep 23:00–07:00  ●     Volume ━●━━━
 Cats   <name> 11.4 lb ▁▂▂▃▂▃   last visit 13:58
 Recent  13:58 visit · 14:05 clean · 11:20 visit
```

- On phone, panel and desktop. Where it sits (its own tab, or beside the garage) and the look
  are settled from a mockup running the real code before the owner approves (gate U), as with
  every visual change.
- Desktop Home gets a small tile: state, drawer percent, last visit.
- Offline or Whisker down: "Last seen N min ago" and controls disabled.
- Not signed in: the card shows one line, "Sign in under Settings".

### snaphouse changes

1. nginx: route `/api/homebody/litter/` to the homebody API with the existing origin marker.
2. Page: the Litter card, the desktop tile, the Settings section, a JS model with tests over a
   fixture of invented values.
3. Contract entry for the `litter` block; AGENTS.md note on the new outbound hosts.

### Security review (part of gate R)

The reviewer checks at least: the password never reaches disk or logs; token file mode and
owner; sign-in refused from the tunnel and rate-limited; no token or personal data in
`homebody.json`, API responses or fixtures; command inputs validated against the table;
failure isolation from the climate and garage loops; the pinned pylitterbot version and its
dependencies (pycognito, boto3 pulls) reviewed for size and supply-chain risk.

## Settled after the builder check

1. **First task is a spike against the live account** (throwaway): sign in once, confirm the
   refresh token renews with no password, measure how long it lasts, check whether the account
   asks for an extra verification step, and capture one real robot and pet payload to model
   fixtures on (scrubbed into invented values before anything is committed). **Owner:** if the
   token turns out to expire often, the owner signs in again when the card asks; the password is
   still never stored. If sign-in needs multi-factor, stop and bring it back to level 1.
2. **Tunnel rules** (**Proposed**): sign-in and sign-out are refused unless the origin is
   `home`. Tunnel commands require the Cloudflare Access email header, as garage tunnel commands
   do, and record a `who` label from it in the audit log. A shared cap of 10 litter commands per
   minute applies to all origins. No nonce flow beyond the page's confirm tap: the robot guards
   itself (cat sensor) and none of these actions is unsafe.
3. **Egress:** homebody already sends ntfy requests, so the unit has outbound access; no
   firewall change. AGENTS.md lists the new hosts.
4. **Dependency size** (**Proposed**): accept pylitterbot with pycognito and boto3 if the
   installed venv grows by under 150 MB and `update.sh` verify time stays under a minute on the
   hub. Over that, write a thin Cognito refresh (the `InitiateAuth` REST call) and keep
   pylitterbot only if it can run without boto3; report the choice.
5. **Slow commands:** the API caps a command at 25 s. Whisker refusing (an error answer) is 502
   and the page puts the control back. A timeout is 504 and the page shows the control as
   pending until the next poll settles it; it never claims success.
6. **Sleep mode:** if pylitterbot's Litter-Robot 5 call needs the schedule written with the
   on/off flag, read the current schedule and send it back unchanged. If that cannot be done
   cleanly, drop the sleep toggle and show the schedule read-only.
7. **Mockup gate:** the plan includes a mockup task running the real card code, and the
   snaphouse card work waits for the owner's approval of it (gate U).
8. **Fixtures:** shapes come from the spike's capture and pylitterbot's source and tests, always
   with invented values.

## Left to the builder

- Poll backoff steps, the sign-in rate limit, exact timeout values.
- Mapping pylitterbot's Litter-Robot 5 status values onto the fixed `state` set (test each).
- Whether pet weights come from the pet profile API or the robot's activity feed, whichever is
  reliable for a Litter-Robot 5; note the choice.
- Splitting the work into PRs (likely: homebody module and API; snaphouse card and routing).
