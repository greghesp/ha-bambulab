<img src="https://rawcdn.githack.com/home-assistant/brands/bfecc94a4e84b3107445849311f43d85f850f63f/custom_integrations/bambu_lab/icon@2x.png" alt="Bambu Lab integration icon" width="112" align="right">

# ha-bambulab

[![Static Badge](https://img.shields.io/badge/HACS-Default-41BDF5?style=for-the-badge&logo=homeassistantcommunitystore&logoColor=white)](https://github.com/hacs/integration)
![GitHub Downloads (all assets, all releases)](https://img.shields.io/github/downloads/greghesp/ha-bambulab/total?style=for-the-badge)
![GitHub Issues or Pull Requests](https://img.shields.io/github/issues/greghesp/ha-bambulab?style=for-the-badge)
[![Discord](https://img.shields.io/discord/1337028866643857429?style=for-the-badge&logo=discord&logoColor=white&label=Discord&color=7289da)](https://discord.gg/rsUHAW3DKz)
[![License: MIT](https://img.shields.io/github/license/greghesp/ha-bambulab?style=for-the-badge)](LICENSE)

[![Minimum HA Version](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fraw.githubusercontent.com%2Fgreghesp%2Fha-bambulab%2Frefs%2Fheads%2Fmain%2Fhacs.json&query=homeassistant&style=for-the-badge&label=Minimum%20HA%20Version)](hacs.json)<br>
![GitHub Release Date](https://img.shields.io/github/release-date/greghesp/ha-bambulab?style=for-the-badge&label=Latest%20Release) [![GitHub Release](https://img.shields.io/github/v/release/greghesp/ha-bambulab?style=for-the-badge)](https://github.com/greghesp/ha-bambulab/releases)<br>
![GitHub Release Date](https://img.shields.io/github/release-date-pre/greghesp/ha-bambulab?style=for-the-badge&label=Latest%20Beta%20Release) [![GitHub Release](https://img.shields.io/github/v/release/greghesp/ha-bambulab?include_prereleases&style=for-the-badge)](https://github.com/greghesp/ha-bambulab/releases)

> A Home Assistant integration for **Bambu Lab** 3D printers.
> Live print status, temperatures, fans, AMS and external spool filament,
> chamber camera, print controls, HMS errors, device triggers, MakerWorld
> stats and a set of built-in dashboard cards. Connects through Bambu Cloud
> or directly to the printer on your LAN.

![Bambu Lab dashboard cards: print status, AMS, AMS 2 Pro and external spool](docs/images/readme/overview.png)

<sub>The bundled dashboard cards, rendered with sample data. Your cards show
your printer's real values and print preview.</sub>

Full documentation lives at **[docs.page/greghesp/ha-bambulab](https://docs.page/greghesp/ha-bambulab)**.
For questions and help, join us on [Discord](https://discord.gg/rsUHAW3DKz).

## Contents

- [Supported printers](#supported-printers)
- [How it works](#how-it-works)
- [Features](#features)
- [Dashboard cards](#dashboard-cards)
- [Installation](#installation)
- [Configuration](#configuration)
- [Bambu Lab firmware and authorization](#bambu-lab-firmware-and-authorization)
- [Automations](#automations)
- [Actions](#actions)
- [Troubleshooting](#troubleshooting)
- [Contributing](#contributing)
- [License](#license)

---

## Supported printers

| Series | Models |
|---|---|
| A | A1, A1 Mini, A2L |
| P | P1P, P1S, P2S, P3C |
| X | X1, X1 Carbon, X1E, X2D |
| H | H2C, H2D, H2D Pro, H2S, H3C |
| R | R1 laser engraver/cutter (read-only) |

AMS units: **AMS**, **AMS Lite**, **AMS 2 Pro**, **AMS HT**, **AMS 3H** and
**AMS 3P**, plus the external spool holder. Some entities only exist on some models;
the [entity reference](https://docs.page/greghesp/ha-bambulab/entities) says
which.

---

## How it works

Bambu Lab printers publish their state over **MQTT**. The integration
subscribes to that feed and pushes updates into Home Assistant as they
arrive (`local_push`), with no polling delay.

| Connection | What you provide | What you get |
|---|---|---|
| **Bambu Cloud** (recommended) | Bambu Lab account e-mail and password (or an e-mailed code), optionally the printer's IP | Everything, including print weight/length and cover image from your cloud print history, and MakerWorld stats. Adding the IP connects sensor data directly to the printer, which is faster and more reliable |
| **LAN Mode** | Serial number, IP address and access code | Everything that comes from the printer itself. Works without an internet connection and with printers set to LAN Only Mode |

Two-factor authentication is supported. Bambu accounts created with
Google, Apple or Facebook log in with a code ([how](#signed-up-with-google-apple-or-facebook)).

---

## Features

A short tour. The complete list, with per-model notes, is in the
[entity reference](https://docs.page/greghesp/ha-bambulab/entities).

### Print progress
| Entity | Description |
|---|---|
| Print Status | `idle`, `prepare`, `running`, `pause`, `finish`, `failed`, … |
| Current Stage | What the printer is doing (e.g. auto bed levelling, printing), with its planned start-up stages as attributes |
| Print Progress | Percentage complete |
| Current Layer / Total Layer Count | Layer counter |
| Remaining Time / Start Time / End Time | Time left and the estimated finish |
| Print Elapsed Time | How long the current or last print has run; frozen when the print ends |
| Last Timelapse | File name of the newest downloaded timelapse, with its local `path` and `/local/` `url` as attributes |
| Task Name | The job being printed, with the AMS mapping per slicer filament as an attribute |
| Print Weight / Print Length | Filament the job needs (with Bambu credentials, or loaded from the printer) |
| Print Bed Type | Plate chosen in the job |
| Cover Image / Pick Image | The slicer's preview of the plate, and the object map used to skip objects |
| Printable Objects / Skipped Objects | Objects on the plate and the ones skipped so far |
| Total Usage Hours | Running estimate of printer hours |

The models and timelapses behind the print history are cached in Home
Assistant. The printer's **Configure** dialog sets how many models and
timelapses to keep and a total size limit (a model count of 0 stops
downloading models). Delete single files from the print history popup in the
Print Status card, or empty the cache with `bambu_lab.clear_file_cache`
([details](https://docs.page/greghesp/ha-bambulab/setup)).

### Temperatures and fans
| Entity | Description |
|---|---|
| Nozzle / Target Nozzle | Per nozzle on dual-nozzle printers (left, right and active) |
| Bed / Target Bed | Heated bed |
| Chamber / Target Chamber | Chamber temperature (P2, X1 and H2); target on X1E and H2 |
| Aux, Chamber, Cooling fans | Speed in %, as `fan` entities you can control. Some models name them Part and Exhaust fan; dual-nozzle printers have left and right aux fans, and the air purifier shows where fitted |

### Filament
| Entity | Description |
|---|---|
| AMS Tray 1–4 (1–9 on the AMS 3H, 1–7 on the AMS 3P) | Loaded filament per slot. Colour, type, remaining %, nozzle temperature range, K value and RFID serial as attributes |
| AMS Humidity Index / Humidity / Temperature | Per AMS unit |
| AMS 3H Zone Temperature / Humidity / Remaining Drying Time | Per drying zone of the H3C's AMS 3H, which has no unit-wide reading. The trays in each zone are an attribute |
| AMS 3P Zone Temperature / Humidity | Per zone the P3C's AMS 3P reports. Its optional drying module is not supported yet |
| AMS Drying | Drying state, time left, temperature and filament (AMS 2 Pro / AMS HT) |
| Active Tray | The slot feeding the nozzle right now, with the grams left (`remaining_weight_g`) on printers that report it |
| Left / Right Extruder Tray | Dual-nozzle printers: the tray or external spool loaded into each extruder |
| External Spool | Filament on the external spool holder, same attributes as a tray |
| Hotend Rack | Mounted/docked hotends, wear and usage time (H2C Vortek), PrintTools and their temperatures (Swaptek), with buttons to raise and lower the rack |
| External AMS heater | Runs a SUNLU AMS Heater or EIBOS Series X from the smart plug it's powered by, switching on and off at the AMS humidity you set, with a temperature cutoff and maximum runtime ([details](https://docs.page/greghesp/ha-bambulab/entities#external-ams-heater-or-dryer-sunlu-ams-heater-eibos-series-x)) |

### Controls
| Control | Notes |
|---|---|
| Pause / Resume / Stop | Control the active print |
| Chamber Light (and Heatbed Light on H2D) | On/off |
| Bed, Nozzle and Chamber target temperature | Chamber on X1E, H2, H3C and X2D only |
| Printing speed | Silent / Standard / Sport / Ludicrous |
| Airduct Mode | Cooling or heating (P2S, H2, H3C, X2D) |
| Buzzer, Prompt Sound | Model-specific extras: the buzzer on the H2 series, prompt sound on A1, A2L, H2, H3C, P2S and X2D |
| Retry loading filament / Filament loaded | Answer the printer's prompt while loading the external spool |

The H2D laser and cutter module adds **Tool Module**, **Laser/cutter
material** and **Laser check-in remaining** (seconds until the printer pauses
for a check-in).

The **Bambu Lab R1** laser engraver/cutter is supported read-only: job status,
progress and remaining time, task type, stage progress and time left, material,
exhaust fan, water cooling and fire extinguisher state, and the fitted laser
module's power rating. It gets no controls and no printer-only entities such as
temperatures, fan controls, AMS, filament or storage.

### Filament Inventory
Add a **Filament Inventory** entry (it reuses a printer entry's Bambu
credentials) to bring in the spools from Bambu's Filament Manager: a
**Filament Inventory** sensor (spool count, every spool as an attribute) and
**Filament Inventory Remaining** (grams across all spools), refreshed every
60 minutes ([details](https://docs.page/greghesp/ha-bambulab/entities#filament-inventory)).

### Camera
A **chamber camera** entity on every model. On P1/A1 printers it needs the
printer's IP; on X1 enable *LAN Mode Liveview*; on X2, P3, H2, and H3 series printers
enable *LAN Only Liveview* ([details](https://docs.page/greghesp/ha-bambulab/setup)).
A **Camera** switch turns the camera on or off, and the camera is
unavailable while the printer is offline. On P1/A1/A2L, the **Image sensor
camera** switch shows the chamber image as an image entity instead. On H3C
printers with a BirdsEye camera, the **Live view camera** select switches the
stream between the Main and BirdsEye cameras (one at a time); it works even
on firmware that restricts other controls.
A **Print snapshot** image entity keeps a still from that camera, refreshed while
a print is active. Set **Print snapshot interval** (seconds) to turn it on
([details](https://docs.page/greghesp/ha-bambulab/entities#print-snapshot)).

### BIQU Panda devices
Link a **Panda Breath** chamber heater, **Panda PWR** smart power switch or
**Panda Status / Aura** light to a printer from the integration's
**Configure** dialog. Each appears as a device under the printer: the Panda
Breath's heater, mode, target temperature and filament drying; the Panda
PWR's outlets, voltage, current, power and energy; and the Panda Status
light ([details](https://docs.page/greghesp/ha-bambulab/entities#biqu-panda-devices)).
The Print Status card shows them as a row of chips: the chamber temperature
(glowing while heating), drying time left, the PWR's power draw, and the
light, which you can tap to switch.

![Print Status card chips for a Panda Breath, Panda PWR and Panda Status](docs/images/readme/print-status-panda.png)

### Diagnostics
HMS errors (with codes, descriptions and wiki links), print errors, online
state, Wi-Fi signal, SD card and external storage status, enclosure door,
firmware update available, MQTT connection mode, Developer LAN mode, MQTT
encryption, P1S upgrade kit installed (P1P) and a **Force Refresh** button.
Turn on **Enable firmware update support** in the advanced options for a
Firmware update entity that can install new firmware.

### MakerWorld
Add a **MakerWorld Account Statistics** entry (it reuses a printer entry's
Bambu credentials) and your account's MakerWorld profile appears as its own
device: points (earned, spent, exclusive), boosts and boost tokens,
downloads, prints, published and featured models, likes, collects,
followers, level, badges and contest wins, plus creator income: wallet
balance, pending and total income, model sales and redeemable cash.
Refreshed every 4 hours ([details](https://docs.page/greghesp/ha-bambulab/entities#makerworld)).

---

## Dashboard cards

The integration ships its own cards and registers them for you when your
dashboards are UI-managed. **Edit dashboard → Add card → search "Bambu Lab"**.
Every option is in the visual editor.

Don't use them? Turn off **Add the Bambu Lab cards to the dashboard resources**
in the printer's options (**Settings → Devices & services → Bambu Lab →
Configure**). Once no printer has it on, the resource is removed and dashboards
stop downloading the cards.

### Dashboards opened while the printer is disabled

If an automation disables the printer entry when power is off, a dashboard opened
during that time can show **Configuration error** when the printer comes back.
The browser has already read the resource list. To keep the bundled cards
available, add this to `configuration.yaml` and restart Home Assistant:

```yaml
bambu_lab:
  keep_cards_registered: true
```

This also loads the card module when Home Assistant starts with every printer
entry disabled. It does not connect to a disabled printer. At least one configured
printer must still have **Add the Bambu Lab cards to the dashboard resources**
turned on. Removing the last such printer removes the resource.
For YAML-managed dashboards, keep your existing manual resource declaration.

The default is off. To turn it off while all printers are disabled, set the
option to `false` and restart once before removing the YAML block.

### Print Status card

A picture of your printer with live values laid over it: progress and time
left on the screen, nozzle, bed and chamber temperatures, fans, light,
door, humidity and the print preview on the bed. Tap a value to open it.

| Light theme | Dark theme |
|---|---|
| ![Print Status card, light theme](docs/images/readme/print-status-light.png) | ![Print Status card, dark theme](docs/images/readme/print-status-dark.png) |

```yaml
type: custom:ha-bambulab-print_status-card
printer: <printer device id>
```

### AMS cards

The **AMS card** shows one AMS unit with its humidity and temperature. The
active slot is highlighted and animated, and remaining filament shows when
it's enabled in the slicer for a Bambu spool. The **AMS Graphic card** draws
the unit itself (AMS, AMS 2 Pro, AMS HT) with fill levels and labels. Tap a
spool to see its details or change its filament.

The H3C's **AMS 3H** uses the AMS card, laid out like the unit: two back
spools beside the dry box, whose temperature, humidity and drying time left
show above its two spools, and the five front spools below
([details](https://docs.page/greghesp/ha-bambulab/frontend/cards/ams-card#ams-3h)).
The P3C's **AMS 3P** shows its three back spools above the four front ones.

With an external AMS heater set up, the AMS card's info bar also shows the
heater: **Off**, **On**, **Auto** (drying mode waiting for the humidity to
rise), **Drying**, or **Limit** once it hits the maximum runtime. Tap it to
open drying mode.

![AMS card info bar with the external heater drying](docs/images/readme/ams-card-heater.png)

| AMS card (vector style) | AMS Graphic card (AMS 2 Pro, dark) |
|---|---|
| ![AMS card in vector style with info bar](docs/images/readme/ams-card-vector.png) | ![AMS Graphic card for an AMS 2 Pro](docs/images/readme/ams-card-graphic.png) |
| **AMS 3H, dry box drying** | **AMS 3H, dry box idle** |
| ![AMS 3H in the AMS card while its dry box is drying](docs/images/readme/ams-card-ams3h-drying.png) | ![AMS 3H in the AMS card with its dry box idle](docs/images/readme/ams-card-ams3h-idle.png) |

```yaml
type: custom:ha-bambulab-ams-card
ams: <AMS device id>
style: vector        # or graphic
show_info_bar: true
```

### Spool and Print Control cards

| Spool card (external spool) | Print Control card |
|---|---|
| ![Spool card showing the external spool](docs/images/readme/spool-card.png) | ![Print Control card with speed, pause, resume and stop](docs/images/readme/print-control-card.png) |

- **Spool card**: one spool, the external spool or a single AMS slot (any of the AMS 3H's nine).
- **Print Control card**: printing speed plus Pause, Resume and Stop, and
  **skip objects** on the plate mid-print.

### Error and Skip Objects cards

- **Error card** (`custom:ha-bambulab-error-card`): the current print error
  and HMS errors for one or more printers, most severe first, each HMS error
  linked to its Bambu Lab wiki page. It can hide itself while there are no
  errors.
- **Skip Objects card** (`custom:ha-bambulab-skip_objects-card`): just the
  skip objects button, as a small card for your own layouts.

### AMS Gauge and Filament Inventory cards

- **AMS Gauge card** (`custom:ha-bambulab-ams-gauge-card`): a circular
  gauge per spool, for the AMS, AMS 2 Pro, AMS HT, AMS 3H and AMS 3P.
- **Filament Inventory card** (`custom:ha-bambulab-filament-inventory-card`):
  browse your Filament Manager spools and filter them by search, printer,
  brand and type. Needs a [Filament Inventory](#filament-inventory) entry.

Each card's options are in the [card docs](https://docs.page/greghesp/ha-bambulab/frontend).

### YAML-mode dashboards

The cards aren't registered automatically, so add the resource yourself:

```yaml
lovelace:
  mode: yaml
  resources:
    - url: /bambu_lab/ha-bambulab-cards.js
      type: module
```

Prefer a full pre-built dashboard? WolfWithSword's
[dashboard configurator](https://www.wolfwithsword.com/bambulab-home-assistant-dashboard/)
generates one (it uses other community cards, not these).

---

## Installation

<!-- ha-marketplace:exclude-start -->
[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=greghesp&repository=ha-bambulab&category=integration)

The button opens ha-bambulab in your Home Assistant. On Home Assistant
2026.10 or older it opens HACS instead, if you have it installed.

### Marketplace (Home Assistant 2026.11 and newer)

ha-bambulab is in the Marketplace catalog. Click the button, or:

1. Go to **Settings → Marketplace**. The first time, accept the
   community-content warning (**I understand the risks and agree** →
   **Continue**).
2. On the **Browse** tab, search for **Bambu Lab** and open it.
3. Select **Install**, check the version, and select **Install** again.
4. Continue with [Configuration](#configuration). If Home Assistant asks for
   a restart, restart first.

Already installed ha-bambulab through HACS? You don't need to do anything.
Home Assistant moved it to the Marketplace when you updated to 2026.11, and
it keeps receiving updates.

<details>
<summary>HACS (Home Assistant 2026.10 and older)</summary>

ha-bambulab is in the default HACS store. Click the button, or search for
**Bambu Lab** in HACS, select **Download**, then restart Home Assistant.

</details>

### Manual

1. Download `bambu_lab.zip` from the [latest release](https://github.com/greghesp/ha-bambulab/releases).
2. Extract it into `config/custom_components/bambu_lab/`.
3. Restart Home Assistant.

A manual install doesn't get update notifications.

Requires Home Assistant 2026.6.0 or later. The integration supports the
Home Assistant releases of the last six months, so this minimum moves up over
time.
<!-- ha-marketplace:exclude-end -->

### Updating

New versions appear under **Settings → Updates**. After updating, restart
Home Assistant (the Marketplace raises a repair with a restart button).

### Removing

In the Marketplace, open **Bambu Lab**, then ⋮ → **Uninstall**. While the
integration is still set up, select **Delete and uninstall** to remove its
entries, devices and entities as well. On HACS (2026.10 and older), open
**Bambu Lab** in HACS, then ⋮ → **Remove**.

---

## Configuration

1. **Settings → Devices & Services → Add Integration**
2. Search for **Bambu Lab**
3. Pick a connection type and follow the wizard.

Printers on your network are also discovered automatically (SSDP).

### Bambu Cloud
Enter your Bambu Lab account e-mail and password (and the 2FA code if
asked; if your authenticator code is refused, a code is sent by e-mail or
SMS instead). Pick the printer, then optionally add its **local IP** for a
direct connection.

### LAN Mode
You need, from the printer:

| Field | Where to find it |
|---|---|
| Serial number | Printer settings, or Bambu Studio. Looks like `a1b2c3d4e5f6a1b2`, not the `3DP-000-000` name |
| IP address | Network settings |
| Access code | Network / LAN settings |

Some entities need an extra printer setting:
- **Camera on P2/P3/X1/X2/H2/H3**: enable *LAN Only Liveview* (LAN mode itself is not required).
- **Cover image, print weight and bed type on newer firmware** (e.g. H2D, H2S, P2S): enable
  *Store Sent Files on External Storage* and insert a USB drive / SD card.

### Signed up with Google, Apple or Facebook?
Enter the e-mail of your Bambu account, leave the password blank, and enter
the verification code Bambu e-mails you.

Your Google, Apple or Facebook password won't work. To use a password instead,
set one in the Bambu Handy app: tap the person icon →
**Account Security → Change Password**.

---

## Bambu Lab firmware and authorization

Starting with X1C 01.08.05.00, P1 01.08.02.00 and A1 01.05.00.00, Bambu Lab
firmware restricts third-party control.

| | Cloud connected | LAN Mode + Developer LAN Mode |
|---|---|---|
| Reading sensors | ✅ | ✅ |
| Controls (temperatures, pause, axis moves, …) | ❌ only the chamber light | ✅ |
| Bambu Handy / remote monitoring | ✅ | ❌ |

If you rely on Home Assistant controls and want to stay cloud connected,
**don't update** to these firmware versions. Otherwise put the printer in
LAN Mode and enable
[Developer LAN Mode](https://wiki.bambulab.com/en/knowledge-sharing/enable-lan-mode).
More detail in the [overview](https://docs.page/greghesp/ha-bambulab).

---

## Automations

The printer device offers **device triggers**, so common automations are
point-and-click: *Print started*, *Print finished*, *Print canceled*,
*Print failed*, *Printer error detected* (HMS), *Print error detected*, the
matching *error cleared* triggers, *Print layer changed*, *Active tray changed*,
*SD card missing* and *Timelapse downloaded*.

<img src="docs/images/AddDeviceTriggerAutomation5.png" alt="Bambu Lab device triggers in the automation editor" width="420">

Behind them is one event, `bambu_lab_event`. Its data carries the
`device_id`, the printer `name` and the trigger `type`, plus `code`, `error`
and `url` (wiki link) for errors, `layer` and `total_layers` for layer
changes, and `ams_index`, `tray_index`, `previous_ams_index`,
`previous_tray_index` and `filament` for tray changes. `event_timelapse_downloaded` fires once the
timelapse of a finished print is in the local cache (FTP access and a timelapse
cache count above 0 are required) and carries the video's local `path` and,
when it is under `www`, its `/local/` `url`.

The examples below are single automations. To use one, create a new automation,
open the ⋮ menu, pick **Edit in YAML** and paste it in. To put one in
`automations.yaml` instead, add `- ` before `alias` and indent the other lines
by two spaces.

Example: notify with the HMS error text.

```yaml
alias: "Bambu printer error"
triggers:
  - trigger: event
    event_type: bambu_lab_event
    event_data:
      type: event_printer_error
actions:
  - action: notify.notify
    data:
      title: "Printer error on {{ trigger.event.data.name }}"
      message: "{{ trigger.event.data.code }}: {{ trigger.event.data.error }}"
```

Example: notify when a print finishes.

```yaml
alias: "Bambu print finished"
triggers:
  - trigger: event
    event_type: bambu_lab_event
    event_data:
      type: event_print_finished
actions:
  - action: notify.notify
    data:
      message: "{{ trigger.event.data.name }} has finished printing."
```

Example: send the timelapse with Telegram. Telegram reads the file from disk,
so the cache folder must be listed in `homeassistant: allowlist_external_dirs`.
It is `ha-bambulab` inside Home Assistant's media folder (`/media/ha-bambulab`
on Home Assistant OS). In a Docker install where the media folder is not a
mounted volume, it is `/config/media/ha-bambulab` instead, and a repair issue
explains how to mount the media folder.

```yaml
alias: "Bambu timelapse to Telegram"
triggers:
  - trigger: event
    event_type: bambu_lab_event
    event_data:
      type: event_timelapse_downloaded
actions:
  - action: telegram_bot.send_video
    data:
      file: "{{ trigger.event.data.path }}"
      caption: "Timelapse from {{ trigger.event.data.name }}"
```

More in [Device Triggers](https://docs.page/greghesp/ha-bambulab/device-triggers).

---

## Actions

| Action | What it does |
|---|---|
| `bambu_lab.send_command` | Send any G-code |
| `bambu_lab.print_project_file` | Print a sliced 3MF from the SD card |
| `bambu_lab.skip_objects` | Skip objects on the plate mid-print |
| `bambu_lab.move_axis` | Move X, Y or Z, or home |
| `bambu_lab.extrude_retract` | Extrude or retract filament |
| `bambu_lab.load_filament` / `unload_filament` | Load from an AMS tray or the external spool / unload |
| `bambu_lab.retry_load_filament` / `done_load_filament` | Continue an external-spool load |
| `bambu_lab.set_filament` | Set a tray's filament type, colour and temperatures |
| `bambu_lab.get_filament_data` | JSON with every known filament profile |
| `bambu_lab.read_rfid` | Re-read the RFID tag of a Bambu spool |
| `bambu_lab.start_filament_drying` / `stop_filament_drying` | AMS 2 Pro / AMS HT / AMS 3H drying |
| `bambu_lab.get_filament_inventory` | JSON with your Filament Manager spools |
| `bambu_lab.force_filament_sync` | Refresh the Filament Inventory now |
| `bambu_lab.delete_cached_file` | Delete one cached model or timelapse |
| `bambu_lab.clear_file_cache` | Empty a printer's cached models, cover images and timelapses |

Parameters and examples: [Actions](https://docs.page/greghesp/ha-bambulab/actions).

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| Controls do nothing, only the light works | Your firmware enforces Bambu authorization. See [above](#bambu-lab-firmware-and-authorization) |
| Can't sign in with a Google/Apple/Facebook account | Leave the password blank to log in with a code ([how](#signed-up-with-google-apple-or-facebook)) |
| No camera image | P1/A1: add the printer's IP. X1: enable *LAN Mode Liveview*. H2/H3/P2/X2: enable *LAN Only Liveview* |
| Cover image, print weight or bed type empty | Newer firmware: enable *Store Sent Files on External Storage* with a USB drive / SD card inserted |
| Cards missing from the card picker | Hard-refresh the browser (Ctrl+Shift+R). YAML dashboards: add the resource ([above](#yaml-mode-dashboards)) |
| Values look stale | Press the **Force Refresh** button on the printer device |

When reporting an issue, attach diagnostics: on the printer's device page,
choose **Download diagnostics**. Credentials are redacted.

<img src="docs/images/diagnostics.png" alt="Download diagnostics on the device page" width="300">

See [Issues](https://docs.page/greghesp/ha-bambulab/issues) for debug logging
and more.

---

## Contributing

Want to help? Read the [contributing guide](https://docs.page/greghesp/ha-bambulab/misc/contributing)
and open PRs against `main`.

If this integration is useful to you, you can
[buy Adrian a coffee](https://Ko-fi.com/adriangarside).

## License

This project is licensed under the [MIT License](LICENSE).
