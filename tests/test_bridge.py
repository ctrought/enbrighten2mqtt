"""Bridge tests: discovery payloads and command routing, with no broker or LAN."""

import json
import signal
import threading
from pathlib import Path

import pytest

from enbrighten2mqtt.cloud.tuya_oem import Device
from enbrighten2mqtt.config import Config, DeviceConfig, MqttConfig
from enbrighten2mqtt.codec.eternity import Color, decode_mask
from enbrighten2mqtt.controller import DeviceState
from enbrighten2mqtt.local.device import DeviceError
from enbrighten2mqtt.mqtt import bridge as B

DEV = DeviceConfig(dev_id="devabc", ip="1.2.3.4", local_key="k",
                   name="Eternity Landscape Lights  2 ", product_id="wagmuetuwhn4lgr7")


class FakeClient:
    def __init__(self):
        self.published = {}
        self.subscribed = []
        self.disconnected = False

    def disconnect(self):
        self.disconnected = True

    def publish(self, topic, payload=None, retain=False):
        self.published[topic] = payload

    def subscribe(self, topic):
        self.subscribed.append(topic)

    def is_connected(self):
        return True


class FakeCtrl:
    def __init__(self):
        self.state = DeviceState()
        self.calls = []

    def apply(self, **kw):
        self.calls.append(kw)

    def save_look(self, name):
        self.calls.append({"save_look": name})

    def refresh(self):
        self.calls.append({"refresh": True})


class FakeWorker:
    online = True
    preset_name = ""
    key_rejected = False

    def __init__(self):
        self.ctrl = FakeCtrl()
        self.dcfg = DeviceConfig(dev_id="devabc", ip="", local_key="k")
        self.stopped = False

    def stop(self):
        self.stopped = True

    def submit(self, fn):
        fn()


@pytest.fixture
def bridge(tmp_path):
    cfg = Config(mqtt=MqttConfig(base_topic="home/lights"), devices=[DEV])
    cfg.enbrighten.devices_file = str(tmp_path / "devices.json")
    b = B.Bridge(cfg)
    b.client = FakeClient()
    b.workers["devabc"] = FakeWorker()
    return b


def calls(b):
    return b.workers["devabc"].ctrl.calls


def test_device_block_is_friendly(bridge):
    block = bridge._device_block(DEV)
    assert block["name"] == "Eternity Landscape Lights 2"
    assert block["model"] == "Eternity Landscape Lights"
    assert block["model_id"] == "wagmuetuwhn4lgr7"
    sphere = DeviceConfig(dev_id="devsph", ip="1.2.3.5", local_key="k",
                          name="Sphere Lights", product_id="jlekfjar9shla2q5")
    assert bridge._device_block(sphere)["model"] == "VIBE Sphere Lights"


def test_all_entities_discovered(bridge):
    p = bridge._discovery_payloads(DEV)
    kinds = {k: v[0] for k, v in p.items()}
    assert kinds[""] == "light"
    assert kinds["speed"] == "number" and kinds["timer"] == "number"
    assert kinds["effect"] == "select" and kinds["scene"] == "select"
    assert kinds["colors"] == "text" and kinds["save_preset"] == "button"
    assert kinds["reverse"] == "switch" and kinds["connectivity"] == "binary_sensor"
    assert sum(k.startswith("bulb_") for k in kinds) == 12
    uids = [v[1]["unique_id"] for v in p.values()]
    assert len(set(uids)) == len(uids)
    assert p[""][1]["unique_id"] == "enbrighten_devabc"     # existing entity kept


def test_light_lists_scenes_and_uses_both_availabilities(bridge):
    conf = bridge._discovery_payloads(DEV)[""][1]
    assert "flame" in conf["effect_list"] and "scene:christmas" in conf["effect_list"]
    assert conf["availability_mode"] == "all"
    assert {a["topic"] for a in conf["availability"]} == {
        "home/lights/bridge/availability", "home/lights/devabc/availability"}
    assert set(conf["supported_color_modes"]) == {"color_temp", "rgbw"}


