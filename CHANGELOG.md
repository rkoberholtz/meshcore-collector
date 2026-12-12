# Changelog

All notable changes, newest first. Releases are tagged `vX.Y.Z` (semantic
versioning); each has a `.tar.gz` on the releases page.

## [2.6.1] - 2026-12-12

**Upgrade note:** scripts or tools that call the web API with POST, PUT or DELETE must
send `Content-Type: application/json`, even when there is no body; anything else now
gets 415.

### Changed

- Web UI redesign for easier navigation and a consistent look:
  - The side menu is grouped (Operate, Settings, Support) and its items are links, so
    Back/Forward and opening a page in a new tab work. The header names the open page.
  - Help's contents sit beside the Help page (above it on narrow screens) instead of in the menu.
  - One name per thing: Polling radio, OTA radio, Firmware updates. On phones the header
    pills show only their icons.
  - Firmware updates shows releases, schedules and history first; the release-check form,
    install defaults and programs/folders are under Settings at the bottom.
  - Confirmations and errors use styled dialogs and corner messages instead of the browser's
    own; Cancel and Esc never act, and Delete asks the same way everywhere.
  - The Nodes list has a Firmware column. Dialogs close with an ×, and every card header,
    button size, spacing and font size follows one scale.

### Fixed

- When an automatic update is too big for one LoRa update and there are no LoRa-sized steps,
  the node's schedule line now says why. If working out the steps failed, it shows the error
  rather than "update over Bluetooth".
- A failed rollout no longer leaves its updater running: if the collector can't follow it,
  the updater is stopped (radios restored) and the rollout stays running until it exits.
  A motatool delta build that times out or is abandoned, and a tempradio2 seeder that
  never attaches, are stopped too.
- Renaming a relay keeps its pending forwarding restore and any queued poll. A node that is
  being updated can't be renamed or deleted until the update has finished.
- Passwords, keys and secrets the console refuses can no longer be added as extra settings
  (they would have been read and shown in plain text). An existing config that lists one
  still loads, without it.
- Every change through the web API must be JSON, including ones without a body (poll now,
  delete, cancel, logout...), so another page on the same host can't trigger them.
- A save made while the config file was being edited by hand no longer undoes the hand
  edit; it is refused with "reload the page and make your change again".
- The config, poll state and other saved files are synced to disk before they replace the
  old ones, so a power cut can't leave an empty file.
- The web API refuses "false" for a yes/no setting and fractions for whole-number
  settings instead of guessing. Radio addresses accept IPv6 and say when a port is invalid.
  A status reply without a battery reading is still written.

## [2.6.0] - 2026-12-08

### Added

- Automatic updates go through LoRa-sized steps when a release is too big to send over
  LoRa in one go, as the Updates… dialog does. The steps run in turn as one automatic
  update:
  - The release age and the canary apply to the final release.
  - Only the first step has to start inside the window.
  - A step that fails or doesn't start counts as one failure.
  The node's schedule line says when steps are needed, and shows "step N of M" while
  the update runs.

### Fixed

- Automatic updates no longer try to start another node while a multi-step update waits
  between two of its steps. That try was refused and recorded as "could not start", which
  used up the node's turn in that window.

## [2.5.1] - 2026-12-08

### Changed

- Update history shows a multi-step update as one row: from the first version to the last,
  its overall result and its total time. The steps button opens each step's own row and Log.
  It says Running while the update waits between steps. Steps recorded before this version
  are grouped by node, target and step order.

### Fixed

- The firmware update card's Hide button no longer disappears and comes back on every
  refresh once an update has finished.
- On a multi-step update, the card's time is now the whole update's (from step 1's start,
  including the waits between steps), not the current step's.

## [2.5.0] - 2026-12-07

### Added

- Help, OTA updates, "What you need": the firmware repository (its releases must carry a
  `manifest.json` and the `.hex` images it lists; fork meshcore-hazelwood-firmware to get
  one), flashing nodes once with the OTAFix bootloader and a release, admin passwords, the
  OTA radio and the updater. The README gains "Setting up a firmware repository", with the
  steps and what a release must contain.
- An About page in the menu: the collector's version, when it started, the Python and
  library versions, the source and changelog links and the license.
  A build from a branch other than main says so in its version, e.g.
  `v2.4.0-3-g7cb6615 (dev)`, and the changelog link opens the CHANGELOG of the
  code that is running (its commit, or its release tag). install.sh records the
  branch in a BRANCH file next to VERSION.

### Changed

- Each node's Updates… list (which releases can go over LoRa, in one delta or in steps) is
  worked out in the background at startup, when a new release appears and when a node's
  running image changes, so the dialog usually opens on a ready list. If it is still being
  worked out, the dialog shows what the collector is doing (which release, which delta)
  and fills in when it is done; the node whose dialog is open goes first.
- The OTA updates page shows the same work under Release checks: which node is being
  worked out and what it is doing, which nodes wait, and how many lists are ready.
- The Help contents are in the left menu, under Help, while the Help page is open,
  with the section you are reading marked; they were rows of links at the top of the page.
- Every page with more than one section lists its sections in the left menu, under its
  item, while it is open (as Help does): Radios, Polling defaults and OTA updates by
  card, Nodes by group (and the firmware update card while it shows). Clicking one
  scrolls to it, opening a closed group; links like `#ota/histCard` open there.
  Clicking the open page's item again opens and closes its list.

