"""CLI defaults follow the same env vars as the bridge (OEM_CREDS, DEVICES_FILE)."""

from enbrighten2mqtt.__main__ import build_parser


def test_creds_and_devices_follow_env(monkeypatch):
    monkeypatch.setenv("OEM_CREDS", "/app/secrets/oem.json")
    monkeypatch.setenv("DEVICES_FILE", "/data/devices.json")
    p = build_parser()
    login = p.parse_args(["login"])
    assert login.creds == "/app/secrets/oem.json"
    assert login.out == "/data/devices.json"
    imp = p.parse_args(["scenes", "import"])
    assert imp.creds == "/app/secrets/oem.json"
    assert imp.devices == "/data/devices.json"
    assert p.parse_args(["list"]).devices == "/data/devices.json"


def test_defaults_without_env(monkeypatch):
    monkeypatch.delenv("OEM_CREDS", raising=False)
    monkeypatch.delenv("DEVICES_FILE", raising=False)
    login = build_parser().parse_args(["login"])
    assert login.creds == "secrets/oem.json"
    assert login.out == "devices.json"


def test_explicit_flag_wins(monkeypatch):
    monkeypatch.setenv("OEM_CREDS", "/app/secrets/oem.json")
    login = build_parser().parse_args(["login", "--creds", "mine.json"])
    assert login.creds == "mine.json"