def test_connectivity_outlives_device_offline(bridge):
    conf = bridge._discovery_payloads(DEV)["connectivity"][1]
    assert conf["availability"] == [{"topic": "home/lights/bridge/availability"}]


def test_learned_scene_republishes_discovery(bridge):
    bridge.scenes.scene_for("2a07012c03e8")
    conf = json.loads(bridge.client.published[
        "homeassistant/select/enbrighten_devabc_scene/config"])
    assert "scene_2a" in conf["options"]
    assert {"refresh": True} in calls(bridge)


def test_light_command_is_one_apply(bridge):
    bridge._route("home/lights/devabc/set", json.dumps(
        {"state": "ON", "brightness": 255, "color": {"r": 1, "g": 2, "b": 3, "w": 4},
         "effect": "scene:rainbow"}))
    assert calls(bridge) == [{"power": True, "brightness": 1000,
                              "colors": [Color(1, 2, 3, 4)], "effect": "rainbow"}]


def test_color_temp_command(bridge):
    bridge._route("home/lights/devabc/set", json.dumps({"color_temp": 250}))
    assert calls(bridge) == [{"kelvin": 4000}]


@pytest.mark.parametrize("leaf,payload,want", [
    ("speed", "30", {"speed": 300}),
    ("effect", "flame", {"effect": "flame"}),
    ("scene", "christmas", {"effect": "christmas"}),
    ("timer", "2", {"countdown": 120}),
    ("reverse", "ON", {"reverse": True}),
    ("colors", "#ff0000,#0000ff80", {"colors": [Color(r=255), Color(b=255, w=0x80)]}),
])
def test_entity_commands(bridge, leaf, payload, want):
    bridge._route(f"home/lights/devabc/set/{leaf}", payload)
    assert calls(bridge) == [want]


def test_bulb_switch_patches_current_mask(bridge):
    ctrl = bridge.workers["devabc"].ctrl
    ctrl.state.mask = decode_mask("011111111111")
    bridge._route("home/lights/devabc/set/bulb/3", "OFF")
    assert calls(bridge)[0]["mask"] == decode_mask("010111111111")


def test_bad_bulb_rejected(bridge):
    with pytest.raises(ValueError):
        bridge._route("home/lights/devabc/set/bulb/13", "ON")


def bulb_switches(b):
    return sorted(int(k.removeprefix("bulb_")) for k in b._discovery_payloads(DEV)
                  if k.startswith("bulb_"))


def test_bulb_switches_follow_strand_length(bridge):
    bridge.workers["devabc"].ctrl.state.mask = [True] * 72
    assert bulb_switches(bridge) == list(range(1, 73))


def test_long_strand_bulb_commands(bridge):
    ctrl = bridge.workers["devabc"].ctrl
    ctrl.state.mask = [True] * 72
    bridge._route("home/lights/devabc/set/bulb/72", "OFF")
    assert calls(bridge)[0]["mask"] == [True] * 71 + [False]
    with pytest.raises(ValueError):
        bridge._route("home/lights/devabc/set/bulb/73", "ON")


def test_bulb_switches_reannounced_when_length_changes(bridge):
    ctrl = bridge.workers["devabc"].ctrl
    cfg_topic = "homeassistant/switch/enbrighten_devabc_bulb_{}/config".format
    bridge._publish_discovery(DEV)                      # before the light reports
    assert cfg_topic(12) in bridge.client.published
    assert cfg_topic(13) not in bridge.client.published
    ctrl.state.mask = [True] * 72                       # light reports 72 bulbs
    bridge._publish_state(DEV, ctrl.state)
    assert json.loads(bridge.client.published[cfg_topic(72)])["name"] == "Bulb 72"
    ctrl.state.mask = [True] * 36                       # strand shortened
    bridge._publish_state(DEV, ctrl.state)
    assert json.loads(bridge.client.published[cfg_topic(36)])["name"] == "Bulb 36"
    assert bridge.client.published[cfg_topic(37)] == ""  # removed from HA
    assert bridge.client.published[cfg_topic(72)] == ""


