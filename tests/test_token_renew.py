"""Обновление токена API под межпроцессной блокировкой.

refresh-токен одноразовый, а `config.json` делят несколько процессов:
процесс должен брать с диска токен, который уже обновил сосед, и тратить
refresh-токен только под блокировкой, сразу записывая результат.
"""

from __future__ import annotations

import json
import time
from unittest.mock import MagicMock

import pytest
import requests

from hh_applicant_tool import main as main_module
from hh_applicant_tool.api import client as client_module
from hh_applicant_tool.api import errors
from hh_applicant_tool.main import HHApplicantTool
from hh_applicant_tool.utils import Config

NOW = int(time.time())
LIVE = NOW + 3600
LATER = NOW + 7200
EXPIRED = NOW - 60
OLDER_EXPIRED = NOW - 3600


def token(access: str, refresh: str, expires: int) -> dict:
    return {
        "access_token": access,
        "refresh_token": refresh,
        "access_expires_at": expires,
    }


def make_tool(tmp_path, ours: dict, disk: dict | None = None):
    Config(tmp_path / "config.json").save(token=disk or ours)
    tool = HHApplicantTool()
    tool.config_dir = tmp_path
    tool.profile_id = None
    client = client_module.ApiClient(
        access_token=ours["access_token"],
        refresh_token=ours["refresh_token"],
        access_expires_at=ours["access_expires_at"],
        session=requests.Session(),
    )
    client.refresh_calls = []

    def fake_refresh():
        client.refresh_calls.append(client.refresh_token)
        client.handle_access_token(
            token(f"USER_new_{len(client.refresh_calls)}", "R_new", LATER)
        )

    client.refresh_access_token = fake_refresh
    tool.__dict__["api_client"] = client
    # Снимок конфига в памяти — как у процесса, который стартовал с `ours`
    tool.__dict__["config"] = Config(tmp_path / "config.json")
    tool.config["token"] = dict(ours)
    return tool, client


def disk_token(tmp_path) -> dict:
    return json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))["token"]


def test_takes_later_live_token_from_disk(tmp_path):
    disk = token("USER_disk", "R_disk", LATER)
    tool, client = make_tool(tmp_path, token("USER_old", "R_old", LIVE), disk)

    assert tool.renew_token() is True
    assert client.access_token == "USER_disk"
    assert client.refresh_token == "R_disk"
    assert client.refresh_calls == []
    # save_token в конце процесса не перепишет файл старым
    assert tool.save_token() is False


def test_ignores_disk_token_with_earlier_expiry(tmp_path):
    # Сразу после входа свежий токен в памяти, а на диске ещё старый
    disk = token("USER_disk", "R_disk", NOW + 60)
    tool, client = make_tool(tmp_path, token("USER_ours", "R_ours", LIVE), disk)

    assert tool.renew_token() is False
    assert client.access_token == "USER_ours"
    assert client.refresh_calls == []


def test_refreshes_expired_token_and_saves_before_return(tmp_path):
    ours = token("USER_old", "R_old", EXPIRED)
    tool, client = make_tool(tmp_path, ours)

    assert tool.renew_token() is True
    assert client.refresh_calls == ["R_old"]
    assert disk_token(tmp_path) == token("USER_new_1", "R_new", LATER)


def test_takes_later_expired_disk_token_and_refreshes_it(tmp_path):
    disk = token("USER_disk", "R_disk", EXPIRED)
    tool, client = make_tool(tmp_path, token("USER_old", "R_old", OLDER_EXPIRED), disk)

    assert tool.renew_token() is True
    # Тратится refresh-токен с диска, а не наш (его уже потратил сосед)
    assert client.refresh_calls == ["R_disk"]
    assert disk_token(tmp_path)["access_token"] == "USER_new_1"


def test_live_matching_token_is_not_changed(tmp_path):
    tool, client = make_tool(tmp_path, token("USER_ours", "R_ours", LIVE))
    assert tool.renew_token() is False
    assert client.refresh_calls == []


class NotLocked:
    def __init__(self, *args, **kwargs) -> None:
        self.locked = False

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        pass


def test_no_refresh_without_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(main_module, "FileLock", NotLocked)
    tool, client = make_tool(tmp_path, token("USER_old", "R_old", EXPIRED))

    assert tool.renew_token() is False
    assert client.refresh_calls == []


