"""MQTT bridge: Home Assistant <-> Enbrighten Eternity (LAN).

paho-mqtt (its own network thread) plus one worker thread per device (tinytuya
is synchronous, so each device owns a thread that does all its LAN I/O and
drains a command queue). Device state changes are published back to MQTT.

HA entities per device, via MQTT discovery:
  - light: on/off, brightness, rgbw colour, white temperature, effect_list =
    effects + scenes + saved looks
  - number: Speed (%), Auto-off timer (minutes)
  - select: Effect, Scene
  - switch: Bulb 1-12, Reverse effect direction
  - light: Color 1-6, one per colour in the sequence, so each gets HA's
    colour picker (off = not in the sequence)
  - text: Colors (1-6 colour sequence), Preset name
  - button: Save preset
  - binary_sensor: Connectivity
JSON command topic `.../set/advanced` remains for automations.

The bridge itself is a HA device too, with a button that resyncs with the account.

A background thread rescans the LAN every `discovery_interval` seconds, so a
light that moved to a new IP is reconnected promptly, and a light newly added to
the account or re-paired is picked up (with one login to fetch its key) without
a restart.
"""

from __future__ import annotations

import json
import logging
import math
import queue
import signal
import threading
import time
from importlib import metadata
from pathlib import Path

import paho.mqtt.client as mqtt

from ..config import Config, DeviceConfig, devices_from_json, pin_device_ip
from ..codec import eternity as codec
from ..codec.eternity import Color
from ..controller import Controller
from ..local.device import ERR_KEY, DeviceInfo
from ..local.discovery import discover, find_device_ip
from ..scenes import SceneStore, custom_modes

log = logging.getLogger("enbrighten2mqtt.bridge")

MODEL_NAMES = {
    "wagmuetuwhn4lgr7": "Eternity Landscape Lights",
    "jlekfjar9shla2q5": "VIBE Sphere Lights",
}

_HEX_COLOR = "#[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?"
COLORS_PATTERN = rf"^{_HEX_COLOR}(?:, *{_HEX_COLOR}){{0,5}}$"

MIRED_MIN = round(1_000_000 / codec.KELVIN_MAX)
MIRED_MAX = round(1_000_000 / codec.KELVIN_MIN)

MAX_COLORS = 6

# How often unknown Tuya devices on the LAN, or lights rejecting their key, may
# prompt an account login, and how long a device found not to be on the account
# is left alone.
CLOUD_RECHECK = 3600
NOT_OURS_TTL = 30 * 24 * 3600

# Key errors since a light last connected that suggest it was re-paired, which
# changes its key. A poor link causes them with the right key too: one light
# logged up to 7 before reconnecting.
KEY_ERRORS = 10

# Waits before each lookup of a scene the light shows by id only, such as a new
# DIY scene. The app saves one to the cloud only when you finish editing it, so
# the first lookup waits a minute and later ones back off.
SCENE_LOOKUPS = (60, 300, 900, 3600)


def format_colors(colors: list[Color]) -> str:
    """Colour list as `#RRGGBB`, with a trailing `WW` when white is in use."""
    return ",".join(
        f"#{c.r:02x}{c.g:02x}{c.b:02x}" + (f"{c.w:02x}" if c.w else "")
        for c in colors[:6])


def parse_colors(text: str) -> list[Color]:
    out = []
    for item in text.split(","):
        h = item.strip().lstrip("#")
        if len(h) not in (6, 8):
            raise ValueError(f"bad colour: {item!r}")
        out.append(Color(r=int(h[0:2], 16), g=int(h[2:4], 16), b=int(h[4:6], 16),
                         w=int(h[6:8], 16) if len(h) == 8 else 0))
    if not 1 <= len(out) <= 6:
        raise ValueError("need 1 to 6 colours")
    return out


def _level(c: Color) -> int:
    return max(c.r, c.g, c.b, c.w)


def _scaled(c: Color, level: int) -> Color:
    """The same colour with its brightest channel at `level` (0-255)."""
    m = _level(c)
    if not m:
        return Color(w=level)
    return Color(*(round(x * level / m) for x in (c.r, c.g, c.b, c.w)))


def slot_state(colors: list[Color], n: int) -> dict:
    """Light state for colour `n` of the sequence; off when there isn't one.

    HA's colour picker gives a hue at full value plus a separate brightness, so
    a dim colour is reported as its full-value hue and its level as brightness.
    """
    if n > len(colors):
        return {"state": "OFF"}
    c = colors[n - 1]
    full = _scaled(c, 255)
    return {"state": "ON", "color_mode": "rgbw", "brightness": _level(c),
            "color": {"r": full.r, "g": full.g, "b": full.b, "w": full.w}}


def apply_slot(colors: list[Color], n: int, p: dict) -> list[Color]:
    """The colour list after an HA command for colour `n`.

    Off removes the colour; on sets it, padding any gap before it with the same
    colour so it lands at position `n`.
    """
    if not 1 <= n <= MAX_COLORS:
        raise ValueError(f"no colour {n}")
    cols = list(colors)
    i = n - 1
    if str(p.get("state", "ON")).upper() == "OFF":
        if i >= len(cols):
            return cols
        if len(cols) == 1:
            raise ValueError("the sequence needs at least one colour")
        del cols[i]
        return cols
    base = cols[i] if i < len(cols) else (cols[-1] if cols else Color(w=255))
    hue = base
    if isinstance(p.get("color"), dict):
        col = p["color"]
        hue = Color(int(col.get("r", 0)), int(col.get("g", 0)),
                    int(col.get("b", 0)), int(col.get("w", 0)))
    level = int(p["brightness"]) if "brightness" in p else (_level(base) or 255)
    new = _scaled(hue, max(1, min(255, level)))
    cols[i:i + 1] = [new]
    while len(cols) < n:
        cols.insert(len(cols) - 1, new)
    return cols


