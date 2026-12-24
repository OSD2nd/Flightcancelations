# Handoff notes for Claude Code

This repo holds two projects:

1. **Kootenay flight risk alerts** (see `README.md`).
2. **Red Mountain Express shuttle page** in `docs/shuttle/` (notes below).

The owner drives the shuttle, tests on an Android phone in Chrome, has no coding
background, and prefers short, plain answers. Show a picture before big layout changes.
This repo is public: never commit passwords, driver codes or GPS recordings.

## Shuttle page
- Live: https://osd2nd.github.io/Flightcancelations/shuttle/
- Deploys through the "Flight risk check" GitHub Action on push to `main` (serves `docs/`).
  The Action also commits flight data, so `git pull --rebase` before every change.
- `docs/shuttle/index.html`: the whole app. It is the source of truth (no build step).
  Stops, schedules and route line are in the `const D={...}` object.
- `docs/shuttle/admin.js`: admin editor (stops, times, stats), loaded only after admin login.
- `mqtt.min.js` and `../nacl-fast.min.js`: libraries. Leaflet comes from unpkg.

## What it does
- Rider view: seats available (% and count; orange at 75% full, red at 90%), ETA to a
  chosen stop, delay status, route picture, schedule.
- Driver view: next stop with countdown and minutes late, ON/OFF counts (44 seats; ON
  becomes LEFT BEHIND when full), FULL BUS / EVERYONE OFF, street map, GPS auto-advance,
  tap the top box to advance when GPS is off, route recording, stats, delay notice.
- Admin (user name "Admin" plus password): edit stops and times, publish, view stats.

## How it works
- No server. Live data goes over MQTT (`wss://broker.hivemq.com:8884/mqtt`, a free
  public broker), retained, signed with Ed25519. Topics `actionsync/rmx-shuttle/v1`
  (bus) and `.../v1/cfg` (admin's stops and times).
- Keys are derived from the driver code / admin password; only public keys are in the
  page (`D.PUB`, `D.ADMIN`). Ask the owner for the code and password if needed.
- Rider taps, stop times and settings are in each phone's `localStorage`.

## GPS stop logic (`follow()`)
A stop registers within 60 m (120 m for Steam Shovel `E` and Rock Cut `N`), then moves
on 25 m past the closest point. The owner has been tuning this by driving it.

## Not yet verified
- Admin publishing has only been tested against a local broker, not two real phones.
- Steam Shovel right turn and Prestige stop detection.

## Known limits
- Passwords are checked in the browser and are guessable; recommend changing them.
- Stats are per phone; other drivers' numbers do not reach Admin.
- Moving or adding a stop does not redraw the route line.
- Late-night runs start Dec 31, 2026 (date is hard-coded in `build()`).
- The schedule and map are Red's: the owner should check before sharing widely.

## Proposed next step (not approved yet)
Move to Cloudflare (Workers + D1) for server-checked logins and one shared database.
The owner would need to create the account. Keep the current page running until then.
