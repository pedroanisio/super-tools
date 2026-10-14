---
disclaimer: >
  No information in this document should be taken for granted. Any statement or
  premise not backed by a real logical definition or a verifiable reference may
  be invalid, erroneous, or a hallucination. The pure logic (UI-hierarchy
  parsing, screen fingerprinting, action enumeration, HTML report) was tested
  offline against captured uiautomator XML on 2026-06-26; the on-device path
  (adb install / explore) requires a real device or emulator and was NOT
  exercised in that environment. Behaviour against any *specific* app is not
  guaranteed and must be confirmed by inspecting the output.
title: android-nav — install an Android app and capture all of its navigation
engine: Android platform-tools (adb · uiautomator · screencap · input)
requires: ["adb on PATH", "one device/emulator with USB debugging"]
---

# android-nav

Part of [super-tools](../../README.md).

Install an Android app on a connected device/emulator and **capture all of its
navigation**: launch it, automatically explore the UI screen-by-screen, and save
a screenshot + the full view hierarchy of every distinct screen, plus the
transitions between them. Browse the result offline in `index.html`.

Sibling in spirit to [`snapshot`](../snapshot/) and [`page-archive`](../page-archive/)
(which capture a *web* page); this captures the **navigation graph of a native
Android app**.

## Install

`android-nav` needs **no Python packages** — it is pure stdlib. What it needs is
the Android **platform-tools** (`adb`) and a reachable device:

<!-- readme-example: skip: installs adb with sudo and needs an Android device -->
```bash
# adb (platform-tools)
sudo apt install android-tools-adb          # Debian/Ubuntu
brew install android-platform-tools         # macOS
# or the official zip: https://developer.android.com/tools/releases/platform-tools

# a target: either a physical device with USB debugging on, or an emulator
adb devices                                  # must list exactly one "device"
```

To install/run an APK against an **emulator** with no physical device:

<!-- readme-example: skip: needs the Android SDK emulator -->
```bash
# with Android Studio's SDK installed
emulator -list-avds
emulator -avd <name> &        # boot an AVD
adb wait-for-device
```

## Usage

<!-- readme-example: skip: needs an Android device or emulator and an APK -->
```bash
# install an APK, explore it, write the report under var/out/android-nav/<run-id>/
android-nav --apk app.apk

# explore an app that is already installed
android-nav --package com.example.app

# pick a device when several are attached
android-nav --package com.example.app --serial emulator-5554

# go deeper / be stricter about what counts as a distinct screen
android-nav --apk app.apk --max-steps 400 --time-budget 600 --include-text \
            --long-press --scroll

# fill text fields with a sample value (helps get past simple forms)
android-nav --package com.example.app --input-text "test@example.com"

# open the report
out=$(android-nav --package com.example.app); open "$out/index.html"
```

The produced **directory path is printed on stdout** (so it pipes cleanly); all
progress/diagnostics go to **stderr**, gated by `ST_LOG_LEVEL`
(`debug|info|warn|error`, default `info`). With no `-o`, output lands under the
repo's git-ignored, run-stamped `var/out/android-nav/<run-id>/` (relocatable via
`ST_VAR`).

## Output

```text
var/out/android-nav/<run-id>/
  index.html        # offline report: screen gallery + transition table
  graph.json        # navigation graph: states[] + transitions[] (+ per-screen actions)
  manifest.json     # run metadata: device, app, config, stats, stopped reason
  screens/S0001.png # one screenshot per distinct screen
  states/S0001.xml  # the uiautomator view hierarchy for that screen
```

## How exploration works

A **model-based explorer** (the approach DroidBot/APE-style crawlers use):

1. **Fingerprint** the current screen — its focused activity plus the structural
   set of interactive elements (resource-id + class + clickable/scrollable
   flags). Text is excluded by default so a feed of changing content doesn't
   look like infinitely many screens; `--include-text` makes it stricter.
2. **Register** unseen screens; their clickable / long-clickable / scrollable /
   editable elements become a **frontier** of untried actions.
3. **Act**: tap (or long-press / scroll / type) the next untried element, wait
   `--settle-ms`, then re-capture and record the transition.
4. When a screen is exhausted, **back out**; if that leaves the app, **relaunch**
   from the launcher to reach remaining frontier actions.
5. **Stop** when the frontier is empty (`explored-all`) or a budget is hit
   (`max-steps`, `max-states`, `time-budget`) — or `frontier-unreachable` when
   untried actions remain but no back/relaunch path reaches them. The reason is
   recorded in `manifest.json`.

Permissions are granted at install time (`adb install -r -g`) so the crawl isn't
blocked by permission dialogs; system dialogs and other apps that pop in front
are backed out of automatically.

## Key options

- `--apk FILE` / `--package NAME` — install-then-explore, or explore an installed
  app. One is required.
- `--max-steps` / `--max-states` / `--time-budget` — the three independent budgets
  that bound a run (defaults 200 / 150 / 300s).
- `--settle-ms` — how long to wait for the UI to settle after each action
  (default 900). Raise it for slow apps/animations.
- `--include-text` — count screens that differ only in text as distinct (more
  screens, finer graph; risks state explosion on dynamic content).
- `--long-press`, `--scroll` — widen the action set beyond plain taps.
- `--input-text STR` — type STR into the first empty text field of each new
  screen (best-effort help past trivial forms; not a login solver).
- `--serial` — choose the device when more than one is attached.
- `--no-reinstall` — if the APK's package is already installed, skip installing.
- `--uninstall` — remove the app afterwards (only if this run installed it).

`android-nav --help` shows the manual page (via `st-man`); run
`python3 tools/android-nav/main.py --help` for the raw argparse help.

## Honest limitations

A generic crawler cannot guarantee full coverage of a *specific* app:

- **Gated flows** — login, OTP, captcha, and payment screens are dead ends
  unless you can get past them. `--input-text` helps with trivial forms only;
  there is no credential or 2FA handling.
- **No path replay** — the explorer navigates the *live* device; it does not
  reconstruct a tap sequence to teleport back to a deep screen. When the only
  remaining frontier sits behind a path that Back/relaunch can't re-reach, the
  run ends as `frontier-unreachable`. (Replay would be a deliberate extension.)
- **WebViews / Jetpack Compose / Canvas** — surfaces with no exposed
  resource-ids or accessibility nodes give uiautomator little to fingerprint or
  tap; coverage there is weak.
- **Non-determinism** — A/B flags, ads, feeds, and server state mean two runs of
  the same app can differ; the graph reflects one session.
- **Anti-automation** — apps that detect uiautomator/monkey or root may behave
  differently or refuse to run.
- **Destructive actions** — exploration taps real buttons. Against an app signed
  into a real account it can send messages, post, purchase, or delete. Explore
  **throwaway accounts / test builds**, ideally on an emulator.
- **One device at a time**, and tap targets are the geometric center of an
  element's bounds (covered or off-screen elements may mis-hit).

If a target app matters, open `index.html` and confirm what was actually
captured against what you expected.