def test_save_preset_uses_name(bridge):
    bridge._route("home/lights/devabc/set/preset_name", " Porch ")
    bridge._route("home/lights/devabc/set/save_preset", "PRESS")
    assert calls(bridge) == [{"save_look": "Porch"}]


def test_save_preset_without_name_generates_one(bridge):
    bridge._route("home/lights/devabc/set/save_preset", "PRESS")
    assert calls(bridge) == [{"save_look": "Look 1"}]


def test_bad_json_doesnt_escape_callback(bridge):
    class Msg:
        topic = "home/lights/devabc/set"
        payload = b"{nope"
    bridge._on_message(None, None, Msg)     # must not raise into paho
    assert calls(bridge) == []


def test_ha_restart_republishes(bridge):
    bridge._route("homeassistant/status", "online")
    assert "homeassistant/light/enbrighten_devabc/config" in bridge.client.published
    assert "home/lights/devabc/state" in bridge.client.published


def test_state_in_scene_mode(bridge):
    st = DeviceState()
    st.light.mode, st.light.scene, st.light.scene_b1 = "scene", "rainbow", 0x09
    bridge._publish_state(DEV, st)
    state = json.loads(bridge.client.published["home/lights/devabc/state"])
    attrs = json.loads(bridge.client.published["home/lights/devabc/attributes"])
    assert state["effect"] == "scene:rainbow"
    assert attrs["scene_select"] == "rainbow" and attrs["effect_select"] == "flame"


def test_scene_with_internal_effect_reports_none(bridge):
    st = DeviceState()
    st.light.mode, st.light.scene, st.light.scene_b1 = "scene", "halloween", 0x0f
    bridge._publish_state(DEV, st)
    attrs = json.loads(bridge.client.published["home/lights/devabc/attributes"])
    assert attrs["effect_select"] == "None" and "fx_0f" not in bridge.scenes.effect_names()


def test_state_reports_color_temp(bridge):
    st = DeviceState()
    st.kelvin = 4000
    bridge._publish_state(DEV, st)
    state = json.loads(bridge.client.published["home/lights/devabc/state"])
    assert state["color_mode"] == "color_temp" and state["color_temp"] == 250
    assert "color" not in state


def test_timer_rounds_up(bridge):
    st = DeviceState()
    st.countdown = 61
    bridge._publish_state(DEV, st)
    attrs = json.loads(bridge.client.published["home/lights/devabc/attributes"])
    assert attrs["timer_min"] == 2


def test_colors_text_round_trips():
    cols = [Color(r=255), Color(b=255, w=0x80)]
    assert B.parse_colors(B.format_colors(cols)) == cols


@pytest.mark.parametrize("bad", ["", "#12", ",".join(["#000000"] * 7)])
def test_bad_colors_rejected(bad):
    with pytest.raises(ValueError):
        B.parse_colors(bad)


# -- colour slots -------------------------------------------------------------

def test_color_slots_discovered_as_lights(bridge):
    p = bridge._discovery_payloads(DEV)
    conf = p["color_3"][1]
    assert p["color_3"][0] == "light" and conf["name"] == "Color 3"
    assert conf["supported_color_modes"] == ["rgbw"] and conf["schema"] == "json"
    assert conf["command_topic"] == "home/lights/devabc/set/color/3"
    assert sum(k.startswith("color_") for k in p) == B.MAX_COLORS


def test_slot_state_splits_brightness_from_hue():
    cols = [Color(r=128, g=64), Color(b=255)]
    assert B.slot_state(cols, 1) == {
        "state": "ON", "color_mode": "rgbw", "brightness": 128,
        "color": {"r": 255, "g": 128, "b": 0, "w": 0}}
    assert B.slot_state(cols, 3) == {"state": "OFF"}


def test_slot_picker_keeps_brightness():
    cols = [Color(r=128), Color(b=255)]
    assert B.apply_slot(cols, 1, {"state": "ON", "color": {"g": 255}}) == [
        Color(g=128), Color(b=255)]
    assert B.apply_slot(cols, 2, {"brightness": 51}) == [Color(r=128), Color(b=51)]


