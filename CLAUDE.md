# Handoff notes for Claude Code

This repo holds two projects:

1. **Kootenay flight risk alerts** (see `README.md`).
2. **Red Mountain Express shuttle page** has moved; `docs/shuttle/` only forwards (notes below).

The owner drives the shuttle, tests on an Android phone in Chrome, has no coding
background, and prefers short, plain answers. Show a picture before big layout changes.
This repo is public: never commit passwords, driver codes or GPS recordings.

## Shuttle page
Moved on Dec 27, 2026 to https://redbus.actionsync.com (private repo
actionsyncsports-oss/Red-Mountain-Ski-Bus-Tracker). `docs/shuttle/index.html` only forwards there.
The old app is in git history (last version: commit 4742b1f4). `docs/nacl-fast.min.js` is still used by the flight page.

## Publishing
`docs/` is served through the "Flight risk check" GitHub Action on push to `main`.
The Action also commits flight data, so `git pull --rebase` before every change.