class DeviceWorker(threading.Thread):
    """Owns one device's LAN connection and command queue."""

    def __init__(self, dcfg: DeviceConfig, publish_state, publish_online,
                 scenes: SceneStore | None = None, *, last_ip: str = "",
                 on_address=None):
        super().__init__(daemon=True, name=f"dev-{dcfg.dev_id[:8]}")
        self.dcfg = dcfg
        self.publish_state = publish_state
        self.publish_online = publish_online
        self.cmds: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._wake = threading.Event()
        info = DeviceInfo(dcfg.dev_id, dcfg.ip, dcfg.local_key, dcfg.version)
        self.ctrl = Controller(info, on_state=self._state_changed, scenes=scenes)
        # An IP pinned in config is kept across failures; a discovered one is
        # dropped on failure so we re-discover (device IPs can change on DHCP).
        self._ip_from_config = bool(dcfg.ip)
        # The last address the device answered at, tried again when it isn't
        # seen in a LAN scan: some lights go quiet on UDP broadcast for hours
        # while still answering on TCP. Kept across restarts via on_address.
        self._last_ip = dcfg.ip or last_ip
        self.on_address = on_address    # callback(dev_id, ip) on a new address
        self.online = False
        self.preset_name = ""
        self.key_errors = 0         # since it last connected
        self.key_checked = False    # the account has the same key, or can't be asked

    def submit(self, fn):
        self.cmds.put(fn)

    def stop(self):
        self._stop.set()
        self._wake.set()

    def wake(self):
        """Cut short a reconnect wait, e.g. after a rescan found the device."""
        self._wake.set()

    @property
    def key_rejected(self) -> bool:
        """The light seems to have a new key that hasn't been looked for yet."""
        return self.key_errors >= KEY_ERRORS and not self.key_checked

    def set_key(self, key: str):
        """Use a new key from the next connection on."""
        self.dcfg.local_key = self.ctrl.info.local_key = key
        self.key_errors, self.key_checked = 0, False
        self.wake()

    @property
    def pinned_ip(self) -> str:
        return self.dcfg.ip if self._ip_from_config else ""

    def _sleep(self, secs: float) -> bool:
        """Wait up to `secs` or until woken; True if the worker should stop."""
        self._wake.wait(secs)
        self._wake.clear()
        return self._stop.is_set()

    def _state_changed(self, state):
        self.publish_state(self.dcfg, state)

    def _set_online(self, online: bool):
        self.online = online
        self.publish_online(self.dcfg, online)

    def _ensure_ip(self) -> bool:
        """Make sure we have a LAN IP, discovering one by broadcast if not."""
        if self.ctrl.info.ip:
            return True
        ip, ver = find_device_ip(self.dcfg.dev_id)
        if not ip and self._last_ip:
            log.info("device %s not seen in a LAN scan; trying its last "
                     "address %s", self.dcfg.dev_id[:8], self._last_ip)
            self.ctrl.info.ip = self._last_ip
            return True
        if not ip:
            log.warning("device %s not found on LAN (UDP broadcast); is the "
                        "bridge on the same network? If so, or if it can reach "
                        "the light another way, set the light's IP in device_ips",
                        self.dcfg.dev_id[:8])
            return False
        self.ctrl.info.ip = ip
        if ver and not self.ctrl.info.version:
            self.ctrl.info.version = ver
        log.info("discovered %s at %s (proto %s)", self.dcfg.dev_id[:8], ip, ver)
        return True

    def _run_command(self, fn):
        try:
            fn()
        except ValueError as e:     # a bad command, not a bad connection
            log.warning("rejected command for %s: %s", self.dcfg.dev_id[:8], e)

    def run(self):
        backoff = 1.0
        while not self._stop.is_set():
            try:
                if not self._ensure_ip():
                    if self._sleep(min(backoff * 5, 60)):
                        break
                    backoff = min(backoff * 2, 60)
                    continue
                self.ctrl.connect()
                if self.ctrl.info.ip != self._last_ip and self.on_address:
                    self.on_address(self.dcfg.dev_id, self.ctrl.info.ip)
                self._last_ip = self.ctrl.info.ip
                self._set_online(True)
                self.key_errors, self.key_checked = 0, False
                backoff = 1.0
                self._state_changed(self.ctrl.state)
                log.info("device %s online (proto %s)",
                         self.dcfg.dev_id[:8], self.ctrl.info.version)
                last_refresh = time.time()
                while not self._stop.is_set():
                    # drain queued commands
                    try:
                        while True:
                            self._run_command(self.cmds.get_nowait())
                    except queue.Empty:
                        pass
                    # pump pushes and periodically refresh
                    self.ctrl.pump()
                    if time.time() - last_refresh > 30:
                        self.ctrl.refresh()
                        last_refresh = time.time()
                    time.sleep(0.02)
            except Exception as e:  # noqa: BLE001
                self._set_online(False)
                if getattr(e, "code", None) == ERR_KEY:
                    self.key_errors += 1
                if not self._ip_from_config:
                    self.ctrl.info.ip = ""  # re-discover on the next attempt
                log.warning("device %s error: %s; reconnect in %.0fs",
                            self.dcfg.dev_id[:8], e, backoff)
                if self._sleep(backoff):
                    break
                backoff = min(backoff * 2, 60)