def test_slot_on_past_end_pads_to_position():
    cols = [Color(r=255)]
    out = B.apply_slot(cols, 3, {"state": "ON", "color": {"g": 255}})
    assert out == [Color(r=255), Color(g=255), Color(g=255)]
    # turned on with no colour: reuse the last one
    assert B.apply_slot(cols, 2, {"state": "ON"}) == [Color(r=255), Color(r=255)]


def test_slot_off_removes_but_keeps_one():
    cols = [Color(r=255), Color(g=255), Color(b=255)]
    assert B.apply_slot(cols, 2, {"state": "OFF"}) == [Color(r=255), Color(b=255)]
    assert B.apply_slot(cols, 5, {"state": "OFF"}) == cols
    with pytest.raises(ValueError):
        B.apply_slot([Color(r=255)], 1, {"state": "OFF"})


def test_slot_command_patches_current_colors(bridge):
    ctrl = bridge.workers["devabc"].ctrl
    ctrl.state.light.colors = [Color(r=255), Color(g=255)]
    bridge._route("home/lights/devabc/set/color/2",
                  json.dumps({"state": "ON", "color": {"r": 0, "g": 0, "b": 255}}))
    assert calls(bridge) == [{"colors": [Color(r=255), Color(b=255)]}]


def test_bad_slot_rejected(bridge):
    with pytest.raises(ValueError):
        bridge._route("home/lights/devabc/set/color/7", json.dumps({"state": "ON"}))


def test_state_publishes_each_slot(bridge):
    st = DeviceState()
    st.light.colors = [Color(r=255), Color(b=255)]
    bridge._publish_state(DEV, st)
    assert json.loads(bridge.client.published["home/lights/devabc/color/2"])[
        "color"] == {"r": 0, "g": 0, "b": 255, "w": 0}
    assert json.loads(bridge.client.published["home/lights/devabc/color/3"]) == {
        "state": "OFF"}


# -- LAN rescans --------------------------------------------------------------

def test_rescan_wakes_offline_worker(bridge, monkeypatch):
    woken = []
    w = bridge.workers["devabc"]
    w.online, w.pinned_ip = False, ""
    w.wake = lambda: woken.append(True)
    monkeypatch.setattr(B, "discover", lambda: {"devabc": {"ip": "10.0.0.9"}})
    bridge.rescan()
    assert woken == [True]


def test_rescan_without_login_notes_unknown_device_once(bridge, monkeypatch, caplog):
    monkeypatch.setattr(B, "discover", lambda: {"other": {"ip": "10.0.0.5"}})
    with caplog.at_level("INFO"):
        bridge.rescan()
        bridge.rescan()
    assert sum("enbrighten2mqtt login" in r.message for r in caplog.records) == 1
    assert "other" in json.loads(bridge._not_ours_path.read_text())


def test_new_light_on_account_is_added(bridge, monkeypatch, tmp_path):
    eb = bridge.cfg.enbrighten
    eb.email, eb.password = "a@b.com", "pw"
    eb.oem_creds = str(tmp_path / "oem.json")
    Path(eb.oem_creds).write_text("{}")
    monkeypatch.setattr(B, "discover", lambda: {
        "devnew": {"ip": "10.0.0.7"}, "plug": {"ip": "10.0.0.8"}})

    def fake_login(cfg, store=None):
        Path(eb.devices_file).write_text(json.dumps([
            {"dev_id": "devabc", "local_key": "k"},
            {"dev_id": "devnew", "local_key": "k2", "name": "Eave"}]))
    monkeypatch.setattr(B, "_login_and_cache", fake_login)
    added = []
    monkeypatch.setattr(bridge, "add_device", lambda d: added.append(d.dev_id)
                        or bridge.workers.__setitem__(d.dev_id, FakeWorker()))
    bridge.rescan()     # may be mid-pairing: wait for a second sighting
    assert added == []
    bridge.rescan()
    assert added == ["devnew"]
    assert set(bridge._not_ours) == {"plug"}
    bridge.rescan()     # the login isn't repeated within the hour
    assert added == ["devnew"]


