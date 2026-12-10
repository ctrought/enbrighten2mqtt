"""Cloud client tests: how the bridge identifies itself when it signs in."""

import os
import stat

from enbrighten2mqtt.cloud import tuya_oem
from enbrighten2mqtt.cloud.tuya_oem import TuyaOemApi, stable_device_id

CREDS = {"client_id": "cid", "hmac_key": "k"}


class FakeSession:
    def __init__(self):
        self.headers = {}
        self.sent = []

    def post(self, url, data, timeout):
        self.sent.append(data)
        return FakeResponse()


class FakeResponse:
    def raise_for_status(self):
        pass

    def json(self):
        return {"success": True, "result": {}}


def test_device_id_is_kept_between_sign_ins(tmp_path):
    devices = str(tmp_path / "devices.json")
    first = stable_device_id(devices)
    assert len(first) == 40 and int(first, 16) >= 0
    assert stable_device_id(devices) == first
    saved = tmp_path / "cloud_device_id"
    assert stat.S_IMODE(os.stat(saved).st_mode) == 0o600


def test_damaged_device_id_is_replaced(tmp_path):
    (tmp_path / "cloud_device_id").write_text("not an id")
    new = stable_device_id(str(tmp_path / "devices.json"))
    assert len(new) == 40 and stable_device_id(str(tmp_path / "devices.json")) == new


def test_unwritable_folder_still_gives_an_id(tmp_path):
    assert len(stable_device_id(str(tmp_path / "missing" / "devices.json"))) == 40


def test_requests_name_the_client_and_reuse_its_id():
    s = FakeSession()
    api = TuyaOemApi(CREDS, session=s, device_id="ab" * 20)
    api._call("x.y", requires_sid=False)
    assert s.sent[0]["deviceId"] == "ab" * 20
    assert s.sent[0]["platform"] == tuya_oem.PLATFORM == "Home Assistant"