### Fixed

- A link to a page section (`#help/…`, `#ota/…`, `#repeaters/group:…`) opened the page
  but didn't scroll to the section: it was handled before the signed-in app was shown.
- README and the config example still described an **Install** button and an "Update
  ready" status; they now describe **Updates…**, its LoRa OTA / LoRa OTA in N steps /
  Bluetooth DFU options and the background work behind them.

## [2.4.0] - 2026-12-07

### Changed

- A multi-step update shows the whole chain on the update card: "step 2 of 3" in the title,
  a bar with one segment per step above the milestones, and each step's result (with how
  long it took) under Steps. Between steps the card says "Step 1 of 3 installed" and
  "Waiting to start step 2 of 3" instead of a finished-looking "Installed". Update history
  marks which step each run was. `docs/demo/server.py --chain running|between` shows both
  states.
- Web UI help: shorter throughout, and corrected. Low-battery back-off is off by default (the
  numbers were suggestions, not defaults); Cancel no longer promises the transfer resumes;
  any `-<label>.U.L` version suffix counts, not only `-hz`; and it now covers skipped
  releases, the Starting / Updating now / Off statuses, and update errors that name the
  radio at fault.

### Fixed

- Cleanup after an update (second radio profile method) no longer leaves the node's
  `tx.reply` / `radio2.cross` changed without saying so. It skips the login when there is
  nothing to put back, tries a refused login again after 20 s, and if it still can't, the
  warning lists each setting left changed and its original value. A login the OTA radio's
  companion refuses now reports the companion's error code.
- A long update no longer fails because the OTA radio dropped the seeder link three times
  over the whole transfer. Only drops with no download progress in between count toward the
  limit of three (second radio profile method).

## [2.3.0] - 2026-12-07

### Added

- README: screenshots of the node list, a firmware update in progress, release checks
  and automatic updates, taken from a demo server with anonymised data (`docs/demo/`).
  Release archives leave out `docs/`.
- MIT licence (`LICENSE`).

### Fixed

- A failed firmware update (second radio profile method) now says which radio failed. A login
  failure used to read "could not log in to the node (admin password?)" even when the OTA
  radio was at fault. It now names the node and the OTA radio, and says which of them it
  was: the node refused the password, the OTA radio did not send the login, or the login
  went out and the node never answered. The runner's other errors and warnings also name
  the node or the OTA radio instead of saying "the node" or "the OTA radio".

## [2.2.0] - 2026-12-06

### Added

- Releases can also be built and published on GitHub: a GitHub Actions copy of
  the release workflow, and `scripts/release.py publish` picks Gitea or GitHub
  from the environment (`RELEASE_FORGE`).

### Changed

- Install docs clone from GitHub; examples and placeholders no longer use one
  network's addresses and node names.
- README: how to get a firmware repo for your own mesh (fork the firmware build
  repository) and what happens without one.

## [2.1.0] - 2026-12-06

### Changed

- Releases whose `manifest.json` has another schema than 1, or can't be read,
  are skipped and listed under the release list with the reason, instead of
  failing the whole release check. Image entries with a malformed `base_hash`
  or variant, or a file name that isn't a plain `.hex` name, are ignored: the
  file name names a file in the download cache.
- Firmware versions with any build label are understood, not only Hazelwood's
  `-hz.U.L`: `-<label>.U.L` with a label of 1-8 lowercase letters (set in the
  firmware build's `site.toml`). Releases from another site's build of the
  firmware are ordered and checked for upgrades the same way.

## [2.0.1] - 2026-12-06

### Changed

- **Breaking:** the app is now called MeshCore Collector. The repository is
  `meshcore-collector`, release archives are `meshcore-collector-X.Y.Z.tar.gz`,
  and the service is `meshcore-collector.service` with
  `/opt/meshcore-collector`, `/etc/meshcore-collector` and
  `/var/lib/meshcore-collector`. `install.sh` moves an existing
  `meshcore-influx` install there on upgrade, keeping config, state and the web
  password; scripts or monitoring that name `meshcore-influx` need updating.

### Fixed

- `scripts/release.py` no longer claims a rebuilt `.tar.gz` is byte-identical:
  the tar inside is, but the gzip can differ between Python builds.
- A migration test failed when run as root, as on the CI runner, which stopped
  2.0.0 from being published.

## [2.0.0] - 2026-12-06

Tagged but never published (its release build failed); its changes are in 2.0.1.

## [1.0.0] - 2026-12-06

First tagged release. The collector has been in use since October 2026; this
entry lists the changes since the last untagged deployment.

### Changed

- "Check now" starts right away. Release checks run in their own task instead
  of the polling loop, so a long poll or settings read no longer delays them.
- A settings read stops after three settings in a row get no reply, instead
  of trying every remaining setting on a node that is out of reach. Settings
  it didn't get to keep their last values, and the read reports how many
  weren't read.
- Releases are ordered by firmware version instead of publish date. A bridge
  release published after a newer one now sorts in between: the newer release
  stays "latest", nodes already on it aren't offered the bridge, and a
  multi-step LoRa update can step through it.

### Fixed

- Two requests for the same delta or image at once (release check, Updates
  dialog, rollout) no longer build or download it into the same temporary
  file at the same time.

### Added

- Tests for release ordering (`python3 -m unittest discover tests`).