class Bridge:
    def __init__(self, cfg: Config, *, auto_add: bool = True):
        self.cfg = cfg
        # False when devices are listed in config: serve those and no others.
        self.auto_add = auto_add
        self.workers: dict[str, DeviceWorker] = {}
        # Bulb switches announced per device, so a strand that turns out longer
        # or shorter than first announced gets its switches re-announced.
        self._bulb_counts: dict[str, int] = {}
        self.scenes = SceneStore(
            scenes_path(cfg.enbrighten.devices_file),
            on_change=self._scenes_changed)
        self.client = mqtt.Client(client_id="enbrighten2mqtt")
        if cfg.mqtt.username:
            self.client.username_pw_set(cfg.mqtt.username, cfg.mqtt.password)
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        base = cfg.mqtt.base_topic
        self.client.will_set(f"{base}/bridge/availability", "offline", retain=True)
        self._stopping = threading.Event()
        self._last_cloud_check = 0.0
        self._unknown_seen: set[str] = set()    # by the last rescan
        self._sync_lock = threading.Lock()      # held while syncing the account
        self._lookup_lock = threading.Lock()
        self._looking_up = False
        # Unnamed scene -> (lookups done, when the next one is due).
        self._scene_lookups: dict[str, tuple[int, float]] = {}
        self._not_ours_path = Path(cfg.enbrighten.devices_file).with_name(
            "not_on_account.json")
        self._not_ours: dict[str, float] = self._load_not_ours()
        self._addr_path = Path(cfg.enbrighten.devices_file).with_name(
            "last_addresses.json")
        self._addr_lock = threading.Lock()
        self._addrs: dict[str, str] = self._load_addresses()

    # -- topics -------------------------------------------------------------

    def _t(self, dev_id, leaf):
        return f"{self.cfg.mqtt.base_topic}/{dev_id}/{leaf}"

    # -- MQTT callbacks -----------------------------------------------------

    def _on_connect(self, client, userdata, flags, rc):
        log.info("connected to MQTT (rc=%s)", rc)
        client.publish(f"{self.cfg.mqtt.base_topic}/bridge/availability",
                       "online", retain=True)
        client.subscribe(f"{self.cfg.mqtt.discovery_prefix}/status")
        client.subscribe(self._t("bridge", "set/resync"))
        self._publish_bridge_discovery()
        for d in self.cfg.devices:
            self._publish_discovery(d)
            client.subscribe(self._t(d.dev_id, "set/#"))    # also matches `set`

    def _on_message(self, client, userdata, msg):
        try:
            self._route(msg.topic, msg.payload.decode())
        except Exception as e:  # noqa: BLE001
            log.warning("bad command on %s: %s", msg.topic, e)

    def _route(self, topic: str, payload: str):
        if topic == f"{self.cfg.mqtt.discovery_prefix}/status":
            if payload == "online":     # HA restarted: announce ourselves again
                self._republish_all()
            return
        if topic == self._t("bridge", "set/resync"):
            # Signing in takes seconds, so not on the MQTT thread.
            threading.Thread(target=self._resync, daemon=True, name="resync").start()
            return
        # <base_topic>/<dev_id>/set[/<leaf>]; the base topic may have levels
        dev_id, _, leaf = topic[len(self.cfg.mqtt.base_topic) + 1:].partition("/")
        worker = self.workers.get(dev_id)
        if not worker:
            return
        if leaf == "set":
            self._handle_light(worker, json.loads(payload or "{}"))
        elif leaf == "set/advanced":
            self._handle_advanced(worker, json.loads(payload or "{}"))
        else:
            self._handle_entity(worker, leaf.removeprefix("set/"), payload)

    # -- command handling ---------------------------------------------------

    def _handle_light(self, worker: DeviceWorker, p: dict):
        kw = {}
        if "state" in p:
            kw["power"] = str(p["state"]).upper() == "ON"
        if "brightness" in p:  # HA 0-255
            kw["brightness"] = codec.ha_to_dev_brightness(int(p["brightness"]))
        if isinstance(p.get("color"), dict):
            col = p["color"]
            kw["colors"] = [Color(int(col.get("r", 0)), int(col.get("g", 0)),
                                  int(col.get("b", 0)), int(col.get("w", 0)))]
        if "color_temp" in p:  # HA mireds
            kw["kelvin"] = round(1_000_000 / int(p["color_temp"]))
        if "effect" in p:
            kw["effect"] = str(p["effect"]).removeprefix("scene:")
        worker.submit(lambda: worker.ctrl.apply(**kw))

    def _handle_advanced(self, worker: DeviceWorker, p: dict):
        c = worker.ctrl
        kw = {}
        if "speed" in p:
            kw["speed"] = int(p["speed"])
        if "mask" in p:  # list of 12 bools or "101010..." string
            m = p["mask"]
            kw["mask"] = [ch == "1" for ch in m] if isinstance(m, str) else [bool(x) for x in m]
        if "colors" in p:  # list of {r,g,b,w}
            kw["colors"] = [Color(int(x.get("r", 0)), int(x.get("g", 0)),
                                  int(x.get("b", 0)), int(x.get("w", 0))) for x in p["colors"]]
        if "scene" in p:
            kw["effect"] = str(p["scene"])
        if "countdown" in p:
            kw["countdown"] = int(p["countdown"])
        if kw:
            worker.submit(lambda: c.apply(**kw))
        if "rename_scene" in p:
            self.scenes.rename(p["rename_scene"]["from"], p["rename_scene"]["to"])
        if "delete_scene" in p:
            self.scenes.delete(p["delete_scene"])

    def _handle_entity(self, worker: DeviceWorker, leaf: str, payload: str):
        """Plain-payload command topics behind the helper entities."""
        c = worker.ctrl
        if leaf == "speed":
            pct = float(payload)
            worker.submit(lambda: c.apply(speed=round(pct * 10)))
        elif leaf in ("effect", "scene"):
            worker.submit(lambda: c.apply(effect=payload))
        elif leaf == "colors":
            cols = parse_colors(payload)
            worker.submit(lambda: c.apply(colors=cols))
        elif leaf.startswith("color/"):
            n = int(leaf.removeprefix("color/"))
            p = json.loads(payload or "{}")
            apply_slot([], n, p)    # reject a bad slot now, not on the worker

            def set_slot():     # read the colours when it runs, not when queued
                c.apply(colors=apply_slot(c.state.light.colors, n, p))
            worker.submit(set_slot)
        elif leaf == "timer":
            minutes = float(payload)
            worker.submit(lambda: c.apply(countdown=round(minutes * 60)))
        elif leaf.startswith("bulb/"):
            n = int(leaf.removeprefix("bulb/"))
            if not 1 <= n <= len(c.state.mask):
                raise ValueError(f"no bulb {n}")
            on = payload == "ON"

            def set_bulb():     # read the mask when it runs, not when queued
                mask = list(c.state.mask)
                mask[n - 1] = on
                c.apply(mask=mask)
            worker.submit(set_bulb)
        elif leaf == "reverse":
            on = payload == "ON"
            worker.submit(lambda: c.apply(reverse=on))
        elif leaf == "preset_name":
            worker.preset_name = payload.strip()
        elif leaf == "save_preset":
            name = worker.preset_name or self._next_look_name()
            worker.submit(lambda: c.save_look(name))
        else:
            log.debug("unhandled command leaf %s", leaf)

    def _next_look_name(self) -> str:
        taken = set(self.scenes.scene_names())
        return next(f"Look {n}" for n in range(1, 1000) if f"Look {n}" not in taken)

    def _scenes_changed(self):
        """A scene or effect list changed: update HA's options and names."""
        if not self.client.is_connected():
            return
        for d in self.cfg.devices:
            self._publish_discovery(d)
        for w in list(self.workers.values()):
            if w.online:
                w.submit(w.ctrl.refresh)

    def _republish_all(self):
        self._publish_bridge_discovery()
        for d in list(self.cfg.devices):
            self._publish_discovery(d)
            w = self.workers.get(d.dev_id)
            if w and w.online:
                self._publish_state(d, w.ctrl.state)

    # -- state -> MQTT ------------------------------------------------------

    def _publish_online(self, dcfg: DeviceConfig, online: bool):
        self.client.publish(self._t(dcfg.dev_id, "availability"),
                            "online" if online else "offline", retain=True)

    def _publish_state(self, dcfg: DeviceConfig, state):
        announced = self._bulb_counts.get(dcfg.dev_id)
        if announced is not None and announced != len(state.mask) and state.mask:
            log.info("device %s has %d bulbs; updating its bulb switches",
                     dcfg.dev_id[:8], len(state.mask))
            self._publish_discovery(dcfg)
        ls = state.light
        first = (ls.colors or [Color(w=255)])[0]
        look = self.scenes.look_matching(state.raw)
        scene = look or (ls.scene if ls.mode == "scene" else None)
        if scene and not look and self.scenes.unnamed(scene):
            self._name_scene(scene)
        effect = self.scenes.effect_name(ls.scene_b1) if ls.mode == "scene" else ls.effect
        payload = {
            "state": "ON" if state.power else "OFF",
            "brightness": codec.dev_to_ha_brightness(ls.brightness),
            "color": {"r": first.r, "g": first.g, "b": first.b, "w": first.w},
            "color_mode": "rgbw",
            "effect": f"scene:{scene}" if scene else effect,
        }
        if state.kelvin:
            payload["color_mode"] = "color_temp"
            payload["color_temp"] = round(1_000_000 / state.kelvin)
            del payload["color"]
        self.client.publish(self._t(dcfg.dev_id, "state"), json.dumps(payload),
                            retain=True)
        self.client.publish(self._t(dcfg.dev_id, "attributes"), json.dumps({
            "speed": ls.speed, "speed_pct": round(ls.speed / 10), "mode": ls.mode,
            "mask": codec.encode_mask(state.mask),
            "bulbs": ["ON" if b else "OFF" for b in state.mask],
            "colors": [{"r": c.r, "g": c.g, "b": c.b, "w": c.w} for c in ls.colors],
            "colors_text": format_colors(ls.colors),
            # "None" is how an MQTT select reports that no option applies.
            "effect_select": effect or "None",
            "scene_select": scene or "None",
            "countdown": state.countdown,
            "timer_min": -(-state.countdown // 60),
            "reverse": "ON" if state.reverse else "OFF",
            "dp106": state.raw,
        }), retain=True)
        for n in range(1, MAX_COLORS + 1):
            self.client.publish(self._t(dcfg.dev_id, f"color/{n}"),
                                json.dumps(slot_state(ls.colors, n)), retain=True)

    # -- discovery ----------------------------------------------------------

    def _device_block(self, d: DeviceConfig) -> dict:
        block = {
            "identifiers": [f"enbrighten_{d.dev_id}"], "manufacturer": "Enbrighten",
            "model": MODEL_NAMES.get(d.product_id, d.product_id or "Eternity"),
            "name": " ".join(d.name.split()) or "Enbrighten Light",
        }
        if d.product_id:
            block["model_id"] = d.product_id
        if version := _version():
            block["sw_version"] = version
        return block

    def _discovery_payloads(self, d: DeviceConfig) -> dict[str, tuple[str, dict]]:
        """Every entity for a device: {object id suffix: (component, config)}."""
        attrs = self._t(d.dev_id, "attributes")
        bridge_avail = {"topic": f"{self.cfg.mqtt.base_topic}/bridge/availability"}
        scenes = self.scenes.scene_names()
        effects = self.scenes.effect_names()

        def cmd(leaf):
            return self._t(d.dev_id, f"set/{leaf}")

        entities: dict[str, tuple[str, dict]] = {
            "": ("light", {
                "name": None, "schema": "json",
                "state_topic": self._t(d.dev_id, "state"),
                "command_topic": self._t(d.dev_id, "set"),
                "json_attributes_topic": attrs,
                "brightness": True,
                "supported_color_modes": ["color_temp", "rgbw"],
                "min_mireds": MIRED_MIN, "max_mireds": MIRED_MAX,
                "effect": True,
                "effect_list": effects + [f"scene:{n}" for n in scenes],
            }),
            "speed": ("number", {
                "name": "Speed", "icon": "mdi:speedometer", "mode": "slider",
                "min": 0, "max": 100, "step": 1, "unit_of_measurement": "%",
                "state_topic": attrs, "value_template": "{{ value_json.speed_pct }}",
                "command_topic": cmd("speed"),
            }),
            "effect": ("select", {
                "name": "Effect", "icon": "mdi:auto-fix", "options": effects,
                "state_topic": attrs, "value_template": "{{ value_json.effect_select }}",
                "command_topic": cmd("effect"),
            }),
            "scene": ("select", {
                "name": "Scene", "icon": "mdi:palette", "options": scenes,
                "state_topic": attrs, "value_template": "{{ value_json.scene_select }}",
                "command_topic": cmd("scene"),
            }),
            "colors": ("text", {
                "name": "Colors", "icon": "mdi:palette-swatch",
                "pattern": COLORS_PATTERN, "min": 7, "max": 64,
                "state_topic": attrs, "value_template": "{{ value_json.colors_text }}",
                "command_topic": cmd("colors"),
            }),
            "timer": ("number", {
                "name": "Auto-off timer", "icon": "mdi:timer-outline", "mode": "box",
                "min": 0, "max": 1440, "step": 1, "unit_of_measurement": "min",
                "state_topic": attrs, "value_template": "{{ value_json.timer_min }}",
                "command_topic": cmd("timer"),
            }),
            "preset_name": ("text", {
                "name": "Preset name", "icon": "mdi:form-textbox",
                "entity_category": "config", "min": 0, "max": 64,
                # Retained, as the bridge keeps no copy across restarts.
                "command_topic": cmd("preset_name"), "retain": True,
            }),
            "save_preset": ("button", {
                "name": "Save preset", "icon": "mdi:content-save",
                "entity_category": "config",
                "command_topic": cmd("save_preset"),
            }),
            "reverse": ("switch", {
                "name": "Reverse effect direction", "icon": "mdi:swap-horizontal",
                "entity_category": "config",
                "state_topic": attrs, "value_template": "{{ value_json.reverse }}",
                "command_topic": cmd("reverse"),
            }),
        }
        for n in range(1, MAX_COLORS + 1):
            entities[f"color_{n}"] = ("light", {
                "name": f"Color {n}", "icon": "mdi:palette", "schema": "json",
                "state_topic": self._t(d.dev_id, f"color/{n}"),
                "command_topic": cmd(f"color/{n}"),
                "brightness": True, "supported_color_modes": ["rgbw"],
            })
        for n in range(1, self._bulb_count(d.dev_id) + 1):
            entities[f"bulb_{n}"] = ("switch", {
                "name": f"Bulb {n}", "icon": "mdi:lightbulb-outline",
                "state_topic": attrs,
                "value_template": f"{{{{ value_json.bulbs[{n - 1}] }}}}",
                "command_topic": cmd(f"bulb/{n}"),
            })

        device_avail = {"topic": self._t(d.dev_id, "availability")}
        out = {}
        for suffix, (component, conf) in entities.items():
            uid = f"enbrighten_{d.dev_id}" + (f"_{suffix}" if suffix else "")
            out[suffix] = (component, {
                **conf, "unique_id": uid, "device": self._device_block(d),
                "availability": [bridge_avail, device_avail],
                "availability_mode": "all",
            })
        # Connectivity reports the device being offline, so it can't itself go
        # unavailable with the device; it depends on the bridge alone.
        uid = f"enbrighten_{d.dev_id}_connectivity"
        out["connectivity"] = ("binary_sensor", {
            "name": "Connectivity", "unique_id": uid,
            "device_class": "connectivity", "entity_category": "diagnostic",
            "state_topic": self._t(d.dev_id, "availability"),
            "payload_on": "online", "payload_off": "offline",
            "availability": [bridge_avail], "device": self._device_block(d),
        })
        return out

    def _publish_bridge_discovery(self):
        """Announce the resync button, or remove it if there's no account to use."""
        conf = ""
        if self._can_sync():
            device = {"identifiers": ["enbrighten2mqtt_bridge"],
                      "manufacturer": "enbrighten2mqtt", "model": "Bridge",
                      "name": "Enbrighten2MQTT"}
            if version := _version():
                device["sw_version"] = version
            conf = json.dumps({
                "name": "Resync from Enbrighten app", "icon": "mdi:cloud-refresh",
                "unique_id": "enbrighten2mqtt_resync", "entity_category": "config",
                "command_topic": self._t("bridge", "set/resync"),
                "availability_topic": self._t("bridge", "availability"),
                "device": device})
        self.client.publish(
            f"{self.cfg.mqtt.discovery_prefix}/button/enbrighten2mqtt_resync/config",
            conf, retain=True)

    def _bulb_count(self, dev_id: str) -> int:
        """Bulbs on the strand, from the mask the light reports (dp104 has one
        character per bulb); the 12-bulb default until the light has reported."""
        w = self.workers.get(dev_id)
        mask = w.ctrl.state.mask if w else None
        return len(mask) if mask else codec.NUM_BULBS

    def _publish_discovery(self, d: DeviceConfig):
        for component, conf in self._discovery_payloads(d).values():
            self.client.publish(
                f"{self.cfg.mqtt.discovery_prefix}/{component}/{conf['unique_id']}/config",
                json.dumps(conf), retain=True)
        count = self._bulb_count(d.dev_id)
        for n in range(count + 1, self._bulb_counts.get(d.dev_id, 0) + 1):
            # An empty retained config removes the entity from Home Assistant.
            self.client.publish(
                f"{self.cfg.mqtt.discovery_prefix}/switch/enbrighten_{d.dev_id}_bulb_{n}/config",
                "", retain=True)
        self._bulb_counts[d.dev_id] = count
        worker = self.workers.get(d.dev_id)
        self._publish_online(d, bool(worker and worker.online))

    # -- run ----------------------------------------------------------------

    def _start_worker(self, d: DeviceConfig) -> DeviceWorker:
        if pin_device_ip(d, self.cfg.device_ips, [x.dev_id for x in self.cfg.devices]):
            log.info("device %s pinned to %s", d.dev_id[:8], d.ip)
        w = DeviceWorker(d, self._publish_state, self._publish_online, self.scenes,
                         last_ip=self._addrs.get(d.dev_id, ""),
                         on_address=self._save_address)
        self.workers[d.dev_id] = w
        w.start()
        return w

    def add_device(self, d: DeviceConfig):
        """Serve a device found after startup, announcing it to HA."""
        self.cfg.devices.append(d)
        self._start_worker(d)
        log.info("added new device %s (%s)", d.dev_id[:8], d.name.strip())
        if self.client.is_connected():
            self._publish_discovery(d)
            self.client.subscribe(self._t(d.dev_id, "set/#"))

    # -- LAN rescans --------------------------------------------------------

    def _rescan_loop(self):
        while not self._stopping.wait(self.cfg.discovery_interval):
            try:
                self.rescan()
            except Exception as e:  # noqa: BLE001
                log.warning("LAN rescan failed: %s", e)

    def rescan(self):
        """Scan the LAN: wake workers whose device is back, look for new ones."""
        seen = discover()
        log.debug("LAN rescan saw %d Tuya device(s)", len(seen))
        for dev_id, w in list(self.workers.items()):
            entry = seen.get(dev_id)
            if not entry or w.online:
                continue
            if w.pinned_ip and entry["ip"] != w.pinned_ip:
                log.warning("device %s is configured at %s but answers at %s; "
                            "update or remove its pinned IP",
                            dev_id[:8], w.pinned_ip, entry["ip"])
            w.wake()
        now = time.time()
        unknown = {i for i in seen if i not in self.workers
                   and now - self._not_ours.get(i, 0) > NOT_OURS_TTL}
        # A light being paired can answer on the LAN moments before the
        # account lists it, and one found not to be ours isn't checked again
        # for a month, so check only devices two scans in a row have seen.
        steady, self._unknown_seen = unknown & self._unknown_seen, unknown
        rejected = {i for i, w in list(self.workers.items()) if w.key_rejected}
        if steady or rejected:
            self._check_account(steady, rejected)

    # -- the Enbrighten account ---------------------------------------------

    def sync_account(self) -> bool:
        """Sign in once and bring the bridge in line with the account: new lights,
        changed keys and DIY scenes. False if a sync is already running.

        Lights no longer on the account are left alone.
        """
        if not self._sync_lock.acquire(blocking=False):
            return False
        try:
            _login_and_cache(self.cfg, self.scenes)
            for d in _cached_devices(self.cfg.enbrighten.devices_file):
                w = self.workers.get(d.dev_id)
                if not w:
                    self.add_device(d)
                elif d.local_key and d.local_key != w.dcfg.local_key:
                    log.info("device %s has a new key; reconnecting", d.dev_id[:8])
                    w.set_key(d.local_key)
            return True
        finally:
            self._sync_lock.release()

    def _resync(self):
        """The resync button."""
        if not self._can_sync():
            log.warning("can't resync: the Enbrighten account isn't set, or "
                        "device_refresh is never")
            return
        try:
            if self.sync_account():
                log.info("resync finished; serving %d light(s)", len(self.workers))
            else:
                log.info("already resyncing")
        except Exception as e:  # noqa: BLE001
            log.warning("couldn't resync with the Enbrighten account: %s", e)

    def _name_scene(self, name: str):
        """The light shows a scene known only by id: look its name up in the app.

        Like the check for new lights, never with a `devices:` list in config.
        """
        if not self._can_sync():
            return
        now = time.time()
        with self._lookup_lock:
            done, due = self._scene_lookups.setdefault(
                name, (0, now + SCENE_LOOKUPS[0]))
            if self._looking_up or now < due:
                return
            done += 1
            self._scene_lookups[name] = (done, now + SCENE_LOOKUPS[done]
                                         if done < len(SCENE_LOOKUPS) else math.inf)
            self._looking_up = True
        threading.Thread(target=self._lookup_scene_names, daemon=True,
                         name="scene-names").start()

    def _lookup_scene_names(self):
        try:
            log.info("looking up new scene names in the Enbrighten app")
            names = refresh_custom_scenes(self.cfg, self.scenes)
            log.info("imported %d DIY/edited scene(s) from the app", len(names))
        except Exception as e:  # noqa: BLE001
            log.warning("couldn't look up scene names in the app: %s", e)
        finally:
            with self._lookup_lock:
                self._looking_up = False

    def _can_login(self) -> bool:
        eb = self.cfg.enbrighten
        return bool(eb.email and eb.password and eb.refresh != "never"
                    and Path(eb.oem_creds).exists())

    def _can_sync(self) -> bool:
        """Never with a `devices:` list in config, which means no cloud at all."""
        return self.auto_add and self._can_login()

    def _check_account(self, unknown: set[str], rejected: set[str] = frozenset()):
        """Fetch keys, in case unknown devices on the LAN are new lights and lights
        rejecting their key have been re-paired."""
        if not self._can_sync():
            for i in sorted(rejected):
                log.warning("device %s keeps rejecting its key; if it was re-paired, "
                            "fetch the new one with `enbrighten2mqtt login` and "
                            "restart", i[:8])
                self.workers[i].key_checked = True
            for i in sorted(unknown):
                log.info("found Tuya device %s on the LAN; if it's a new light, "
                         "fetch its key with `enbrighten2mqtt login` and restart",
                         i[:8])
            self._mark_not_ours(unknown)
            return
        if time.time() - self._last_cloud_check < CLOUD_RECHECK:
            return
        self._last_cloud_check = time.time()
        if unknown:
            log.info("found %d unknown Tuya device(s) on the LAN; checking the "
                     "Enbrighten account for new lights", len(unknown))
        for i in sorted(rejected):
            log.info("device %s keeps rejecting its key; checking the Enbrighten "
                     "account in case it was re-paired", i[:8])
        try:
            if not self.sync_account():
                return
        except Exception as e:  # noqa: BLE001
            log.warning("couldn't check the Enbrighten account: %s", e)
            return
        for i in rejected:
            if self.workers[i].key_rejected:    # still, so its key hasn't changed
                self.workers[i].key_checked = True
                log.warning("the account has no new key for device %s, so its "
                            "connection is failing for another reason", i[:8])
        # With no lights yet, the user is still pairing them: a light seen here
        # before it's on the account mustn't be set aside for a month.
        if self.workers:
            self._mark_not_ours({i for i in unknown if i not in self.workers})

    def _load_not_ours(self) -> dict[str, float]:
        try:
            return {str(k): float(v) for k, v in
                    json.loads(self._not_ours_path.read_text()).items()}
        except (OSError, ValueError, AttributeError):
            return {}

    def _load_addresses(self) -> dict[str, str]:
        try:
            return {str(k): str(v) for k, v in
                    json.loads(self._addr_path.read_text()).items() if v}
        except (OSError, ValueError, AttributeError):
            return {}

    def _save_address(self, dev_id: str, ip: str):
        """Remember where a light answered, so a restart can reach it at once."""
        with self._addr_lock:
            self._addrs[dev_id] = ip
            try:
                self._addr_path.write_text(json.dumps(self._addrs, indent=2))
            except OSError as e:
                log.debug("couldn't save %s: %s", self._addr_path, e)

    def _mark_not_ours(self, ids):
        now = time.time()
        self._not_ours.update({i: now for i in ids})
        try:
            self._not_ours_path.write_text(json.dumps(self._not_ours, indent=2))
        except OSError as e:
            log.debug("couldn't save %s: %s", self._not_ours_path, e)

    # -- run ----------------------------------------------------------------

    def start(self):
        for d in list(self.cfg.devices):
            self._start_worker(d)
        for prefix in self.cfg.device_ips:
            if not any(i.startswith(prefix) for i in self.workers):
                log.warning("an IP is pinned for %s, but no known device has that "
                            "id. If it's a new light, run `enbrighten2mqtt login` or "
                            "set DEVICES_REFRESH=always, then restart", prefix)
        if self.cfg.discovery_interval > 0:
            threading.Thread(target=self._rescan_loop, daemon=True,
                             name="lan-rescan").start()
        self.client.connect(self.cfg.mqtt.host, self.cfg.mqtt.port, 60)
        self.client.loop_forever()

    def stop(self):
        if self._stopping.is_set():
            return
        log.info("stopping")
        self._stopping.set()
        for w in list(self.workers.values()):
            w.stop()
        # A clean disconnect doesn't send the will, so say we're going.
        self.client.publish(f"{self.cfg.mqtt.base_topic}/bridge/availability",
                            "offline", retain=True)
        self.client.disconnect()

    def stop_on_signals(self):
        """Stop on SIGTERM or SIGINT, as `podman stop` or Ctrl-C send.

        In a container the bridge is PID 1, which ignores SIGTERM unless it
        handles it, so without this a stop waits for the engine to kill it.
        Stopping takes MQTT client locks the interrupted thread may hold, so it
        runs on a thread of its own.
        """
        def handler(_signum, _frame):
            threading.Thread(target=self.stop, name="stop", daemon=True).start()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, handler)


