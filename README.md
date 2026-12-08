# MeshCore Collector

Polls MeshCore nodes **over the mesh** through a companion radio attached to this
machine (USB serial, TCP over WiFi or Ethernet, or BLE), and writes the results to InfluxDB for Grafana:

- **Repeaters**, any number: status counters, telemetry and the neighbour table.
- **Remote companions** (other people's chat nodes): telemetry, but only if their owners share it.
- **The local companion** (the radio on this server): its own radio and traffic stats.
  This uses no mesh airtime.

A built-in web UI manages the nodes, the companion connection and the InfluxDB target.
It can also update repeater firmware over LoRa: it checks a firmware repository for new
releases, builds the delta for each node, and installs it by hand or on a schedule
(see [Firmware update monitoring](#firmware-update-monitoring-lora-ota-repeaters)).

```
[this service] --USB/TCP/BLE--> [companion radio] ~~LoRa mesh~~> [repeater 1..n]
   |      |
   |      +--> InfluxDB --> Grafana
   +--> web UI (:8080)
```

Each node has its own schedule. When a repeater is due, the collector does **login →
status → telemetry → neighbours → logout**. When a remote companion is due, it sends a
single telemetry request. With one radio, nodes are polled one at a time.

## Screenshots

The node list: each node's health, battery, firmware and whether an update is waiting.

![Nodes](docs/screenshots/nodes.png)

A firmware update over LoRa in progress, from preparing the node to verifying the new image.

![Firmware update in progress](docs/screenshots/update-in-progress.png)

Releases from the firmware repository, and which nodes run each one. Automatic updates
install the newest release in a weekly window, on a canary node first.

![Release checks](docs/screenshots/releases.png)

![Automatic updates](docs/screenshots/auto-updates.png)

The pictures use anonymised data from a running collector, with made-up names, keys
and addresses (`docs/demo/api.json`). `docs/demo/server.py` serves the web UI with it, and
`docs/demo/shoot.py` retakes the pictures.

## Install on a Linux server (systemd)

```sh
git clone https://github.com/rkoberholtz/meshcore-collector.git
cd meshcore-collector
sudo ./install.sh              # or: sudo ./install.sh --port 9090
```

Or install a release: download `meshcore-collector-X.Y.Z.tar.gz` and its
`.sha256` from the repository's releases page, then

```sh
sha256sum -c meshcore-collector-X.Y.Z.tar.gz.sha256
tar -xzf meshcore-collector-X.Y.Z.tar.gz
cd meshcore-collector-X.Y.Z
sudo ./install.sh
```

The installer:
- creates a `meshcore` system user, with serial and Bluetooth access
- installs to `/opt/meshcore-collector`, in its own Python virtualenv
- writes a starter config to `/etc/meshcore-collector/config.toml`, picking up the
  first `/dev/serial/by-id` device it finds
- asks for the web UI password
- starts `meshcore-collector.service`
- prints the URL

Then open `http://<server>:8080/` and set things up:
1. **Radios:** check the radio the installer added (serial port, or switch to TCP/BLE).
2. **InfluxDB:** enter the URL, org, bucket and token, then click *Test connection*.
3. **Repeaters:** click *Add repeater* and pick from the repeaters the companion
   has heard. This fills in the key prefix, so the name is just a label you can change.

**Upgrading:** `git pull && sudo ./install.sh`, or unpack a newer release and run
`sudo ./install.sh` in it. This keeps your config and state, and restarts the service.

**Upgrading from `meshcore-influx`** (the app's name before 2.0.0, as
*meshcore-repeater-stat-influx*): `install.sh` moves the install once the new code is
ready. It stops `meshcore-influx.service`, renames `/etc/meshcore-influx` and
`/var/lib/meshcore-influx` to `/etc/meshcore-collector` and `/var/lib/meshcore-collector`,
removes `/opt/meshcore-influx` and the old unit, and starts
`meshcore-collector.service`. Config, state and the web password come along unchanged.
If both an old and a new folder exist it stops without changing anything; a run that
fails part way finishes when run again. Logs from before the move stay under
`journalctl -u meshcore-influx`. If you cloned the repository, point it at the new name:
`git remote set-url origin <the repository URL, ending in /meshcore-collector.git>`.
The installed version is in `/opt/meshcore-collector/VERSION`.

**Releasing** (maintainers): add the version's entry to `CHANGELOG.md`
(`## [X.Y.Z] - YYYY-MM-DD`, moved up from *Unreleased*), commit, then push a
`vX.Y.Z` tag. The release workflow runs the tests, builds the `.tar.gz` and its
`.sha256` with `scripts/release.py`, tests the unpacked archive, and publishes the
release. A tag without a changelog entry fails, and a release is never replaced.
**Uninstalling:** `sudo ./install.sh --uninstall`. This keeps `/etc/meshcore-collector` and
`/var/lib/meshcore-collector`.

| | |
|---|---|
| Logs | `journalctl -u meshcore-collector -f` (the most recent lines are also on the UI's *Logs* tab) |
| Reset the web password | `sudo runuser -u meshcore -- /opt/meshcore-collector/.venv/bin/python /opt/meshcore-collector/meshcore_influx.py -c /etc/meshcore-collector/config.toml --set-password` |
| Firewall | `sudo ufw allow 8080/tcp` if ufw is active |

## Web UI

The sections are in a sidebar on the left; collapse it to icons with the button at its
bottom (on a phone it opens from the menu button). **Help** in the sidebar explains every
screen, field and feature, and the **?** next to each card opens it at that card's section.

- **Nodes** (repeaters and remote companions):
  - status of each node: OK, failed (with the reason), polling or queued
  - battery and low-power badge, last success, next poll
  - *Poll now*, *Edit*, *Manage*, *Add node*
  - in the editor: enable or disable the node, choose which requests to make
    (repeaters), opt in to location (companions), and override the interval or battery thresholds
  - *Manage* (repeaters): the settings held in the node's own firmware — read on demand,
    edited one at a time, exported as JSON. See
    [Managing a repeater's own settings](#managing-a-repeaters-own-settings)
  - *Groups*: name your own groups (e.g. "My nodes", "Neighbours"), order them, rename or
    delete them; pick a node's group in its editor. The list shows each group as a
    collapsible section with ungrouped nodes last (stored as `[groups] names` and each
    node's `group`)
- **Radios:**
  - every radio the collector uses (`[[radios]]`), each with its connection (serial, TCP
    or BLE, with a picker for detected serial ports) and roles: **Polls nodes** (one radio)
    and **Sends OTA updates** (at most one). One radio can do both; see
    [One radio for polling and updates](#one-radio-for-polling-and-updates)
  - whether each radio can send OTA updates, checked when it is saved (see
    [The OTA check](#the-ota-check))
  - live stats for the polling radio: battery, uptime, noise floor, RSSI and SNR,
    packets, airtime, contacts heard
  - every contact it has heard, with a one-click *Add* for repeaters and companions
- **InfluxDB:** URL, org, bucket and token, plus a *Test connection* button that does a
  real test write. Also shows the last write and the last error.
- **Polling defaults:** interval, retries, timeout and low-battery back-off.
- **Logs:** the last 300 log lines. **Account:** change the password.

Changes apply immediately, with no restart. They're saved back to `config.toml`,
which you can still edit by hand; the service notices and reloads it. An invalid
hand edit is rejected and logged, and the service keeps its current settings.

**Security.** There is one admin password, stored as a scrypt hash. Sessions are an
HttpOnly, SameSite=Strict cookie, and all changes must be sent as JSON, which blocks
cross-site form posts. Secrets (InfluxDB token, repeater passwords, BLE PIN) are never
sent to the browser. The UI uses plain HTTP, so keep it on your LAN or put it behind
a reverse proxy with TLS (set `[web] listen = "127.0.0.1"`).

## Managing a repeater's own settings

*Manage* in the Nodes list opens the configuration the repeater keeps in its own firmware:
identity and location, radio parameters and power, routing (forwarding, hop limits, delays,
duty cycle), advert intervals, bridge, GPS and regions. Nothing is read from the node
automatically — the window shows the values as the node reported them the last time they were
read, and the timestamp says when that was. *Refresh* reads all of them. If
three settings in a row get no reply, the read stops there (the node is likely
out of reach) instead of holding the radio for every remaining setting; the
settings it didn't get to keep their last values.

Reading is **one CLI command per setting** through the companion radio, because the firmware
has no command that dumps its configuration. A full read is around 45 settings, so expect a
few minutes on a busy mesh; it runs in the background with a progress bar and survives closing
the window. The node's own polls wait until it is done, since one radio talks at a time. The
last read is kept in `node-config.json` next to the state file, so it is still there after a
restart.

Writing is **one setting at a time**: each row has its own *Save* which sends the `set`, then
reads the setting back. What the node reports wins — the firmware rounds some values (advert
intervals to even minutes, the AGC reset interval to multiples of 4, duty cycle through the
airtime factor), and a refusal (`Error: …`) is shown under that row. The **↻** beside a
setting reads only that one, which takes a few seconds instead of a whole refresh. Settings a
node does not have — older firmware, or a board without a bridge, GPS or battery ADC — are
counted at the bottom and hidden behind a toggle.

**Firmware variants.** Some builds add settings stock MeshCore doesn't have. Give a repeater a
`firmware` in the window (or `firmware = "keymind"` in `config.toml`) and that build's settings
join its list. Keymind's Cascade brings 84 of them, grouped as they appear in the firmware's
own `docs/cli_commands.md`:

- **Radio 2** — `radio2`, `radio2.cross`, `radio2.timing`: a second LoRa profile and the
  measured cost of switching between the two.
- **Radio extras** — `radio.preamble`, `radio.fem.rxgain`/`.txgain`, the `radio.rxps.*`
  duty-cycle family, `preset` (named radio presets) and `radio.timing`.
- **Retries and clock** — `direct.retry` with `heard`, `base`, `step`, `margin`, `cr` and
  `count`; `flood.retry` with `count`, `path`, `group.path`, `advert`, `prefixes`, `ignore`,
  `bridge` and `bucket`; `retry.preset`; `recent.repeaters`; the `clock.sync.*` estimator.
- **Battery forwarding** — `repeat.battery`, `flood.battery`, `battery.forward`, the
  `battery.empty`/`.full` endpoints, `battery.profile` (li-ion, LiFePO4, custom), the
  `battery.alert.*` thresholds and the nRF52 `pwrmgt.cutoff`/`bootlock` pair.
- **Operating hours** — `power.schedule`, `power.hours` and its offset, `power.daylight`,
  `power.emergency`, `power.awake`: sleeping outside a window, at night, or at 5 %.
- **Access** — `guest`, guest sessions and logins, `telemetry.access`, the ACL listing.
- **Beacons**, **Watchdogs and reboots**, **Routing extras** (`flood.channel.data*`,
  `flood.moderation`), **MQTT** (`mqtt.enabled`, `rx`, `tx`, `advert.verify`, `ntp`),
  **RS232 bridge** (`rs232.*`, `bridge.uart`, `bridge.format`) and the ESP32 **Web UI**.

The node answers `??: <key>` for anything its build lacks, and those rows stay hidden — which
is why the list can cover the whole documented CLI without lying about your firmware.

**Extra settings** cover everything that isn't a plain setting: a command the variant table
doesn't know, or one with a form of its own (`set battery.cutoff off`, `setperm <pubkey> 2`,
`add preset <name> <slot> <radio>`). Any CLI name in `extra_settings` (or typed into the
window) is read with `get <name>` and written with `set <name> <value>`, shown as plain text.
Both are saved in `config.toml`, per repeater, and *Save and read the new ones* reads whatever
the list just gained.

**Console.** The window also has a small console for anything the rows don't cover: any CLI
command, one at a time, answered by the node itself (`get tx`, `ver`, `stats`,
`set advert.interval 240`, `clear stats`, `neighbors`). It goes through the same queue as polls
and settings reads, so it waits its turn rather than colliding with them. A `set` of a setting
the catalogue knows is read back afterwards, so the rows don't go stale. Up and down recall
what you have run. The one thing it won't send is a command naming a secret — `prv.key`,
`password`, `guest.password`, `bridge.secret`, `wifi.pwd` — because those live only on the
server; edit them in `config.toml` (or via `--set-password`).

*Export* downloads a JSON file with the values as last read, the `set` commands that would
restore them, and lists of what the node lacks and what failed. The guest password and bridge
secret are never exported, and the admin password is not manageable here at all: it is what
this collector logs in with.

Three changes ask for confirmation because they can cut the node off: new radio settings (it
leaves the mesh until it is rebooted onto the new channel), forwarding off, and a new name
(this collector finds the node by the name in its entry, so that may need updating too).

## Run by hand (any OS)

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp config.example.toml config.toml   # edit it
python meshcore_influx.py -c config.toml --set-password        # for the web UI
python meshcore_influx.py -c config.toml --once --force --dry-run -v   # test, prints line protocol
python meshcore_influx.py -c config.toml                       # run forever (+ web UI)
```

Requires Python 3.10+. The companion must run **companion radio firmware**, and the
repeater must already be in its contact list (it gets added when the companion hears
the repeater's advert). A guest password gets you status, base telemetry and the
neighbour table. Use the admin password if you want the extra sensor channels.

> While this script is connected over USB/BLE, the phone app can't use the same
> companion at the same time.

## Remote companions: what to expect

Companions answer only one kind of mesh request: **telemetry** (battery, chip
temperature, and any sensors). There's no login, and no status counters or neighbour
lists. A companion answers only if all of these are true:

1. **Its owner shares telemetry**, either with everyone or with contacts they've
   marked. Basic, location and environment can each be turned on separately; off is
   the usual setting.
2. **It has this server's companion in its contact list.** Requests from unknown
   senders are ignored.
3. **It's switched on and in range.** Phones and handhelds come and go, so expect
   some failed polls. The *Companion reachability* panel shows when it answered.

**Getting them to add you.** On the *Radios* page, under **Let others add this
companion**, you can:

- **Send an advert.** Zero-hop reaches only nodes in direct range and costs almost
  nothing. Flood is repeated across the whole mesh, so use it sparingly.
- **Send adverts automatically.** Off by default; when on, every 3–168 hours. That's the
  range the repeater firmware allows; repeaters default to 47 hours. A successful manual
  advert of the same kind restarts the timer.
- **Show the radio's contact card** as a QR code and `meshcore://` link that the
  other owner can scan or paste.

Being a contact isn't enough on its own. The owner must also **allow telemetry for
your contact**, or for all contacts. Marking you as a *favourite* doesn't do it: the
companion firmware keeps the favourite flag and the telemetry permissions separate.

The collector requests basic and environment telemetry. It requests **location only
if you tick "Include location"** for that companion. Only do that with the owner's
agreement, because it records their GPS position.

## What gets collected

Every point for a node you've put in a group (Nodes → Groups) also carries a `group` tag
with that group's name, e.g. `WHERE "group" = 'My nodes'` in InfluxQL. Ungrouped nodes have
no `group` tag. The tag is added when points are written, so moving a node to another
group applies from then on; earlier points keep the group they had.

| Measurement | Source | Contents |
|---|---|---|
| `meshcore_repeater_status` | `REQ_TYPE_GET_STATUS` | battery mV/V, TX queue, noise floor, last RSSI/SNR, packets rx/tx, flood/direct rx/tx, dup counts, TX/RX airtime, uptime, recv errors, error flags |
| `meshcore_repeater_telemetry` | `REQ_TYPE_GET_TELEMETRY_DATA` (CayenneLPP) | one point per sensor, tagged `channel` + `sensor` (voltage, temperature, humidity, gps…). Usually at least battery voltage and MCU temperature |
| `meshcore_repeater_neighbours` | `REQ_TYPE_GET_NEIGHBOURS` | `count` |
| `meshcore_repeater_neighbour` | same | per zero-hop neighbouring repeater: `snr_db`, `secs_ago`, `last_heard` |
| `meshcore_repeater_info` | `REQ_TYPE_GET_OWNER_INFO` | `firmware` (version string), `owner`, `changed` (1 when the version differs from the last one seen). Checked daily and after a reboot |
| `meshcore_repeater_history` | repeater CLI `get telemetry.temp` / `get telemetry.volt` (keymind/Cascade firmware) | `battery_v`, `temperature_c` (MCU), half-hourly, backfilled after missed polls. Only with `history = true` |
| `meshcore_repeater_update` | this script, `[updates]` (see below) | `status` (`up_to_date`, `ready`, `needs_dfu`, `unknown_base`, `no_release`, `no_delta_support`, `error`), `ready`/`needs_dfu`/`up_to_date` as 0/1, `base_hash`, `latest_tag`, `latest_version`, `delta_bytes`. Written when a node's result changes |
| `meshcore_poll` | this script | repeater polls: per-request success flags, path length, poll duration, `low_power_mode`, `interval_s`, configured battery thresholds, `history_ok` (when a backfill was attempted) |
| `meshcore_companion_telemetry` | remote companion, telemetry request | one point per sensor, tagged `companion`, `channel`, `sensor` |
| `meshcore_companion_poll` | this script | remote companion polls: `success`, path length, duration, `low_power_mode`, `interval_s` |
| `meshcore_local_stats` | local companion, `CMD_GET_STATS` | battery, uptime, TX queue, noise floor, last RSSI/SNR, TX/RX airtime, packet counters, contact counts (`contacts`, `contacts_repeater`, `contacts_chat`, …, `heard_1h`) |
| `meshcore_local_telemetry` | local companion, self telemetry | its own sensors, same shape as the other telemetry measurements |
| `meshcore_node_location` | node positions from heard adverts, the radio's own position, and companion GPS telemetry | `lat`, `lon`, `hops`, `last_advert`, `seen`, `from_gps`, `polled`; tagged `name`, `pubkey`, `type` (repeater/chat/room/sensor/self), `source` (advert/gps). The point time is when the position was observed |

Repeater points are tagged `repeater`, and companion points (local or remote) are
tagged `companion`. Both also carry `pubkey` (12 hex characters).

**Local stats** are collected every 60 seconds by default
(`[poll] local_stats_interval_seconds`; 0 turns it off). The packet counters need
recent companion firmware. On older firmware the Radios page lists what isn't
supported, and the rest is still collected.

## Does the repeater store telemetry history? Upstream: no. keymind/Cascade: a little.

I checked upstream MeshCore against the firmware source (`examples/simple_repeater`, v1.17.x):

- **Nothing is buffered for later.** Every reply is built from live values when the
  request arrives. The min/max/avg history request (`REQ_TYPE_GET_AVG_MIN_MAX`, backed by
  `TimeSeriesData`) is only in the **sensor** firmware (`simple_sensor`). The
  repeater firmware doesn't implement it.
- **The status counters are cumulative since boot**, and they live in RAM. A reboot,
  power loss, or `clear stats` resets them to zero.
- **Gauges are instantaneous.** Battery, noise floor, TX queue, last RSSI/SNR and
  temperature are only valid when sampled. Anything between two polls is never seen.
- **The neighbour table** holds the last-heard time and SNR for up to `MAX_NEIGHBOURS`
  (50 on nearly every board) zero-hop repeaters. It lives in RAM, and the oldest entry
  gets overwritten.
- **The on-flash packet log** (`log start`) can only be dumped over the local serial
  console (`sender_timestamp == 0`), not over the mesh.

### On-device history (keymind/Cascade firmware)

The keymind/Cascade fork (mikecarper/MeshCore, `v1.17.1.x-halo-keymind-cascade`) keeps
**battery voltage and MCU temperature every 30 minutes for 7 days** in RAM, and an admin
can read it back one day at a time with `get telemetry.volt N` and `get telemetry.temp N`.
STM32 builds leave it out.

Set `history = true` on a repeater (or tick *Backfill gaps* in the editor) to use it.
After a successful poll, if the last data written is more than an hour and 1.5 intervals
old, the collector fetches enough days to cover the gap (at most 7). It writes them
to `meshcore_repeater_history`. The first poll with it enabled fetches one day. Notes:

- It needs the **admin** password; guests get "not permitted". The node list shows why
  a backfill was skipped or failed.
- Each day is two CLI round-trips, so a long gap costs some airtime once.
- A reboot clears the history, so gaps across a reboot stay gaps.
- It's skipped when the repeater's clock (reported at login) is more than an hour off,
  because the sample times come from that clock.
- CLI replies arrive as messages on the companion. While it waits for one, the collector
  discards (and logs) any other queued messages.

### So how often should you poll?

Because the counters are cumulative, a missed poll costs resolution, not data. The
next successful poll still gives correct totals and rates. What you lose between polls:

1. **Gauges** (battery, noise floor, temperature): you only see what you sample.
   Battery and temperature change slowly, so 15 min is plenty.
2. **Activity across a reboot**: everything since the last poll before the reboot.
   Watch `uptime_s` dropping to spot reboots.
3. **`direct_dups` / `flood_dups`** are sent as uint16 and wrap at 65,536. A busy
   repeater could wrap these between infrequent polls.

The trade-off is airtime. One cycle is about 4–6 request/response exchanges, and each
one is repeated on every hop between your companion and the repeater. That airtime is
shared with everyone else on the mesh.

**Recommendation:** `interval_seconds = 900` (15 min). Go to 300 s if the repeater is
1 hop away and you want finer traffic graphs. Go to 1800–3600 s if it's several hops
out or the mesh is busy. You can also turn `neighbours = false` to cut the largest
reply.

## Firmware update monitoring (LoRa OTA repeaters)

For repeaters running keymind/Cascade firmware with LoRa OTA, the collector can tell
you whether a newer build is available and whether it can go over the air as a delta.
Turn it on with an `[updates]` block (see `config.example.toml`); it needs:

- the **admin** password for each repeater,
- a firmware repository on GitHub, Gitea or Forgejo whose releases carry a `manifest.json`
  (see [Setting up a firmware repository](#setting-up-a-firmware-repository)), with the
  nodes running a release from it,
- `motatool` on this machine.

### Setting up a firmware repository

Upstream MeshCore's releases can't be used: the collector reads only releases that
carry a `manifest.json`. The simplest way to get such a repository is to fork
[meshcore-hazelwood-firmware](https://github.com/rkoberholtz/meshcore-hazelwood-firmware), whose CI builds and publishes them:

1. Fork it on GitHub.
2. In `site.toml`, set your mesh's `name` and `label` (so your builds can't be mistaken
   for Hazelwood's), its radio defaults and your boards.
3. Open **Actions**, enable workflows (forks start with them off) and run **build**. It
   then runs daily and publishes a release whenever upstream's firmware changes.
4. Flash each repeater once over USB or Bluetooth: the
   [OTAFix bootloader](https://github.com/mikecarper/Adafruit_nRF52_Bootloader_OTAFIX/releases)
   for its board, then a release from your fork (`.uf2` for USB, `.zip` for Bluetooth DFU).
5. Point the collector at the fork: **Repository URL** on the OTA updates tab, or `repo`
   under `[updates]`. Add a read-only **Token** if the repository is private.

Its README covers the details: "Build for your own mesh" for the steps and trimming
features so deltas fit, "Release manifest" for the format, "Bridge releases" for a
release too far from the last one.

What the collector needs from a release, if you publish your own another way:

- a `manifest.json` asset with `"schema": 1`, a `firmware_version` in the node's form
  (`v1.19.0.1-hz.111.1`: upstream version, then `-<label>.<upstream commits>.<local commits>`;
  releases are ordered by it), and `targets` keyed by PlatformIO environment,
- for each image a node can run, an artifact entry with the plain `.hex` `file` name,
  its `variant` (`full-ota` or `reduced-ota`) and `base_hash`: 16 uppercase hex digits,
  the first 8 bytes of the SHA-256 of the image before its `EndF` trailer, as the node
  reports it in `ota self`,
- that `.hex` file as an asset of the same release. The collector checks the hash after
  downloading it.

Drafts are ignored, and only the newest 50 releases are read. A release whose manifest
can't be used is listed as skipped on the OTA updates tab, with the reason. For nodes
flashed with a build that was never released, put its `.hex` (named as the build names
it) in a folder listed in `archive_dirs`, so the collector can still build a delta from it.

Once a day, and after a reboot or firmware change, an admin poll also sends `ota config`,
`ota self` and `ota status` (three short CLI exchanges) to record the image the
repeater runs: its `base_hash`, size, OTA storage and whether its bootloader can apply
deltas. `ota config` comes first because newer firmware only probes its OTA storage
on an OTA command other than `status`/`self`.

Every `interval_hours` the collector reads the releases and indexes every image's
`base_hash`, plus any `.hex` images in `archive_dirs` (for builds that predate the
releases). For each repeater it finds its running image, picks the newest release
image of the same target and variant (full/reduced), downloads both and runs
`motatool build --patch-type in-place`. "Newest" means the highest firmware
version (`v1.19.0.1-hz.111.1`: version, then upstream commits, then local),
not the latest published, so a bridge release built afterwards from an older
upstream commit sorts between the releases it bridges. The node table then
shows one of:

| Status | Meaning |
|---|---|
| Up to date | runs the newest release (or its schedule's pinned one) |
| Update available | a newer release exists; **Updates…** says how it can be installed (below) |
| Unknown image | the running `base_hash` isn't in any release or archive folder |
| No release / Update check failed | nothing to compare with, or a download/motatool error |

For each newer release the **Updates…** dialog shows how it can get there:

| Option | Meaning |
|---|---|
| LoRa OTA | the delta fits the node's in-place staging space; its size is shown. The `.mota` is kept in `cache_dir` |
| LoRa OTA in N steps | too big in one go, but a chain through the releases in between fits; the steps run in turn, and a failure stops the rest |
| Bluetooth DFU | too big even in steps, or the bootloader can't apply deltas (or OTA storage wasn't probed) |

Working this out builds deltas, which can take a minute each the first time, so the
collector does it in the background: at startup, when a new release appears, and when a
node's running image changes, one node at a time. The OTA updates tab shows what it is
working on; a dialog opened before its node is done shows the same and fills in.

Nothing is sent to the nodes beyond those queries unless you install an update (below).
**Check now** on the Release checks card re-reads the releases and rechecks every node.
Release checks run apart from polling (they don't use the radio), so they start
right away even while a poll or settings read is in progress.

### Installing updates from the web UI

With installs allowed (**Allow installs from the web UI** on the OTA updates tab, which is
`enabled` under `[rollout]`; see `config.example.toml`), each node with an update available
gets an **Updates…** button. Picking a release
there runs upstream MeshCore's `tools/lora_ota/lora_ota.py` with that node's delta, through the **OTA radio**: the radio with the `ota` role under Radios, a
`companion_radio_full` on the network (WiFi or Ethernet) that is both controller and seeder
(ports 5000/5001/5002). The updater moves it to a temporary OTA channel for the whole run.
You need:

- the updater checkout and a Python 3.10+ venv with `meshcore-cli` >= 1.6
  (`runner`, `python`, `meshcli`), and `motatool`,
- the OTA radio on the LAN with both repeaters in its contacts. Its control link can be the network
  (TCP port 5000) or USB; the update and its CLI always go over the network (5001/5002),
  so a USB radio needs its IP address too (`ota_host`). On an ESP32 with auto-reset wiring,
  opening the USB port may reset it,
- a `work_dir` the service user can write (the installed unit allows `/var/lib/meshcore-ota`),
- the repeater's **admin** password in its node settings (passed to the updater in
  `MESHCORE_ADMIN_PASSWORD`, never on the command line).

The dialog shows what will be installed and lets you change the temporary channel
(`frequency,bw,sf,cr`; a higher SF is slower but reaches weaker links) and the window
(20–720 minutes; it must cover the whole transfer). For a node the OTA radio only just
reaches, pick a **Relay**: another repeater that hears both well. The updater moves it to
the OTA channel too and forwards through it (`--relay`), so it is also off the normal mesh
and not polled for the run. It must share the target's admin password, which reaches the
updater through the environment rather than its command line. A relay must also have
forwarding on: picking one makes the collector read its `repeat` setting, and if it is
off the dialog offers to turn it on for this update. The collector then sets `repeat on`
before the updater starts and `repeat off` again once it exits (whatever the result),
checking each by reading it back. A restore that doesn't take is retried every 5 minutes
and shown on the update card; it is kept in `forwarding-restore.json` next to the state
file, so a restart doesn't lose it. The OTA radio's saved
route to the target must go through the relay (meshcli `change_path <target> <relay hash>`). The defaults, the OTA radio host and
the release checks are on the **OTA updates** tab; the program and folder paths are shown
there but can only be changed in the config file, so the web password alone can't change
what the collector runs. The updater
always rehearses on that channel for three minutes first and backs out cleanly if the
link doesn't hold. While it runs, a card above the node table shows the phase, the
blocks the node has fetched and the updater's output (also written to
`<work_dir>/<time>-<node>.log`, with the final state in `.json`). **Cancel** sends it
Ctrl-C, which returns every radio to its normal channel first; a partial download stays
resumable. If the node didn't answer a radio restore, the updater first waits about two
hours so a late copy of it can't disrupt the next update; the card says so, with the time. The node isn't polled during the run; afterwards it is polled at once, and
`ota self` confirms the new image.

The updater compares only the `vX.Y.Z.W` part of versions, which Hazelwood builds share
with upstream, so the collector decides "newer" from the `-hz.U.L` identifier
(U upstream and L local commits past the tag) and passes `--allow-non-upgrade` itself.
For two builds from before that scheme (`-hz.N`) it can't tell, and the dialog asks you
to confirm. The delta only applies to the exact running image, and the updater checks
the installed image hash, so nothing else can be installed. One rollout runs at a time;
restarting the collector stops a running one (the node returns to its normal channel
when the TempRadio window ends).

**Two methods.** The *temporary channel* method (`tempradio`, above) moves the node itself
to the OTA channel, so it is off the mesh for the window. The *second radio profile* method
(`tempradio2`, `[rollout] method = "tempradio2"`, or per update and per schedule in the web UI)
keeps the node on its normal channel and adds the OTA channel as a temporary second profile:
it keeps repeating mesh traffic, and if anything fails it is still reachable, so there is no
two-hour wait. Only the OTA radio moves. It is run by `tempradio2_ota.py` (installed next to
the collector), which sets `tx.reply auto`, `radio2.cross auto` and
`tempradio2 <temp_radio2>,rxtx,<minutes>,256` on the node, moves the OTA radio with
`tempradio ...,256`, checks that the node sees the update (`ota ls`), pulls it, installs it,
verifies the new image hash on the normal channel, and puts every setting back (also on
Cancel). It needs firmware with `tempradio2`, and the OTA radio must hear the node directly on
the OTA channel: a route it has learned through another repeater (normal channel) is used for
the steps there, switched to direct while it is on the OTA channel, and put back afterwards;
relayed updates use the temporary channel. Its channel (`temp_radio2`, default
`909.5,500,7,5`) is separate: at SF7 the node catches packets while it switches between both
channels. On a RAK4631 repeater an 84 KB delta took about 6 minutes.

### The OTA check

So a problem shows up when a radio is set up rather than mid-update, the collector checks
whether each radio can send updates: when it is saved, when **Check** is pressed, when the
polling radio reconnects, daily for the OTA radio, and again right before every update.
Bluetooth radios, TCP ports other than 5000 (virtual or shared companions such as openHop's)
and USB radios without an IP address are ruled out from their settings alone, without
contacting the host. Otherwise the collector reads the radio's console (port 5002): its
banner must name a Full Companion with the same public key as the radio's companion
connection, `ver` must answer, and a bare `tempradio` (a status query) must report
temporary-radio support. Port 5001 is never probed. Results are kept in `radios.json` next
to the state file. While the OTA radio can't send updates, the OTA updates page shows a
notice linking to Radios, installs are disabled and automatic updates wait
("OTA radio not ready") instead of counting failures.

### One radio for polling and updates

A Full Companion can hold both roles. While an update runs, the collector lends it to the
updater: it finishes the poll in progress, disconnects, and pauses polling, adverts and
local stats (the Poller pill turns blue). When the updater exits (success, failure or
Cancel; its cleanup has already returned the radio to its normal channel) the collector
reconnects and polls whatever came due. Grafana shows a gap for the run; the counters are
cumulative, so only detail is lost.

### Automatic updates

In the OTA updates tab, **Add schedule** creates a weekly window (days, a start time and
the latest start time, in the collector's local time) and assigns repeaters to it, each
direct or through a relay. With **Install updates automatically** on, the collector starts
the first assigned node whose update is ready, using the OTA radio defaults, when:

- the window is open and no other update is running (a run may finish after the window);
- the update is a real upgrade by its `-hz.U.L` identifier (unclear cases stay manual);
- the release is at least the schedule's **release age** old, so a bad build can be pulled;
- the schedule's **canary**, if set, already runs that release. The canary can be on the
  same schedule; it is listed first, so it updates first and the rest follow in the same window.

When the update is too big to send over LoRa in one go, the collector looks for
LoRa-sized steps through the releases in between, as the Updates… dialog does, and goes
through them in turn as one automatic update. The release age and the canary apply to the
release at the end; only the first step has to start inside the window, and the rest follow
even after it closes. Without such steps the node needs a Bluetooth update.

A schedule can also **pin a release**: its nodes are then taken to that release instead of
the newest one, so a rollout moves only when you change the pin. Nodes already on a newer
build are left alone (nothing is downgraded), and the release age and canary apply to the
pinned release. Manual installs from the Nodes tab still offer the newest release.

Each node gets one try per window. A failed or cancelled automatic update is retried in
the next window (a multi-step one counts once, and carries on from the release the node
reached); after two in a row the node is **paused** until you press Resume (or a
manual install succeeds). A relay with forwarding off is turned on for the update and set
back afterwards, as with the Updates… dialog. Each node's line in the Nodes tab says what
its schedule is waiting for. The schedules are stored in `[auto_update]` in the config.

### Update history

The OTA updates tab lists every update the collector has run, manual and automatic,
newest first: when, which node, from and to which build, how it was started (manually,
or automatically and by which schedule, direct or via a relay), the result with where
it stopped and why, and how long it took. **Log** shows that run's full output. The
history is read from the run folder (`<work_dir>/<time>-<node>.json` and `.log`), so it
covers runs from before this view existed; a run cut short by a collector restart has
no summary and is listed as interrupted.

## Low-battery back-off (solar nodes)

Every poll costs the repeater some power: it has to receive and transmit the
replies. So when its battery is low, the collector polls less often:

```
battery < low_battery_mv              -> low-power mode: poll every low_battery_interval_seconds,
                                         skip the requests in low_battery_skip
battery >= recover_battery_mv         -> back to normal interval
in between                            -> stay in whichever mode you're in (hysteresis)
```

The defaults are 3500 / 3750 mV, 1 hour, and skip neighbours. They suit a single
Li-ion cell. LiFePO4 has a much flatter curve, so use something like 3200 / 3300.

- **Where the battery reading comes from:** the status reply. If status is disabled
  or fails, it falls back to the voltage reading in telemetry. A board that reports
  0 mV can't measure its battery, so the back-off never triggers for it.
- **Per-repeater settings:** any `[poll]` setting except `state_file` can be overridden in a
  `[[repeater]]` block. For example, use `low_battery_mv = 0` for a mains-powered repeater.
- **First run:** with no history, the collector starts in low-power mode if the
  battery is below the *recover* level. This is the safe choice for solar nodes.
- **State file:** `state.json` keeps the mode and last poll time across restarts.
  This also means `--once` from cron works: run it every few minutes and it only
  polls repeaters that are due. `--force` polls everything regardless.
- **Unreachable repeater:** a repeater with a flat battery usually doesn't answer.
  The collector stays in its current mode and tries again at the current interval.

## Grafana dashboard

There are two dashboards. Import each one under Dashboards → New → Import; they
link to each other.

### Mesh dashboard (`grafana/meshcore-repeater-dashboard.json`)

Pick your InfluxDB data source, a **Repeater** and one or more **Companions** from the
dropdowns at the top. **Group** (your Nodes → Groups) narrows the Repeater and Companion
lists; *All* includes ungrouped nodes. Sections:

- **Overview stats:** battery, polling mode, poll interval, poll success %,
  uptime, noise floor, temperature, neighbour count.
- **Power:** battery voltage with the low/recover thresholds drawn as dashed lines.
  The thresholds are read from the data, so they always match your config. There's also
  a polling-mode / reachability timeline, temperature, and poll interval. Backfilled
  on-device history is drawn dotted on the battery and temperature graphs.
- **Radio:** noise floor and RSSI, SNR, TX/RX duty cycle %, packets per hour,
  flood vs direct, duplicates and receive errors, TX queue and error flags.
- **Neighbours:** SNR history and latest SNR for each neighbouring repeater.
- **Collector & link health:** poll duration, hop count, uptime (reboots show as
  drops), firmware version, and any extra telemetry sensors. Firmware changes are
  also marked as annotations across all graphs.
- **This server's companion:** noise floor, RSSI, duty cycle, packets per hour,
  contacts heard, battery and SNR.
- **Remote companions** (filtered by the *Companion* selector): battery, latest
  battery, reachability, temperature, and any other shared sensors (e.g. illuminance).

### Node map (`grafana/meshcore-map-dashboard.json`)

A Geomap with **one point per node**, with a table of them underneath. The layers are
repeaters (green), companions (blue), rooms and sensors (purple), and this server's
radio (red star). The map zooms to fit the nodes. **Group** shows only the nodes in the
chosen groups; *All* shows every node, including contacts you don't poll.

A node's position can come from two places:
- **Its adverts**, as heard by your radio. These are checked every 15 minutes
  (`[poll] location_interval_seconds`; 0 turns it off) and cost no airtime.
- **GPS telemetry**, for companions you've set to *Include location*. This
  arrives every time the companion is polled.

Each position is stored with the time it was observed, and the map shows the
**newest one** for each node. The table's *Source* and *Position from* columns say
where it came from and when. Only positions observed within the dashboard's time
range are shown (7 days by default), so widen the range to include nodes that
advertise rarely. Nodes that don't advertise a position aren't shown. The map tiles
load from Grafana's default basemap service, so the browser viewing the dashboard
needs internet access.


The queries are **InfluxQL**, which works with InfluxDB 1.x, 2.x and 3.x:

- **InfluxDB 1.8:** add an InfluxDB data source with query language *InfluxQL*.
- **InfluxDB 2.x:** create a DBRP mapping for the bucket first:
  `influx v1 dbrp create --db meshcore --rp autogen --bucket-id <id> --default`.
  Then add the data source as InfluxQL, with the token in an `Authorization: Token <token>` header.
- **InfluxDB 3:** use the InfluxQL query language option.

The **Battery** stat's colour thresholds are static, set to 3.50 / 3.75 V. Edit them if
your config differs.

I tested the dashboard on Grafana 13.2 against InfluxDB 1.8, using simulated
data written by this collector.

## Grafana queries

Counters reset on reboot, so always use a non-negative derivative.

**InfluxQL** (packets/min received):
```sql
SELECT non_negative_derivative(last("packets_recv"), 1m) FROM "meshcore_repeater_status"
WHERE $timeFilter AND "repeater" = 'My Repeater' GROUP BY time($__interval)
```

**Flux** (TX duty cycle %):
```flux
from(bucket: "meshcore")
  |> range(start: v.timeRangeStart, stop: v.timeRangeStop)
  |> filter(fn: (r) => r._measurement == "meshcore_repeater_status" and r._field == "tx_airtime_s")
  |> derivative(unit: 1s, nonNegative: true)
  |> map(fn: (r) => ({r with _value: r._value * 100.0}))
```

Other useful panels:
- battery_v
- noise_floor_dbm
- neighbour `snr_db` grouped by `neighbour_name`
- `meshcore_poll.success` as a state timeline, for "is the repeater reachable"

## License

MIT; see [LICENSE](LICENSE).
