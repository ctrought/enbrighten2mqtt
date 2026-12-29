"""Config loading / device bootstrap (offline, no cloud or LAN)."""

import json
import os
from pathlib import Path

import pytest

from enbrighten2mqtt.cloud.tuya_oem import Device, save_devices
from enbrighten2mqtt.config import (Config, DeviceConfig, devices_from_json,
                                    parse_device_ips, pin_device_ip)
from enbrighten2mqtt.mqtt import bridge as B
from enbrighten2mqtt.mqtt.bridge import bootstrap_devices


def test_env_overrides_file(monkeypatch, tmp_path):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("mqtt:\n  host: fromfile\n")
    monkeypatch.setenv("MQTT_HOST", "fromenv")
    monkeypatch.setenv("MQTT_PORT", "8883")
    monkeypatch.setenv("ENBRIGHTEN_EMAIL", "a@b.com")
    monkeypatch.setenv("ENBRIGHTEN_PASSWORD", "pw")
    monkeypatch.setenv("DEVICES_REFRESH", "always")
    cfg = Config.load(str(cfg_file))
    assert cfg.mqtt.host == "fromenv"          # env beats file
    assert cfg.mqtt.port == 8883
    assert cfg.enbrighten.email == "a@b.com"
    assert cfg.enbrighten.password == "pw"
    assert cfg.enbrighten.refresh == "always"


def test_devices_from_json_ignores_cloud_ip(tmp_path):
    p = tmp_path / "devices.json"
    p.write_text(json.dumps([{
        "dev_id": "eb123", "local_key": "0123456789abcdef",
        "name": "Light", "product_id": "pid", "ip": "203.0.113.5",  # WAN ip
        "version": "3.5"}]))
    devs = devices_from_json(str(p))
    assert len(devs) == 1
    assert devs[0].ip == ""                     # cloud WAN ip is dropped
    assert devs[0].dev_id == "eb123"
    assert devs[0].version == 3.5


def test_bootstrap_no_login_when_cache_present(tmp_path, monkeypatch):
    p = tmp_path / "devices.json"
    p.write_text(json.dumps([{"dev_id": "eb1", "local_key": "k", "name": "L"}]))
    monkeypatch.delenv("ENBRIGHTEN_EMAIL", raising=False)
    cfg = Config.load(str(tmp_path / "none.yaml"))
    cfg.enbrighten.devices_file = str(p)
    cfg.enbrighten.refresh = "if_missing"
    # No credentials + cache present -> returns cache, never touches the network.
    devs = bootstrap_devices(cfg)
    assert [d.dev_id for d in devs] == ["eb1"]


def test_bootstrap_refresh_never_skips_login(tmp_path):
    cfg = Config.load(str(tmp_path / "none.yaml"))
    cfg.enbrighten.email = "a@b.com"
    cfg.enbrighten.password = "pw"
    cfg.enbrighten.refresh = "never"
    cfg.enbrighten.devices_file = str(tmp_path / "missing.json")
    # refresh=never + missing cache -> no login attempted, empty list.
    assert bootstrap_devices(cfg) == []


@pytest.fixture
def account(tmp_path, monkeypatch):
    """A config with an account, and a cloud that lists `lights`."""
    cfg = Config.load(str(tmp_path / "none.yaml"))
    eb = cfg.enbrighten
    eb.email, eb.password, eb.refresh = "a@b.com", "pw", "if_missing"
    eb.devices_file = str(tmp_path / "devices.json")
    eb.oem_creds = str(tmp_path / "oem.json")
    Path(eb.oem_creds).write_text("{}")
    lights, logins = [], []

    class Api:
        def devices(self):
            return list(lights)

        def device_properties(self, dev_id):
            return {}

    monkeypatch.setattr(B, "_cloud_login", lambda c: logins.append(1) or Api())
    return cfg, lights, logins


def light(dev_id="eb1", key="k"):
    return Device(dev_id, "L", key, "pid", "dj", None, "", True, {})