def _version() -> str | None:
    try:
        return metadata.version("enbrighten2mqtt")
    except metadata.PackageNotFoundError:
        return None


def scenes_path(devices_file: str) -> str:
    return str(Path(devices_file).with_name("scenes.json"))


def _cloud_login(cfg: Config):
    from ..cloud.tuya_oem import TuyaOemApi, stable_device_id
    eb = cfg.enbrighten
    api = TuyaOemApi(json.loads(Path(eb.oem_creds).read_text()),
                     device_id=stable_device_id(eb.devices_file))
    api.login(eb.email, eb.password)
    return api


def refresh_custom_scenes(cfg: Config, store: SceneStore) -> list[str]:
    """Log in and import the app's DIY scenes, leaving devices.json alone."""
    api = _cloud_login(cfg)
    return import_custom_scenes(api, api.devices(),
                                scenes_path(cfg.enbrighten.devices_file), store)


def import_custom_scenes(api, devices, path: str,
                         store: SceneStore | None = None) -> list[str]:
    """Bring the app's DIY scenes (kept in its cloud storage) into the store.

    They're stored per device, so with no devices there's nothing to read, and
    the scenes imported before are kept.
    """
    if not devices:
        return []
    modes: dict[int, dict] = {}
    for d in devices:
        for rec in custom_modes(api.device_properties(d.dev_id)):
            modes[rec["mode"]] = rec
    return (store or SceneStore(path)).import_scenes(list(modes.values()))