def test_light_seen_before_it_was_paired_is_added_later(bridge, monkeypatch, tmp_path):
    eb = bridge.cfg.enbrighten
    eb.email, eb.password = "a@b.com", "pw"
    eb.oem_creds = str(tmp_path / "oem.json")
    Path(eb.oem_creds).write_text("{}")
    bridge.workers.clear()              # signed in to an account with no lights
    clock, on_account = [1.8e9], []
    monkeypatch.setattr(B.time, "time", lambda: clock[0])
    monkeypatch.setattr(B, "discover", lambda: {"devnew": {"ip": "10.0.0.7"}})
    monkeypatch.setattr(B, "_login_and_cache", lambda cfg, store=None: Path(
        eb.devices_file).write_text(json.dumps(on_account)))
    monkeypatch.setattr(bridge, "add_device", lambda d:
                        bridge.workers.__setitem__(d.dev_id, FakeWorker()))
    bridge.rescan()
    bridge.rescan()                     # still on the Tuya app's account
    assert bridge._not_ours == {} and not bridge.workers
    on_account.append({"dev_id": "devnew", "local_key": "k"})
    clock[0] += B.CLOUD_RECHECK
    bridge.rescan()
    assert set(bridge.workers) == {"devnew"}


# -- resyncing with the account -----------------------------------------------

BUTTON = "homeassistant/button/enbrighten2mqtt_resync/config"


@pytest.fixture
def cloud(bridge, monkeypatch, tmp_path):
    """An account set on the bridge, whose lights and scenes the test controls."""
    eb = bridge.cfg.enbrighten
    eb.email, eb.password = "a@b.com", "pw"
    eb.oem_creds = str(tmp_path / "oem.json")
    Path(eb.oem_creds).write_text("{}")

    class Cloud:
        lights = [("devabc", "k")]
        scenes: list = []
        logins = 0

        def devices(self):
            return [Device(i, i, key, "", "", None, "", True, {})
                    for i, key in self.lights]

        def device_properties(self, dev_id):
            return self.scenes

    c = Cloud()

    def login(cfg):
        c.logins += 1
        return c
    monkeypatch.setattr(B, "_cloud_login", login)
    monkeypatch.setattr(B.DeviceWorker, "start", lambda self: None)
    return c


def press(bridge):
    bridge._route("home/lights/bridge/set/resync", "PRESS")
    _join("resync")


def test_resync_button_needs_an_account(bridge, tmp_path):
    bridge._on_connect(bridge.client, None, None, 0)
    assert bridge.client.published[BUTTON] == ""        # none, and any old one goes


def test_resync_button_is_announced_even_without_lights(bridge, cloud):
    bridge.workers.clear()
    bridge.cfg.devices = []
    bridge._on_connect(bridge.client, None, None, 0)
    conf = json.loads(bridge.client.published[BUTTON])
    assert conf["command_topic"] == "home/lights/bridge/set/resync"
    assert conf["command_topic"] in bridge.client.subscribed
    assert conf["availability_topic"] == "home/lights/bridge/availability"
    bridge.auto_add = False             # a `devices:` list means no cloud at all
    bridge._republish_all()
    assert bridge.client.published[BUTTON] == ""


def test_resync_adds_lights_changes_keys_and_imports_scenes(bridge, cloud):
    bridge.cfg.devices = [DeviceConfig(dev_id="devabc", ip="", local_key="k")]
    w = bridge._start_worker(bridge.cfg.devices[0])
    w.key_errors = 3
    cloud.lights = [("devabc", "k2"), ("devnew", "k3")]
    cloud.scenes = [{"name": "Porch", "mode": 19, "effect": 5}]
    press(bridge)
    assert cloud.logins == 1
    assert (w.dcfg.local_key, w.ctrl.dev.info.local_key, w.key_errors) == ("k2", "k2", 0)
    assert w._wake.is_set()             # reconnects now rather than after a wait
    assert bridge.workers["devnew"].dcfg.local_key == "k3"
    assert "homeassistant/light/enbrighten_devnew/config" in bridge.client.published
    conf = json.loads(bridge.client.published[
        "homeassistant/select/enbrighten_devabc_scene/config"])
    assert "Porch" in conf["options"]


