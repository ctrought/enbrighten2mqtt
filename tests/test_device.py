"""LocalDevice error handling, with a fake tinytuya device (no network)."""

import pytest

from enbrighten2mqtt.local import device as D
from enbrighten2mqtt.local.device import DeviceError, DeviceInfo, LocalDevice

EMPTY_REPLY = {"Error": "Unexpected Payload from Device", "Err": "904", "Payload": None}
TIMEOUT = {"Error": "Timeout Waiting for Device", "Err": "902", "Payload": None}


class FakeTuya:
    def __init__(self, reply):
        self.reply = reply

    def status(self):
        return self.reply

    def set_multiple_values(self, dps, nowait=False):
        return self.reply

    def receive(self):
        return self.reply

    def set_socketTimeout(self, s):
        pass


def make_dev(reply):
    dev = LocalDevice(DeviceInfo("id", "1.2.3.4", "key", 3.5))
    dev._dev = FakeTuya(reply)
    dev._connected = True
    return dev


@pytest.mark.parametrize("call", [
    lambda d: d.status(), lambda d: d.set_dp(20, True), lambda d: d.receive()])
def test_empty_reply_keeps_the_session(call):
    dev = make_dev(EMPTY_REPLY)
    assert call(dev) is None
    assert dev.connected


@pytest.mark.parametrize("call", [
    lambda d: d.status(), lambda d: d.set_dp(20, True), lambda d: d.receive()])
def test_real_failure_raises_and_drops_the_session(call):
    dev = make_dev(TIMEOUT)
    with pytest.raises(DeviceError) as e:
        call(dev)
    assert not dev.connected
    assert e.value.code == "902"


def test_idle_receive_is_not_an_error():
    dev = make_dev(None)
    assert dev.receive() is None
    assert dev.connected


def test_receive_delivers_pushed_dps():
    seen = []
    dev = make_dev({"dps": {"20": True}})
    dev.on_dps = seen.append
    dev.receive()
    assert seen == [{"20": True}]


# -- connecting without knowing the protocol version --------------------------

def connect(monkeypatch, replies):
    """Connect to a light giving replies[version], or timing out."""
    class Tuya(FakeTuya):
        def __init__(self, dev_id, ip, key, version):
            super().__init__(replies.get(version, TIMEOUT))

        def __getattr__(self, name):        # socket options
            return lambda *a: None
    monkeypatch.setattr(D.tinytuya, "Device", Tuya)
    dev = LocalDevice(DeviceInfo("id", "1.2.3.4", "key"))
    dev.connect()
    return dev


KEY_ERROR = {"Error": "Check device key or version", "Err": "914", "Payload": None}


def test_connect_finds_the_version(monkeypatch):
    # The wrong version gives a key error too, which means nothing if one works.
    dev = connect(monkeypatch, {3.4: KEY_ERROR, 3.5: {"dps": {}}})
    assert dev.info.version == 3.5


def test_wrong_key_is_told_from_an_unreachable_light(monkeypatch):
    with pytest.raises(DeviceError) as e:
        connect(monkeypatch, {3.4: KEY_ERROR, 3.5: KEY_ERROR})
    assert e.value.code == D.ERR_KEY
    with pytest.raises(DeviceError) as e:
        connect(monkeypatch, {})
    assert e.value.code is None