def _login_and_cache(cfg: Config, store: SceneStore | None = None) -> None:
    from ..cloud.tuya_oem import NO_LIGHTS, save_devices
    eb = cfg.enbrighten
    log.info("logging in to Enbrighten to fetch device keys...")
    api = _cloud_login(cfg)
    devices = api.devices()
    if not devices:
        log.warning("%s. Once they're paired, press \"Resync from Enbrighten app\" "
                    "in Home Assistant, or restart", NO_LIGHTS)
        return
    save_devices(devices, eb.devices_file)
    log.info("fetched %d device(s) -> %s", len(devices), eb.devices_file)
    try:
        names = import_custom_scenes(api, devices, scenes_path(eb.devices_file),
                                     store)
        log.info("imported %d DIY/edited scene(s) from the app", len(names))
    except Exception as e:  # noqa: BLE001
        log.warning("couldn't import DIY scenes from the app: %s", e)


def _cached_devices(path: str) -> list[DeviceConfig]:
    """The devices in devices.json; none if it's missing, empty or damaged."""
    try:
        return devices_from_json(path)
    except (OSError, ValueError, KeyError, TypeError) as e:
        log.warning("ignoring unreadable %s: %s", path, e)
        return []


def bootstrap_devices(cfg: Config) -> list[DeviceConfig]:
    """Resolve the devices to serve.

    Order: an explicit `devices:` config list (handled by the caller) wins; then
    a cached devices.json; and when that cache is missing or stale AND account
    credentials are configured, log into Enbrighten automatically to (re)build
    it. This lets the container/add-on self-provision from just email+password.

    A cache with no devices counts as missing. Versions before 0.5.0 saved one
    when the account had no lights yet, and then never signed in again.
    """
    eb = cfg.enbrighten
    cached = _cached_devices(eb.devices_file)
    want_login = eb.refresh == "always" or (not cached and eb.refresh != "never")
    if want_login and eb.email and eb.password:
        if not Path(eb.oem_creds).exists():
            log.warning("auto-login skipped: OEM creds file %s not found",
                        eb.oem_creds)
        else:
            try:
                _login_and_cache(cfg)
                return _cached_devices(eb.devices_file)
            except SystemExit:
                raise
            except Exception as e:  # noqa: BLE001
                if cached:
                    log.warning("auto-login failed (%s); using cached %s",
                                e, eb.devices_file)
                else:
                    raise SystemExit(f"auto-login failed and no cached devices "
                                     f"to fall back on: {e}")
    return cached


def run(config_path: str = "config.yaml") -> None:
    cfg = Config.load(config_path)
    logging.getLogger().setLevel(cfg.log_level)
    explicit = bool(cfg.devices)
    if not explicit:
        cfg.devices = bootstrap_devices(cfg)
    bridge = Bridge(cfg, auto_add=not explicit)
    # With an account to check, keep running: rescans add the lights once they're
    # paired, where exiting would have a restart policy sign in over and over.
    if not cfg.devices and not bridge._can_sync():
        raise SystemExit(
            "no devices to serve, and no way to fetch them. Set the Enbrighten "
            "account's email and password, and leave device_refresh "
            "(DEVICES_REFRESH) at if_missing or always; or provide a devices.json "
            "or a `devices:` list in the config.")
    bridge.stop_on_signals()
    bridge.start()
