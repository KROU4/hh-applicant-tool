"""Проверка веб-сессии hh.ru по состоянию страницы и смежное в main.py.

На проде `refresh-token` ложно сообщал «сессия истекла»: hh перестал
отдавать строку `login: "`, по которой проверка искала вход. Теперь
решение принимается по `userType` и `account` в `HH-Lux-InitialState`.
"""

from __future__ import annotations

import html
import json
import logging
from http.cookiejar import Cookie

import pytest
import requests

from hh_applicant_tool.main import WEB_SESSION_CHECK_URL, HHApplicantTool
from hh_applicant_tool.operations import test_session
from hh_applicant_tool.utils.cookiejar import HHOnlyCookieJar


def page(state, *, escaped: bool = False) -> str:
    raw = json.dumps(state) if not isinstance(state, str) else state
    if escaped:
        raw = html.escape(raw).replace("&quot;", "&#34;")
    return (
        '<html><body><template id="HH-Lux-InitialState">'
        f"{raw}</template></body></html>"
    )


APPLICANT = {
    "userType": "applicant",
    "account": {"firstName": "Иван", "lastName": "Петров"},
}
ANONYMOUS = {
    "userType": "anonymous",
    "account": {"firstName": None, "lastName": None},
}


class FakeResponse:
    def __init__(self, text: str, status_code: int = 200) -> None:
        self.text = text
        self.status_code = status_code
        self.url = WEB_SESSION_CHECK_URL


class FakeSession:
    def __init__(self, *results) -> None:
        self.results = list(results)
        self.calls: list[tuple[str, dict]] = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def make_tool(*results) -> HHApplicantTool:
    tool = HHApplicantTool.__new__(HHApplicantTool)
    tool.session = FakeSession(*results)
    tool.web_session_retry_delay = 0
    return tool


class TestCheckWebSession:
    def test_applicant_is_logged_in(self):
        tool = make_tool(FakeResponse(page(APPLICANT)))
        assert tool.check_web_session() is True
        url, kwargs = tool.session.calls[0]
        assert url == WEB_SESSION_CHECK_URL
        assert kwargs.get("timeout") == 30

    def test_anonymous_403_is_logged_out(self):
        tool = make_tool(FakeResponse(page(ANONYMOUS), status_code=403))
        assert tool.check_web_session() is False
        # Явный аноним — повторять незачем
        assert len(tool.session.calls) == 1

    def test_escaped_template(self):
        tool = make_tool(FakeResponse(page(APPLICANT, escaped=True)))
        assert tool.check_web_session() is True

    def test_account_without_user_type(self):
        tool = make_tool(FakeResponse(page({"account": {"firstName": "Иван"}})))
        assert tool.check_web_session() is True

    def test_state_without_user_type_and_account_is_unknown(self):
        state = {"account": {"firstName": None}, "other": 1}
        tool = make_tool(FakeResponse(page(state)), FakeResponse(page(state)))
        assert tool.check_web_session() is None
        assert len(tool.session.calls) == 2

    @pytest.mark.parametrize(
        "bad",
        [
            FakeResponse("<html>без шаблона</html>"),
            FakeResponse(page("{битый json")),
            FakeResponse(page("[1, 2]")),
            requests.ConnectionError("сеть упала"),
        ],
        ids=["no-template", "broken-json", "not-dict", "connection-error"],
    )
    def test_failures_give_none_after_two_attempts(self, bad):
        tool = make_tool(bad, bad)
        assert tool.check_web_session() is None
        assert len(tool.session.calls) == 2

    def test_first_attempt_fails_second_succeeds(self):
        tool = make_tool(
            requests.ConnectionError("сеть упала"),
            FakeResponse(page(APPLICANT)),
        )
        assert tool.check_web_session() is True


class TestInitialState:
    def test_parses_escaped_template(self):
        text = page({"userType": "applicant"}, escaped=True)
        assert "&#34;" in text
        assert HHApplicantTool._initial_state(text) == {"userType": "applicant"}

    def test_none_without_template(self):
        assert HHApplicantTool._initial_state("<html></html>") is None

    def test_none_on_broken_json(self):
        assert HHApplicantTool._initial_state(page("{oops")) is None

    def test_parse_redirect_config_still_checks_code_and_auth(self):
        from hh_applicant_tool.main import Error

        tool = HHApplicantTool.__new__(HHApplicantTool)
        ok_state = {"redirectConfig": {}, **APPLICANT}
        assert tool.parse_redirect_config(FakeResponse(page(ok_state))) == ok_state
        with pytest.raises(Error):
            tool.parse_redirect_config(FakeResponse(page(ok_state), status_code=403))
        with pytest.raises(Error):
            tool.parse_redirect_config(FakeResponse(page("{oops")))
        with pytest.raises(Error, match="Авторизация истекла"):
            tool.parse_redirect_config(
                FakeResponse(page({"redirectConfig": {}, **ANONYMOUS}))
            )


def make_cookie(name: str, value: str) -> Cookie:
    return Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain=".hh.ru",
        domain_specified=True,
        domain_initial_dot=True,
        path="/",
        path_specified=True,
        secure=False,
        expires=None,
        discard=True,
        comment=None,
        comment_url=None,
        rest={},
        rfc2109=False,
    )


def test_xsrf_token_follows_cookie_changes():
    tool = HHApplicantTool.__new__(HHApplicantTool)
    jar = HHOnlyCookieJar()
    jar.set_cookie(make_cookie("_xsrf", "OLD"))
    tool.session = requests.Session()
    tool.session.cookies = jar
    assert tool.xsrf_token == "OLD"
    # Слияние кук при сохранении могло принести чужую куку _xsrf
    jar.set_cookie(make_cookie("_xsrf", "NEW"))
    assert tool.xsrf_token == "NEW"


def test_broken_cookies_file_does_not_break_session(tmp_path, caplog):
    (tmp_path / "cookies.txt").write_text(
        "# Netscape HTTP Cookie File\n"
        ".hh.ru\tTRUE\t/\tFALSE\t2000000000\tgood\t1\n"
        "битая строка\n",
        encoding="utf-8",
    )
    tool = HHApplicantTool.__new__(HHApplicantTool)
    tool.config_dir = tmp_path
    tool.profile_id = None
    tool.proxy_url = None

    with caplog.at_level(logging.WARNING):
        session = tool.session

    # Частично загруженное не остаётся
    assert list(session.cookies) == []
    assert any("куки" in r.getMessage() for r in caplog.records)


class TestTestSessionOperation:
    @staticmethod
    def run(result):
        class Tool:
            def check_web_session(self):
                return result

        return test_session.Operation().run(Tool(), None)

    def test_active(self, capsys):
        self.run(True)
        assert "✅ Сессия сайта hh.ru активна" in capsys.readouterr().out

    def test_logged_out(self, capsys, caplog):
        self.run(False)
        assert capsys.readouterr().out == ""
        assert any("Вы не авторизованы" in r.getMessage() for r in caplog.records)

    def test_unknown(self, capsys, caplog):
        self.run(None)
        assert capsys.readouterr().out == ""
        assert any(
            "Не удалось проверить сессию" in r.getMessage() for r in caplog.records
        )
