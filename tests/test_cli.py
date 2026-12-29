"""CLI defaults come from the same settings as the bridge (env > config.yaml)."""

import json

import pytest

from enbrighten2mqtt import hassio
from enbrighten2mqtt.__main__ import build_parser
from enbrighten2mqtt.cloud.tuya_oem import TuyaOemApi

ENV = ("OEM_CREDS", "DEVICES_FILE", "ENBRIGHTEN_EMAIL", "ENBRIGHTEN_PASSWORD")


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    for k in ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.chdir(tmp_path)   # no stray config.yaml from the checkout


def test_container_env(monkeypatch):
    # What the image sets: the login one-shot must find the baked-in constants.
    monkeypatch.setenv("OEM_CREDS", "/app/secrets/oem.json")
    monkeypatch.setenv("DEVICES_FILE", "/data/devices.json")
    monkeypatch.setenv("ENBRIGHTEN_EMAIL", "a@b.com")
    p = build_parser()
    login = p.parse_args(["login"])
    assert (login.creds, login.out, login.email) == (
        "/app/secrets/oem.json", "/data/devices.json", "a@b.com")
    imp = p.parse_args(["scenes", "import"])
    assert (imp.creds, imp.devices, imp.email) == (
        "/app/secrets/oem.json", "/data/devices.json", "a@b.com")
    for cmd in (["list"], ["discover"], ["capture"], ["scenes", "list"],
                ["scenes", "capture"]):
        assert p.parse_args(cmd).devices == "/data/devices.json", cmd


def test_config_yaml(tmp_path):
    (tmp_path / "config.yaml").write_text(
        "enbrighten:\n  oem_creds: keys/oem.json\n  devices_file: keys/devices.json\n"
        "  email: c@d.com\n")
    login = build_parser().parse_args(["login"])
    assert (login.creds, login.out, login.email) == (
        "keys/oem.json", "keys/devices.json", "c@d.com")


def test_env_beats_config_yaml(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("enbrighten:\n  oem_creds: keys/oem.json\n")
    monkeypatch.setenv("OEM_CREDS", "/app/secrets/oem.json")
    assert build_parser().parse_args(["login"]).creds == "/app/secrets/oem.json"


def test_built_in_defaults():
    login = build_parser().parse_args(["login"])
    assert (login.creds, login.out, login.email) == (
        "secrets/oem.json", "devices.json", None)


def test_broken_config_yaml_still_uses_env(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("enbrighten: [not, a, mapping]\n")
    monkeypatch.setenv("OEM_CREDS", "/app/secrets/oem.json")
    assert build_parser().parse_args(["login"]).creds == "/app/secrets/oem.json"


def test_explicit_flags_win(monkeypatch):
    monkeypatch.setenv("OEM_CREDS", "/app/secrets/oem.json")
    monkeypatch.setenv("ENBRIGHTEN_EMAIL", "a@b.com")
    login = build_parser().parse_args(
        ["login", "--creds", "mine.json", "--email", "x@y.com"])
    assert (login.creds, login.email) == ("mine.json", "x@y.com")


def test_addon_oem_override_beats_image_env(monkeypatch, tmp_path):
    opts = tmp_path / "options.json"
    opts.write_text(json.dumps({}))
    user = tmp_path / "config_oem.json"
    user.write_text("{}")
    monkeypatch.setattr(hassio, "OPTIONS_PATH", str(opts))
    monkeypatch.setattr(hassio, "_OEM_CANDIDATES", (str(user), "/app/secrets/oem.json"))
    monkeypatch.setattr(hassio, "_mqtt_from_supervisor", lambda: None)
    monkeypatch.setenv("OEM_CREDS", "/app/secrets/oem.json")   # the image's ENV
    monkeypatch.setenv("DEVICES_FILE", "/data/devices.json")
    assert hassio.apply_addon_options()
    assert hassio.os.environ["OEM_CREDS"] == str(user)


def test_addon_device_ips_option(monkeypatch, tmp_path):
    opts = tmp_path / "options.json"
    opts.write_text(json.dumps({"device_ips": ["ebaaaaaa=10.0.0.1", "", "ebbbbbbb=10.0.0.2"]}))
    monkeypatch.setattr(hassio, "OPTIONS_PATH", str(opts))
    monkeypatch.setattr(hassio, "_OEM_CANDIDATES", ())
    monkeypatch.setattr(hassio, "_mqtt_from_supervisor", lambda: None)
    for var in ("DEVICE_IPS", "DEVICES_FILE"):
        monkeypatch.setenv(var, "")     # restored after the test
    assert hassio.apply_addon_options()
    assert hassio.os.environ["DEVICE_IPS"] == "ebaaaaaa=10.0.0.1,ebbbbbbb=10.0.0.2"


def test_login_to_an_account_without_lights_says_so(monkeypatch, tmp_path):
    (tmp_path / "oem.json").write_text('{"client_id": "c", "hmac_key": "k"}')
    monkeypatch.setattr("getpass.getpass", lambda prompt: "pw")
    monkeypatch.setattr(TuyaOemApi, "login", lambda self, email, password: None)
    monkeypatch.setattr(TuyaOemApi, "devices", lambda self: [])
    args = build_parser().parse_args(
        ["login", "--creds", "oem.json", "--email", "a@b.com"])
    with pytest.raises(SystemExit, match="has no lights"):
        args.func(args)
    assert not (tmp_path / "devices.json").exists()