def test_lights_paired_after_an_empty_first_login_are_found(account, caplog):
    cfg, lights, logins = account
    assert bootstrap_devices(cfg) == []
    assert "this Enbrighten account has no lights" in caplog.text
    assert not Path(cfg.enbrighten.devices_file).exists()
    lights.append(light())                      # paired in the app, then restarted
    assert [d.dev_id for d in bootstrap_devices(cfg)] == ["eb1"]
    bootstrap_devices(cfg)                      # cached now, so no more sign-ins
    assert len(logins) == 2


@pytest.mark.parametrize("cache", ["[]", "", "{nope", '[{"name": "no id"}]', "null"])
def test_useless_cache_counts_as_missing(account, cache):
    cfg, lights, logins = account
    lights.append(light())
    Path(cfg.enbrighten.devices_file).write_text(cache)
    assert [d.dev_id for d in bootstrap_devices(cfg)] == ["eb1"]
    assert logins == [1]


def test_useless_cache_with_refresh_never_still_doesnt_sign_in(account):
    cfg, _, logins = account
    cfg.enbrighten.refresh = "never"
    Path(cfg.enbrighten.devices_file).write_text("[]")
    assert bootstrap_devices(cfg) == [] and logins == []


def test_empty_answer_keeps_cached_keys(account):
    cfg, _, logins = account
    cfg.enbrighten.refresh = "always"
    save_devices([light()], cfg.enbrighten.devices_file)
    assert [d.dev_id for d in bootstrap_devices(cfg)] == ["eb1"]
    assert logins == [1]


def test_discovery_interval(monkeypatch, tmp_path):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("discovery_interval: 120\n")
    assert Config.load(str(cfg_file)).discovery_interval == 120
    monkeypatch.setenv("DISCOVERY_INTERVAL", "0")
    assert Config.load(str(cfg_file)).discovery_interval == 0


def test_device_ips_from_env_or_file(monkeypatch, tmp_path):
    monkeypatch.delenv("DEVICE_IPS", raising=False)
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("mqtt: {}\n")
    assert Config.load(str(cfg_file)).device_ips == {}
    cfg_file.write_text("device_ips:\n  ebaaaaaa: 10.0.0.1\n")
    assert Config.load(str(cfg_file)).device_ips == {"ebaaaaaa": "10.0.0.1"}
    cfg_file.write_text("device_ips:\n  - ebaaaaaa=10.0.0.1\n")
    assert Config.load(str(cfg_file)).device_ips == {"ebaaaaaa": "10.0.0.1"}
    monkeypatch.setenv("DEVICE_IPS", " ebbbbbbb = 10.0.0.2 ,, ebcccccc=10.0.0.3")
    assert Config.load(str(cfg_file)).device_ips == {
        "ebbbbbbb": "10.0.0.2", "ebcccccc": "10.0.0.3"}


def test_bad_device_ips_are_skipped_not_fatal(caplog):
    spec = "ebaaaaaa 10.0.0.1,eb1=10.0.0.1,ebbbbbbb=nope,ebcccccc=,ebdddddd=10.0.0.4"
    assert parse_device_ips(spec) == {"ebdddddd": "10.0.0.4"}
    assert len(caplog.records) == 4


def test_pin_device_ip_by_prefix():
    d = DeviceConfig("ebaaaaaa11", "", "k")
    assert not pin_device_ip(d, {"ebbbbbbb": "10.0.0.2"}, ["ebaaaaaa11"])
    assert d.ip == ""
    assert pin_device_ip(d, {"ebaaaaaa": "10.0.0.1"}, ["ebaaaaaa11", "ebbbbbbb22"])
    assert d.ip == "10.0.0.1"


def test_ambiguous_prefix_is_skipped_but_full_id_works(caplog):
    ids = ["ebaaaaaa11", "ebaaaaaa22"]
    d = DeviceConfig(ids[0], "", "k")
    assert not pin_device_ip(d, {"ebaaaaaa": "10.0.0.1"}, ids)
    assert "several devices match" in caplog.text
    assert pin_device_ip(d, {"ebaaaaaa": "10.0.0.1", ids[0]: "10.0.0.2"}, ids)
    assert d.ip == "10.0.0.2"