def test_token_changed_by_other_thread_while_waiting(tmp_path, monkeypatch):
    tool, client = make_tool(tmp_path, token("USER_old", "R_old", EXPIRED))

    class OtherThreadRefreshes(NotLocked):
        def __enter__(self):
            self.locked = True
            client.handle_access_token(token("USER_thread", "R_thread", LIVE))
            return self

    monkeypatch.setattr(main_module, "FileLock", OtherThreadRefreshes)

    assert tool.renew_token() is True
    assert client.access_token == "USER_thread"
    assert client.refresh_calls == []


def test_api_client_gets_token_renewer(tmp_path):
    Config(tmp_path / "config.json").save(token=token("USER_a", "R_a", LIVE))
    tool = HHApplicantTool()
    tool.config_dir = tmp_path
    tool.profile_id = None
    tool.api_delay = None
    tool.user_agent = "ua"
    tool.captcha_auto = None
    tool.proxy_url = None
    assert tool.api_client.token_renewer == tool.renew_token


def forbidden() -> errors.Forbidden:
    return errors.Forbidden(MagicMock(status_code=403), {})


def make_client(monkeypatch, outcomes, **kwargs):
    calls = []

    def fake_request(self, *args, **kw):
        calls.append(args)
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(client_module.BaseClient, "request", fake_request)
    client = client_module.ApiClient(
        access_token="USER_x",
        refresh_token="R_x",
        access_expires_at=LIVE,
        session=requests.Session(),
        **kwargs,
    )
    return client, calls


class TestRequestWithRenewer:
    def test_retries_once_after_renew(self, monkeypatch):
        renewer = MagicMock(return_value=True)
        client, calls = make_client(
            monkeypatch, [forbidden(), {"ok": 1}], token_renewer=renewer
        )
        assert client.get("/me") == {"ok": 1}
        assert len(calls) == 2
        renewer.assert_called_once()

    def test_forbidden_when_renewer_says_no(self, monkeypatch):
        renewer = MagicMock(return_value=False)
        client, calls = make_client(monkeypatch, [forbidden()], token_renewer=renewer)
        with pytest.raises(errors.Forbidden):
            client.get("/me")
        assert len(calls) == 1

    def test_no_third_attempt(self, monkeypatch):
        renewer = MagicMock(return_value=True)
        client, calls = make_client(
            monkeypatch, [forbidden(), forbidden()], token_renewer=renewer
        )
        with pytest.raises(errors.Forbidden):
            client.get("/me")
        assert len(calls) == 2
        renewer.assert_called_once()

    def test_without_renewer_old_behaviour(self, monkeypatch):
        # Токен жив — Forbidden пробрасывается без обновления
        client, calls = make_client(monkeypatch, [forbidden()])
        client.refresh_access_token = MagicMock()
        with pytest.raises(errors.Forbidden):
            client.get("/me")
        client.refresh_access_token.assert_not_called()

        # Токен истёк — обновление по своим часам и повтор
        client, calls = make_client(monkeypatch, [forbidden(), {"ok": 1}])
        client.access_expires_at = EXPIRED
        client.refresh_access_token = MagicMock()
        assert client.get("/me") == {"ok": 1}
        client.refresh_access_token.assert_called_once()


def test_handle_access_token_skips_none():
    client = client_module.ApiClient(
        access_token="USER_a",
        refresh_token="R_a",
        access_expires_at=LIVE,
        session=requests.Session(),
    )
    client.handle_access_token(
        {"access_token": "USER_b", "refresh_token": None, "access_expires_at": LATER}
    )
    assert client.access_token == "USER_b"
    assert client.refresh_token == "R_a"
    assert client.access_expires_at == LATER


def test_save_cookies_runs_when_save_token_fails(caplog):
    tool = HHApplicantTool.__new__(HHApplicantTool)
    saved = []

    def broken_save_token():
        raise OSError("диск полон")

    tool.save_token = broken_save_token
    tool.save_cookies = lambda: saved.append(True)
    tool.operation_run = lambda tool, args: 0

    assert tool._run_operation(None) == 0
    assert saved == [True]
    assert any("диск полон" in r.getMessage() for r in caplog.records)