def test_resync_leaves_unchanged_and_missing_lights_alone(bridge, cloud):
    w = bridge.workers["devabc"]        # has no set_key, so changing it would fail
    press(bridge)
    cloud.lights = []
    press(bridge)
    assert cloud.logins == 2 and bridge.workers == {"devabc": w}


def test_overlapping_resyncs_sign_in_once(bridge, cloud):
    with bridge._sync_lock:
        press(bridge)
    assert cloud.logins == 0
    press(bridge)
    assert cloud.logins == 1


def test_failed_resync_is_logged_and_can_be_retried(bridge, cloud, monkeypatch, caplog):
    with monkeypatch.context() as m:
        m.setattr(B, "_cloud_login", lambda cfg: 1 / 0)
        press(bridge)
    assert "couldn't resync" in caplog.text
    press(bridge)
    assert cloud.logins == 1


def test_resync_without_an_account_doesnt_sign_in(bridge, caplog):
    press(bridge)
    assert "can't resync" in caplog.text


# -- re-paired lights ---------------------------------------------------------

@pytest.fixture
def rejecting(bridge, cloud, monkeypatch):
    """A light that has failed with `n` key errors, and LAN scans that see it."""
    bridge.cfg.devices = [DeviceConfig(dev_id="devabc", ip="", local_key="k")]
    w = bridge._start_worker(bridge.cfg.devices[0])
    monkeypatch.setattr(B, "discover", lambda: {"devabc": {"ip": "10.0.0.9"}})
    clock = [1.8e9]
    monkeypatch.setattr(B.time, "time", lambda: clock[0])
    return w, clock


def test_repaired_light_gets_its_new_key(bridge, cloud, rejecting):
    w, _ = rejecting
    cloud.lights = [("devabc", "k2")]
    w.key_errors = 7                    # seen with the right key, on a poor link
    bridge.rescan()
    assert cloud.logins == 0
    w.key_errors = B.KEY_ERRORS
    bridge.rescan()
    assert cloud.logins == 1 and w.ctrl.info.local_key == "k2"
    assert not w.key_rejected


def test_unchanged_key_is_checked_once(bridge, cloud, rejecting, caplog):
    w, clock = rejecting
    w.key_errors = B.KEY_ERRORS
    for _ in range(3):
        bridge.rescan()
        clock[0] += B.CLOUD_RECHECK
    assert cloud.logins == 1
    assert "no new key" in caplog.text


def test_failed_key_check_is_retried_an_hour_later(bridge, cloud, rejecting, monkeypatch):
    w, clock = rejecting
    w.key_errors = B.KEY_ERRORS
    cloud.lights = [("devabc", "k2")]
    with monkeypatch.context() as m:
        m.setattr(B, "_cloud_login", lambda cfg: 1 / 0)
        bridge.rescan()
    bridge.rescan()
    assert cloud.logins == 0
    clock[0] += B.CLOUD_RECHECK
    bridge.rescan()
    assert w.ctrl.info.local_key == "k2"


def test_rejected_key_without_an_account_is_logged_once(bridge, rejecting, caplog):
    w, _ = rejecting
    bridge.cfg.enbrighten.password = None
    w.key_errors = B.KEY_ERRORS
    bridge.rescan()
    bridge.rescan()
    assert sum("keeps rejecting its key" in r.message for r in caplog.records) == 1


def test_worker_counts_key_errors_until_it_connects(monkeypatch):
    w = make_worker("10.0.0.7")
    errors = [DeviceError("key", "914"), DeviceError("offline", "905"),
              DeviceError("key", "914"), RuntimeError("no protocol")]
    counts = []

    def connect():
        counts.append(w.key_errors)
        if errors:
            raise errors.pop(0)
    monkeypatch.setattr(w.ctrl, "connect", connect)
    monkeypatch.setattr(w.ctrl, "pump", w.stop)     # connected: leave the loop
    monkeypatch.setattr(w, "_sleep", lambda secs: False)
    w.key_checked = True
    w.run()
    assert counts == [0, 1, 1, 2, 2]
    assert (w.key_errors, w.key_checked) == (0, False)


