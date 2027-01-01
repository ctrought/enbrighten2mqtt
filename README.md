# enbrighten2mqtt

Control Enbrighten Eternity and VIBE outdoor lights (landscape, sphere and eave)
from Home Assistant over your LAN, with no re-pairing. The Tuya cloud is used
only to fetch device keys and DIY scenes.

Modeled on [govee2mqtt](https://github.com/wez/govee2mqtt).

> [!NOTE]
> **Status:** verified on real hardware with Enbrighten Eternity Landscape
> Lights (`wagmuetuwhn4lgr7`, Tuya LAN protocol 3.5), Enbrighten VIBE Wi-Fi
> Sphere Lights (`jlekfjar9shla2q5`), and longer 36- and 72-bulb strands, run as
> a container or Home Assistant app. Other models are untested. See
> [Supported devices](#supported-devices).

## Features

- **Full light control:** on/off, brightness, RGB plus dedicated white, and white
  temperature (2200–6000K)
- **Effects:** all 24, with adjustable speed and direction
- **Scenes:** all 70 built-in presets, plus DIY and edited scenes from the app
- **Colour sequences:** 1–6 colours
- **Individual bulbs:** on/off for every bulb on the strand (12 on the standard kit;
  longer or cut strands get one switch per bulb the controller reports)
- **Extras:** auto-off timer and saved presets
- **Two-way state:** changes from the app or the physical button show up in Home
  Assistant

## Contents

- [Quick start](#quick-start)
- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Device keys](#device-keys)
- [Install](#install)
- [Configuration](#configuration)
- [Home Assistant entities](#home-assistant-entities)
- [Scenes](#scenes)
- [MQTT topics](#mqtt-topics)
- [Command line](#command-line)
- [Supported devices](#supported-devices)
- [Limitations](#limitations)
- [Troubleshooting](#troubleshooting)
- [Development](#development)
- [Security](#security)
- [AI disclosure](#ai-disclosure)
- [Legal](#legal)

## Quick start

You need an Enbrighten account with the lights already paired in the app, an MQTT
broker connected to Home Assistant, and a host on the same LAN as the lights (see
[Requirements](#requirements)).

```bash
docker run -d --name enbrighten2mqtt --restart unless-stopped --network host \
  -e ENBRIGHTEN_EMAIL=you@example.com \
  -e ENBRIGHTEN_PASSWORD='your-password' \
  -e MQTT_HOST=your-broker-host \
  -v /srv/enbrighten2mqtt:/data \
  ghcr.io/ctrought/enbrighten2mqtt:latest
```

The lights then appear in Home Assistant through MQTT discovery, under
**Settings > Devices & services > MQTT**. Podman, Compose and the Home Assistant
app are covered in [Install](#install).

## How it works

```text
Home Assistant <--MQTT--> enbrighten2mqtt <--Tuya LAN protocol--> your lights
                                 |
                                 +--HTTPS, at login only--> Tuya cloud
```

Each light needs a `localKey` to talk to it directly. The bridge logs in to your
Enbrighten account to read those keys, and to read any DIY scenes, then caches the
keys in `devices.json`.

Control commands never go through the cloud. Once the keys are cached, the bridge
keeps working if the internet or Tuya is down. It only needs to log in again when
you add or re-pair a light, or to pick up new DIY scenes. It does most of that by
itself, and you can [resync](#resyncing-with-the-app) at any time.

The bridge finds each light's IP on the LAN rather than storing it, and rescans
every 5 minutes. A light that gets a new IP from DHCP reconnects at the new
address. When two rescans in a row find a Tuya device it doesn't know, the bridge
logs in once to check whether it's a new light on your account, and adds it
without a restart. Devices that turn out not to be on your account, such as other
brands' Tuya plugs, aren't checked again for 30 days. They're listed in
`not_on_account.json`; delete it and restart to check them sooner.

The phone app keeps working, because the bridge uses the keys the cloud already
issued.

## Requirements

- Home Assistant with the **MQTT** integration and a broker, such as Mosquitto.
- An Enbrighten account with the lights already paired in the Enbrighten app. The
  bridge signs in with it to read the lights' keys (see [Device keys](#device-keys)).
  Lights paired in the Tuya or Smart Life app are on a different account, so the
  bridge can't see them until you pair them in the Enbrighten app.
- A host on the **same LAN segment** as the lights, running Docker or Podman with
  host networking, or Home Assistant OS or Supervised for the app. Discovery
  listens for the lights' UDP broadcasts (ports 6666 and 6667) and probes every
  network the host has an interface on, including VLAN interfaces. It doesn't cross
  routers: lights on a network the host isn't attached to need
  [their IP set](#setting-a-lights-ip).
- Internet access only while signing in: on first start, when a light is added or
  re-paired, and to import DIY scenes.

The published image is built for `amd64` and `arm64`.

## Device keys

Each light has a `localKey` that the Enbrighten app receives from the Tuya cloud
when the light is paired. The bridge signs in to your account with
`ENBRIGHTEN_EMAIL` and `ENBRIGHTEN_PASSWORD` (or the matching `config.yaml` keys or
app options), reads the keys and caches them in `devices.json`, written with mode
600. DIY and edited scenes are imported at the same time.

When it signs in at startup is controlled by `enbrighten.refresh`
(`DEVICES_REFRESH`, app option `device_refresh`):

| Value | Behaviour |
|---|---|
| `if_missing` (default) | Sign in only when there's no cached `devices.json`, or it has no lights in it |
| `always` | Sign in at every start, refreshing the keys and DIY scenes |
| `never` | Never sign in. Use `devices.json` or the `devices:` list in `config.yaml` as written |

If signing in fails and a cached `devices.json` exists, the bridge logs a warning
and uses the cache. With no cache it exits with
`auto-login failed and no cached devices to fall back on`. A restart policy
retries, so fix a wrong email or password rather than leaving it to retry.

If signing in works but the account has no lights, the bridge says so in the log and
keeps running. Pair the lights in the Enbrighten app, then
[resync](#resyncing-with-the-app) or restart.

With the account set, `refresh` not `never` and no `devices:` list in
`config.yaml`, the bridge also signs in while it runs:

- **When two LAN rescans in a row find an unknown Tuya device,** at most once
  an hour, to check whether it's a new light on your account. A device that
  isn't on it is left alone for 30 days (see [How it works](#how-it-works)).
- **When a light keeps rejecting its key,** in the same hourly check, in case it was
  re-paired. If the account has no new key for it, it isn't checked again until
  the light has connected.
- **When you press Resync from Enbrighten app** (see
  [Resyncing with the app](#resyncing-with-the-app)).
- **When a light shows a scene it knows only by number,** such as a new DIY
  scene, to look up the scene's name. It tries a minute after the scene first
  appears, then 5 minutes, 15 minutes and an hour later while it's still unnamed:
  at most 4 sign-ins for each scene each time the bridge starts (see
  [Scenes](#scenes)).

The Enbrighten app can alert you when your account signs in on a new device. The
bridge signs in as **Home Assistant**, with the same device ID every time, so
that only its first sign-in appears as new. The ID is kept in `cloud_device_id`,
next to `devices.json`, and the `login` and `scenes import` commands use it too.

### Resyncing with the app

To have the bridge sign in and read everything again, press **Resync from Enbrighten
app** on the **Enbrighten2MQTT** device in Home Assistant. It adds new lights, picks up
changed keys and imports new and edited DIY scenes, without a restart. The log shows
the result. Lights you've removed from the account stay until you restart.

The button is there when the bridge can sign in by itself: the account is set,
`device_refresh` isn't `never`, and there's no `devices:` list in `config.yaml`.

You can also set `device_refresh` (`DEVICES_REFRESH`) to `always` and restart, then set
it back to `if_missing`.

Re-pairing a light in the app changes its key, so the light stops responding. The
bridge usually notices within about 15 minutes and fetches the new key, unless
`discovery_interval` is `0`. Resync to do it at once.

### Without storing your password

The password is only needed while there's no `devices.json`, and to pick up new
lights or DIY scenes later. If you'd rather not keep it in the container's
settings, fetch the keys once by hand. The email and password are prompted for and
never stored:

```bash
docker run --rm -it -v /srv/enbrighten2mqtt:/data \
  ghcr.io/ctrought/enbrighten2mqtt:latest login
```

With the [Podman quadlet](#podman-quadlet), use its named volume instead, as root
for a rootful install:

```bash
podman run --rm -it -v enbrighten2mqtt-data:/data \
  ghcr.io/ctrought/enbrighten2mqtt:latest login
```

That writes `devices.json` into the volume. Then run the bridge without
`ENBRIGHTEN_EMAIL` and `ENBRIGHTEN_PASSWORD`. It uses the cached keys and never
contacts the cloud. From a source checkout the command is just
`enbrighten2mqtt login`.

Without a stored password, new lights aren't added automatically. The log names
any unknown Tuya device it finds, and you run `login` again, then restart. DIY
scenes are imported the same way, with `scenes import`.

### Without the cloud

To skip the cloud entirely, list your devices and their keys under `devices:` in
`config.yaml` (see [`config.example.yaml`](config.example.yaml)). With that list
the bridge never signs in, even for new devices found on the LAN. Keys obtained
another way, such as with tinytuya's wizard, can go there too.

## Install

All options run the same image. Host networking is required, because LAN
discovery uses UDP broadcast. The `/data` volume keeps `devices.json` (the key
cache), `scenes.json`, `cloud_device_id` and an optional `config.yaml`.

### Docker

Use this for Home Assistant Container or Core, or any Docker host. Run the command
in [Quick start](#quick-start), or use Compose with
[`docker-compose.example.yml`](docker-compose.example.yml):

```bash
mkdir -p data
cp docker-compose.example.yml docker-compose.yml   # set the account and broker
docker compose up -d
```

Settings can also go in `data/config.yaml`. Copy
[`config.example.yaml`](config.example.yaml) and `chmod 600` it, since it can hold
the password.

### Podman (quadlet)

A systemd-managed container for Fedora, RHEL, Debian and other Podman hosts. This
is how the project is deployed day to day.

```bash
sudo install -d -m 700 /etc/enbrighten2mqtt
sudo install -m 600 quadlet/enbrighten2mqtt.env.example /etc/enbrighten2mqtt/enbrighten2mqtt.env
sudoedit /etc/enbrighten2mqtt/enbrighten2mqtt.env     # account and broker
sudo cp quadlet/enbrighten2mqtt.container /etc/containers/systemd/
sudo systemctl daemon-reload
sudo systemctl start enbrighten2mqtt
journalctl -u enbrighten2mqtt -f                      # "fetched N device(s)"
```

Values in the env file are used literally, so don't quote them. See
[`quadlet/enbrighten2mqtt.container`](quadlet/enbrighten2mqtt.container) for
rootless use and automatic updates.

To update by hand, run `sudo podman pull ghcr.io/ctrought/enbrighten2mqtt:latest`,
then `sudo systemctl restart enbrighten2mqtt`.

### Home Assistant app (add-on)

Use this for Home Assistant OS or Supervised. It runs the same image.

1. Check that your lights are paired in the **Enbrighten** app, not only in the Tuya or
   Smart Life app.
2. Go to **Settings > Apps > Install app**, then **⋮ > Repositories**, and add
   `https://github.com/ctrought/enbrighten2mqtt`.
3. Install **Enbrighten2MQTT**.
4. In **Configuration**, set `enbrighten_email` and `enbrighten_password`. Leave
   the `mqtt_*` options blank to use your existing MQTT broker app.
5. Start it.

### From source

```bash
pip install -e .
cp config.example.yaml config.yaml    # then set your broker and account
enbrighten2mqtt serve
```

## Configuration

Set options with environment variables or `config.yaml`. Environment variables
take priority. The Home Assistant app has the same settings as options.

| Environment variable | `config.yaml` | App option | Purpose |
|---|---|---|---|
| `ENBRIGHTEN_EMAIL` | `enbrighten.email` | `enbrighten_email` | Account email |
| `ENBRIGHTEN_PASSWORD` | `enbrighten.password` | `enbrighten_password` | Account password |
| `MQTT_HOST` | `mqtt.host` | `mqtt_host` | Broker host. Blank in the app means Home Assistant's broker |
| `MQTT_PORT` | `mqtt.port` | `mqtt_port` | Broker port (default `1883`) |
| `MQTT_USER` | `mqtt.username` | `mqtt_user` | Broker username |
| `MQTT_PASS` | `mqtt.password` | `mqtt_pass` | Broker password |
| `DEVICES_REFRESH` | `enbrighten.refresh` | `device_refresh` | When to log in: `if_missing` (default), `always` or `never` |
| `OEM_CREDS` | `enbrighten.oem_creds` | – | Path to the [app constants](#app-constants) |
| `DEVICES_FILE` | `enbrighten.devices_file` | – | Path to the key cache |
| `DISCOVERY_INTERVAL` | `discovery_interval` | `discovery_interval` | Seconds between LAN rescans (default `300`). `0` turns them off |
| `DEVICE_IPS` | `device_ips` | `device_ips` | Fixed IPs for lights discovery can't find. See [Setting a light's IP](#setting-a-lights-ip) |
| `LOG_LEVEL` | `log_level` | `log_level` | `INFO`, `DEBUG` and so on |

To skip the cloud entirely, see [Without the cloud](#without-the-cloud).

### Setting a light's IP

Set a light's IP if discovery can't find it: it's on another subnet, or it sleeps
through broadcasts but still answers directly. Give it a fixed address in your
router first, because the bridge won't look for it anywhere else.

Use the light's device ID, or its first 8 or more characters as shown in the logs:

- **App option:** add an entry such as `eb1a2b3c=192.0.2.10` to `device_ips`.
- **Environment variable:** `DEVICE_IPS=eb1a2b3c=192.0.2.10,eb4d5e6f=192.0.2.11`
- **`config.yaml`:**

  ```yaml
  device_ips:
    eb1a2b3c: 192.0.2.10
  ```

The bridge still signs in for the keys as usual. An entry it can't use is logged and
skipped. Restart after a change.

### App constants

`oem.json` holds the Enbrighten app's own Tuya API constants: app key, secret and
signing values. They're the same for every user and aren't your login. The
published image includes them, so you don't need to do anything.

If you build the image yourself, put your own `oem.json` in `secrets/`. The Home
Assistant app also accepts one in its config folder.

## Home Assistant entities

Each light gets these entities:

| Entity | Type | What it does |
|---|---|---|
| Light | `light` | On/off, brightness, RGBW, white temperature and a list of every effect and scene |
| Speed | `number` | Animation speed, 0–100% |
| Effect | `select` | The animation, such as `solid`, `twinkle`, `chase` or `flame` |
| Scene | `select` | Built-in, learned and DIY scenes, plus saved presets |
| Color 1–6 | `light` | One colour of the sequence each, with Home Assistant's colour picker. Turning one on adds it to the sequence, and turning it off removes it. Brightness dims that colour only |
| Colors | `text` | The whole sequence as text, comma-separated, as `#RRGGBB` or `#RRGGBBWW` |
| Bulb 1–*n* | `switch` | Turns one bulb on or off; one per bulb the controller reports (12 on the standard kit) |
| Auto-off timer | `number` | Minutes until the light turns off. `0` cancels it |
| Reverse effect direction | `switch` | Runs effects the other way |
| Preset name | `text` | The name to use for Save preset |
| Save preset | `button` | Saves what's showing now |
| Connectivity | `binary_sensor` | Whether the bridge can reach the light |

The bridge has its own device, **Enbrighten2MQTT**, with one entity:

| Entity | Type | What it does |
|---|---|---|
| Resync from Enbrighten app | `button` | Reads lights, keys and DIY scenes from your account again (see [Resyncing with the app](#resyncing-with-the-app)) |

### How effects and scenes interact

These work the same way as in the app:

| You do this | What happens |
|---|---|
| Choose an effect during a scene | The scene and its colours stay, and only the animation changes |
| Reselect the scene | Its default effect and speed come back |
| Set a colour | The light leaves the scene, and Scene shows as unknown |

To keep an effect you've chosen for a scene, use **Save preset**. Reselecting the
original scene will otherwise reset it.

Some settings have no visible effect, as in the app:

- Speed does nothing on `solid`, `blocking`, `drift`, `shimmer`, `clash` and `presto` (or on the `fireworks` and `wizard_welcome` scenes).
- Brightness does nothing on `lightning`, `wisp`, `clash` and `presto` (or on `fireworks`, `wizard_welcome` and `haunted_hall`).
- Every Day scenes only support `solid`.

## Scenes

The lights can't list their scenes, so the bridge gets them from four places:

| Source | Where it comes from | Keeping it up to date |
|---|---|---|
| **Built-in** | The 70 presets from the app's Celebration, Every Day, Game Day and Entertainment tabs | Included with the bridge |
| **DIY and edited** | The app's cloud storage, read when the bridge logs in | New DIY scenes are looked up automatically (see below). For edits, [resync](#resyncing-with-the-app) |
| **Learned** | Any unknown scene the light reports, saved with a name like `scene_2a` | Automatic. Takes the app's name once the bridge finds it, or [rename it](#mqtt-topics) yourself |
| **Saved presets** | Saved from Home Assistant with Save preset | Stored on the bridge only, so they don't appear in the app |

Imported scenes are recalled locally, so only the import uses the cloud.

When a light shows a scene the bridge knows only by number, such as a DIY scene
you've just made in the app, it appears as `scene_13` and the bridge looks up its
name in the app. The app saves a DIY scene only when you finish editing it, so the
first lookup waits a minute. Further lookups follow 5 minutes, 15 minutes and an
hour later while the scene stays unnamed. Each lookup signs in to the cloud, so
it happens only when the bridge may sign in by itself (see
[Device keys](#device-keys)). A scene you've renamed yourself isn't looked up. Once the app's name is imported it replaces the
`scene_13` entry, and automations that used `scene_13` need the new name.

Learned, imported and saved scenes are kept in `scenes.json`, next to
`devices.json`.

## MQTT topics

Topics live under `enbrighten2mqtt/<devId>/` (`mqtt.base_topic`, env
`MQTT_BASE_TOPIC`, is configurable). The Home Assistant entities use them through
discovery, so you rarely need them directly:

| Topic | Direction | Payload |
|---|---|---|
| `…/state` | published | JSON light state: `state`, `brightness`, `color` or `color_temp`, `effect` |
| `…/attributes` | published | JSON: speed, mode, bulb mask, the full colour list, timer and the raw `dp106` value |
| `…/color/<1-6>` | published | JSON state of one colour in the sequence |
| `…/availability` | published | `online` / `offline`, with `enbrighten2mqtt/bridge/availability` for the bridge |
| `…/set` | command | JSON light command, as Home Assistant sends it |
| `…/set/advanced` | command | JSON for automations (below) |
| `…/set/<option>` | command | Plain values for `speed`, `effect`, `scene`, `colors`, `timer`, `bulb/<n>`, `reverse` and the other helper entities |
| `enbrighten2mqtt/bridge/set/resync` | command | Any payload: [resyncs with the app](#resyncing-with-the-app) |

The attributes are also shown on the light entity.

For automations, send JSON to `enbrighten2mqtt/<devId>/set/advanced`:

| Purpose | Payload |
|---|---|
| Set colours and speed | `{"colors":[{"r":255},{"g":255},{"b":255}],"speed":300}` |
| Set bulbs on or off | `{"mask":"110011001100"}` |
| Select a scene | `{"scene":"rainbow"}` |
| Turn off after 10 minutes | `{"countdown":600}` |
| Rename a scene | `{"rename_scene":{"from":"scene_2a","to":"Porch party"}}` |
| Delete a learned scene, imported scene or preset | `{"delete_scene":"Porch party"}` |

## Command line

`serve` logs in by itself when it needs to. The other commands are mostly for setup
and troubleshooting.

| Command | What it does |
|---|---|
| `enbrighten2mqtt serve` | Runs the MQTT bridge. This is what the container does |
| `enbrighten2mqtt login` | Fetches device keys into `devices.json`. Prompts for the password, and for the email unless `ENBRIGHTEN_EMAIL` is set. Stores neither |
| `enbrighten2mqtt list` | Shows cached devices |
| `enbrighten2mqtt discover` | Finds lights on the LAN and shows their IPs |
| `enbrighten2mqtt probe --ip <ip> --device-id <id> --local-key <key>` | Tests a connection to one light |
| `enbrighten2mqtt scenes list` | Shows every scene and effect the bridge knows |
| `enbrighten2mqtt scenes import` | Fetches DIY and edited scenes from the cloud |
| `enbrighten2mqtt scenes capture` | Names scenes as you select them in the app |

In a container, prefix them with `docker exec -it enbrighten2mqtt` (or
`podman exec -it enbrighten2mqtt`). Restart the bridge after `login` or
`scenes import` so it picks up the new keys or scenes.

## Supported devices

Tested on real hardware:

| Model | Product ID | Notes |
|---|---|---|
| Enbrighten Eternity Landscape Lights | `wagmuetuwhn4lgr7` | Tuya LAN protocol 3.5; 12-bulb standard kit (extended and cut strands supported) |
| Enbrighten VIBE Wi-Fi Sphere Lights (57 ft, 12 lights) | `jlekfjar9shla2q5` | Same `dp106` protocol; confirmed on the Home Assistant app ([#4](https://github.com/ctrought/enbrighten2mqtt/issues/4)) |

Longer Eternity kits (36- and 72-bulb strands) are also confirmed working with
variable bulb counts ([#3](https://github.com/ctrought/enbrighten2mqtt/pull/3));
their product IDs haven't been recorded yet.

Other Enbrighten Eternity / VIBE models that use the same `dp106` protocol may
work out of the box, and other lights may partly work:

- **Works with any device on your account:** login, key retrieval, LAN discovery,
  protocol version detection and the MQTT plumbing.
- **Specific to the `dp106` models:** how the light's state is encoded. These
  lights pack nearly everything into one value (`dp106`). Other Tuya lights use
  different datapoints, so colours and effects won't map correctly without their
  own codec. Basic on/off may work, but it's unverified.

The bridge currently treats every device on your account as a `dp106` light. If
you've tested another model — or want to add support for one with a different
protocol — see [Adding support for a new device](docs/adding-devices.md).

## Limitations

- **Per-bulb colour isn't possible.** The protocol has per-bulb on/off and a
  sequence of 1–6 colours, and the app offers nothing finer.
- **Schedules aren't exposed.** They're Tuya cloud timers rather than device
  settings. Use Home Assistant automations instead.
- **DIY scenes can't be created in the app from Home Assistant.** Saved presets are
  the equivalent, but stay on the bridge.
- **White temperature is approximate** between the app's six presets.
- **App updates could break login.** Login follows the app's current API signing
  (Thing SDK 6.11.0). Control of lights with cached keys doesn't depend on this.

## Troubleshooting

| Problem | What to do |
|---|---|
| `auto-login failed and no cached devices to fall back on` | Check `ENBRIGHTEN_EMAIL` and `ENBRIGHTEN_PASSWORD`, and that the host can reach the internet, then restart |
| `auto-login skipped: OEM creds file … not found` | The image has no [app constants](#app-constants). Use the published image, or add `secrets/oem.json` to your own build |
| `this Enbrighten account has no lights` | The sign-in worked, but no lights are paired to that account. Pair them in the Enbrighten app (the Tuya and Smart Life apps use different accounts), then [resync](#resyncing-with-the-app) or restart |
| `no devices to serve` | Set the account, or provide `devices.json` or a `devices:` list. See [Device keys](#device-keys). On versions before 0.5.0 this also appears, with the right account, if the lights weren't paired at the first start: update, or set `device_refresh` (`DEVICES_REFRESH`) to `always` and restart |
| `missing secrets/oem.json` from `login` in a container | The image is older than 0.2.1. Pull the latest, or add `--creds /app/secrets/oem.json` |
| `found Tuya device … on the LAN; if it's a new light, …` | No password is stored, so new lights aren't added automatically. Run [`login`](#without-storing-your-password), then restart. Other brands' Tuya devices also show this once every 30 days |
| Lights stop responding after re-pairing | Re-pairing changes the key. [Resync](#resyncing-with-the-app), or set `device_refresh` (`DEVICES_REFRESH`) to `always` and restart. Without a stored password, run [`login`](#without-storing-your-password), then restart |
| No lights discovered | The bridge needs host networking and an interface on the lights' network. Otherwise, [set each light's IP](#setting-a-lights-ip) |
| A light with its IP set changed address | Pinned IPs are never replaced. The log warns when a rescan finds the light elsewhere. Update or remove its IP |
| New DIY scene shows as `scene_13` or similar | With the account set, the bridge looks up its name over the next hour (see [Scenes](#scenes)). Without it, run `enbrighten2mqtt scenes import`, then restart |
| Edited DIY scene is out of date | [Resync](#resyncing-with-the-app), or run `enbrighten2mqtt scenes import`, then restart |
| Light keeps going unavailable | See [below](#a-light-keeps-going-unavailable) |
| More detail needed | Set `LOG_LEVEL=DEBUG`. Debug output can include raw LAN protocol traffic, so review it before sharing |

### A light keeps going unavailable

The usual cause is weak Wi-Fi, especially outdoors. Other local connections can add to
it: a light accepts only a few at a time (three, on the one tested) and turns the rest
away, so remove your lights from LocalTuya, a second bridge or anything else that
connects to them directly.

The numbers in the log's `device … error` lines help narrow it down:

| In the log | Usually means |
|---|---|
| `901`, `902`, `905` or `not seen in a LAN scan` | The light didn't answer: weak Wi-Fi or no power |
| `914` now and then, followed by `online` | The connection broke while it was being set up, or the light had too many others |
| `914` every time, never `online` | The key is wrong, usually after re-pairing. [Resync](#resyncing-with-the-app) |

The log can't confirm that Wi-Fi is the cause, because the bridge doesn't get the
light's signal strength. To check, look the light up in your router or access point,
compare it with a light closer to the access point, and ping it while it's
unavailable.

## Development

```bash
make test     # unit tests
make ci       # tests, lint and a local image build
```

The Makefile uses Podman by default. Add `ENGINE=docker` to use Docker. It reads
the image owner from your git remote, or you can set `OWNER=you`.

To release:

1. Bump `version` in `pyproject.toml` and `ha-addon/config.yaml`.
2. Run `make login` and `make release` to test and push a multi-arch image tagged
   `X.Y.Z` and `latest`.
3. Run `make tag` to create the git tag `vX.Y.Z`, then push it.

| Path | Contents |
|---|---|
| `enbrighten2mqtt/cloud/` | Tuya mobile API client: login, device list, DIY scenes |
| `enbrighten2mqtt/local/` | LAN connection and broadcast discovery, using tinytuya |
| `enbrighten2mqtt/codec/eternity.py` | `dp106` encoding and decoding |
| `enbrighten2mqtt/controller.py` | Device control that preserves state |
| `enbrighten2mqtt/scenes.py` | Learned scenes, DIY import and saved presets |
| `enbrighten2mqtt/mqtt/bridge.py` | MQTT, Home Assistant discovery and automatic login |
| `enbrighten2mqtt/profiles/` | Datapoint reference for each product |
| `docs/adding-devices.md` | How to add support for a new device |
| `quadlet/`, `docker-compose.example.yml`, `ha-addon/` | Deployment examples and the Home Assistant app manifest |
| `tests/` | Unit tests (`pytest`) |

Protocol details are in [`PROTOCOL.md`](PROTOCOL.md).

## Security

- Prefer environment variables, an env file (mode 600) or app options for your
  password. `config.yaml` is gitignored, but it's still a plain text file. The
  password can be removed after the first fetch, or never stored at all (see
  [Without storing your password](#without-storing-your-password)).
- `devices.json` holds your device keys, so anyone who can read it can control
  your lights. It's written with mode 600; keep it that way. `secrets/`,
  `devices.json`, `scenes.json`, `config.yaml` and `.passwd` are all gitignored.
- The Tuya cloud is contacted only to sign in, read device keys and import DIY
  scenes. Session tokens aren't saved, and keys and passwords aren't published to
  MQTT.
- The bridge connects to the broker without TLS. Use broker authentication, and treat
  your broker as able to control your lights.

## AI disclosure

Built with substantial AI assistance (Claude Code). I directed the work and tested
it on my own Eternity Landscape Lights. Other models have been confirmed by
contributors (see [Supported devices](#supported-devices)).

## Legal

This is an independent project. It isn't affiliated with, endorsed by or supported
by Jasco, Enbrighten or Tuya. Product names and trademarks belong to their owners
and are used only to identify compatible devices.

It's meant for controlling your own devices with your own account. You're
responsible for following the terms that apply to your account and devices.

Licensed under the [Apache License 2.0](LICENSE), and provided without warranty.
