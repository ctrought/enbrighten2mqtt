"""Cloud client tests: how the bridge identifies itself, and the device list."""

import os
import stat

import pytest

from enbrighten2mqtt.cloud import tuya_oem
from enbrighten2mqtt.cloud.tuya_oem import (TuyaOemApi, TuyaOemError, save_devices,
                                            stable_device_id)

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


# -- device list --------------------------------------------------------------

LIST, LOCAL_LIST, DASHBOARD = (a for a, _, _ in TuyaOemApi._DEVICE_LIST_APIS)


def api_with(answers, homes=(1,)):
    """An API whose list calls return answers[(home, action)], or fail."""
    api = TuyaOemApi(CREDS)

    def call(action, version="1.0", data=None, **kw):
        if action == "m.life.home.space.list":
            return [{"gid": h} for h in homes]
        home = data.get("gid") or data.get("homeId")
        if (home, action) not in answers:
            raise TuyaOemError(f"{action}: SYSTEM_ERROR")
        return answers[home, action]
    api._call = call
    return api


def test_outage_isnt_an_empty_account():
    with pytest.raises(TuyaOemError):
        api_with({}).devices()


def test_one_empty_answer_is_an_empty_account():
    assert api_with({(1, LOCAL_LIST): []}).devices() == []
    assert api_with({}, homes=()).devices() == []


def test_later_list_api_is_used_when_the_first_fails():
    api = api_with({(1, DASHBOARD): {"list": [{"devId": "eb1", "localKey": "k"}]}})
    assert [d.dev_id for d in api.devices()] == ["eb1"]


def test_a_failed_home_doesnt_hide_the_others(caplog):
    api = api_with({(2, LIST): [{"devId": "eb2", "localKey": "k"}]}, homes=(1, 2))
    assert [d.dev_id for d in api.devices()] == ["eb2"]
    assert "one of the account's homes" in caplog.text


def test_empty_list_is_never_saved(tmp_path):
    p = tmp_path / "devices.json"
    save_devices([], str(p))
    assert not p.exists()
    p.write_text("[1]")
    save_devices([], str(p))
    assert p.read_text() == "[1]"