# -- starting -----------------------------------------------------------------

@pytest.fixture
def started(monkeypatch, tmp_path):
    """run() with no lights, recording whether the bridge started."""
    cfg, out = Config(), []
    cfg.enbrighten.devices_file = str(tmp_path / "devices.json")
    cfg.enbrighten.oem_creds = str(tmp_path / "oem.json")
    Path(cfg.enbrighten.oem_creds).write_text("{}")
    monkeypatch.setattr(B.Config, "load", lambda path: cfg)
    monkeypatch.setattr(B, "_login_and_cache", lambda *a: None)
    monkeypatch.setattr(B.Bridge, "stop_on_signals", lambda self: None)
    monkeypatch.setattr(B.Bridge, "start", lambda self: out.append(self))
    return cfg, out


def test_run_waits_for_lights_when_the_account_has_none(started):
    cfg, out = started
    cfg.enbrighten.email, cfg.enbrighten.password = "a@b.com", "pw"
    B.run()
    assert len(out) == 1


def test_run_exits_when_it_cant_fetch_lights(started):
    cfg, out = started
    with pytest.raises(SystemExit, match="device_refresh"):
        B.run()
    cfg.enbrighten.email, cfg.enbrighten.password = "a@b.com", "pw"
    cfg.enbrighten.refresh = "never"
    with pytest.raises(SystemExit, match="device_refresh"):
        B.run()
    assert out == []


def test_no_devices_keeps_imported_scenes(bridge):
    bridge.scenes.import_scenes([{"name": "Porch", "mode": 19, "effect": 5}])
    assert B.import_custom_scenes(None, [], "unused", bridge.scenes) == []
    assert "Porch" in bridge.scenes.scene_names()


# -- scene names --------------------------------------------------------------

def _join(name):
    for t in threading.enumerate():
        if t.name == name:
            t.join(2)


@pytest.fixture
def lookups(bridge, monkeypatch, tmp_path):
    """Account set, the clock under test control, and lookups recorded."""
    eb = bridge.cfg.enbrighten
    eb.email, eb.password = "a@b.com", "pw"
    eb.oem_creds = str(tmp_path / "oem.json")
    Path(eb.oem_creds).write_text("{}")
    clock, done, app = [1000.0], [], []
    monkeypatch.setattr(B.time, "time", lambda: clock[0])

    def fake_refresh(cfg, store):
        done.append(clock[0])
        return store.import_scenes(app)
    monkeypatch.setattr(B, "refresh_custom_scenes", fake_refresh)
    return clock, done, app


def _show(bridge, raw):
    st = DeviceState()
    st.raw = raw
    st.light.mode, st.light.scene = "scene", bridge.scenes.scene_for(raw)
    bridge._publish_state(DEV, st)
    _join("scene-names")


def test_unnamed_scene_gets_its_app_name(bridge, lookups):
    clock, done, app = lookups
    _show(bridge, "130501f403e8")
    assert done == []                   # the app may not have saved it yet
    app.append({"name": "Christmas Custom 1", "mode": 19, "effect": 5})
    clock[0] += 61
    _show(bridge, "130501f403e8")
    assert done == [1061]
    conf = json.loads(bridge.client.published[
        "homeassistant/select/enbrighten_devabc_scene/config"])
    assert "Christmas Custom 1" in conf["options"] and "scene_13" not in conf["options"]
    clock[0] += 4000
    _show(bridge, "130501f403e8")       # named now, so not looked up again
    assert len(done) == 1


def test_scene_lookups_back_off_then_stop(bridge, lookups):
    clock, done, _ = lookups
    for t in range(1000, 1000 + 6 * 3600, 30):    # shown every 30 s for 6 h
        clock[0] = t
        _show(bridge, "2a07012c03e8")
    assert [t - 1000 for t in done] == [60, 360, 1260, 4860]


def test_no_scene_lookup_without_account(bridge, monkeypatch):
    monkeypatch.setattr(B, "refresh_custom_scenes", lambda *a: pytest.fail("login"))
    monkeypatch.setattr(B.time, "time", lambda: 10_000.0)
    bridge._scene_lookups["scene_2a"] = (0, 0.0)
    _show(bridge, "2a07012c03e8")


def test_no_scene_lookup_with_devices_listed_in_config(bridge, lookups):
    clock, done, _ = lookups
    bridge.auto_add = False             # a `devices:` list means no cloud at all
    for t in (1000, 1061, 2000):
        clock[0] = t
        _show(bridge, "2a07012c03e8")
    assert done == []


# -- stopping -----------------------------------------------------------------

def test_stop_says_offline_then_disconnects(bridge):
    bridge.stop()
    assert bridge.client.published["home/lights/bridge/availability"] == "offline"
    assert bridge.client.disconnected and bridge.workers["devabc"].stopped
    bridge.client.disconnected = False
    bridge.stop()                       # a second signal changes nothing
    assert not bridge.client.disconnected


def test_sigterm_stops_the_bridge(bridge, monkeypatch):
    handlers = {}
    monkeypatch.setattr(B.signal, "signal", lambda sig, fn: handlers.__setitem__(sig, fn))
    bridge.stop_on_signals()
    assert set(handlers) == {signal.SIGTERM, signal.SIGINT}
    handlers[signal.SIGTERM](signal.SIGTERM, None)
    _join("stop")
    assert bridge.client.disconnected


# -- reconnecting -------------------------------------------------------------

def make_worker(ip=""):
    d = DeviceConfig(dev_id="devabc", ip=ip, local_key="k", version=3.5)
    return B.DeviceWorker(d, lambda *a: None, lambda *a: None)


def test_worker_reconnects_to_last_ip_when_scan_misses(monkeypatch):
    w = make_worker()
    w._last_ip = "10.0.0.7"         # where it last answered, before an error
    monkeypatch.setattr(B, "find_device_ip", lambda _id: (None, None))
    assert w._ensure_ip()
    assert w.ctrl.info.ip == "10.0.0.7"


def test_worker_prefers_a_scanned_ip_over_the_last_one(monkeypatch):
    w = make_worker()
    w._last_ip = "10.0.0.7"
    monkeypatch.setattr(B, "find_device_ip", lambda _id: ("10.0.0.8", 3.5))
    assert w._ensure_ip()
    assert w.ctrl.info.ip == "10.0.0.8"


def test_worker_with_no_known_ip_waits_for_a_scan(monkeypatch):
    w = make_worker()
    monkeypatch.setattr(B, "find_device_ip", lambda _id: (None, None))
    assert not w._ensure_ip()


def test_last_address_survives_a_restart(tmp_path, monkeypatch):
    cfg = Config(mqtt=MqttConfig(base_topic="home/lights"))
    cfg.enbrighten.devices_file = str(tmp_path / "devices.json")
    B.Bridge(cfg)._save_address("devabc", "10.0.0.7")

    d = DeviceConfig(dev_id="devabc", ip="", local_key="k", version=3.5)
    b = B.Bridge(cfg)
    monkeypatch.setattr(B.DeviceWorker, "start", lambda self: None)
    w = b._start_worker(d)
    monkeypatch.setattr(B, "find_device_ip", lambda _id: (None, None))
    assert w._ensure_ip()
    assert w.ctrl.info.ip == "10.0.0.7"


def test_pinned_ip_skips_discovery_and_is_kept(bridge, monkeypatch):
    bridge.cfg.device_ips = {"ebaaaaaa": "10.0.30.5"}
    monkeypatch.setattr(B.DeviceWorker, "start", lambda self: None)
    monkeypatch.setattr(B, "find_device_ip", lambda _id: pytest.fail("scanned"))
    # As for a light added while running, not only those known at startup.
    bridge.add_device(DeviceConfig(dev_id="ebaaaaaa11", ip="", local_key="k"))
    w = bridge.workers["ebaaaaaa11"]
    assert w._ensure_ip()
    assert (w.ctrl.info.ip, w.pinned_ip) == ("10.0.30.5", "10.0.30.5")
