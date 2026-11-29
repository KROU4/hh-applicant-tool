from __future__ import annotations

import pytest

from hh_applicant_tool.operations import refresh_token


class FakeClient:
    def __init__(self, expired: bool) -> None:
        self.expired = expired

    @property
    def is_access_expired(self) -> bool:
        return self.expired


def make_tool(session: bool | None, *, expired: bool = False, renewed: bool = True):
    class Tool:
        api_client = FakeClient(expired)
        renew_calls = 0

        def check_web_session(self):
            return session

        def renew_token(self):
            Tool.renew_calls += 1
            if renewed:
                self.api_client.expired = False
            return renewed

    return Tool()


def test_marker_only_when_logged_out(capsys):
    refresh_token.Operation._check_web_session(make_tool(False))
    assert refresh_token.WEB_SESSION_EXPIRED_MARKER in capsys.readouterr().out


@pytest.mark.parametrize("session", [True, None])
def test_no_marker_when_logged_in_or_unknown(capsys, session):
    refresh_token.Operation._check_web_session(make_tool(session))
    assert refresh_token.WEB_SESSION_EXPIRED_MARKER not in capsys.readouterr().out


def test_marker_text_is_stable():
    # По этой строке бот предлагает войти по коду
    assert refresh_token.WEB_SESSION_EXPIRED_MARKER == "🔑 Сессия сайта hh.ru истекла"


def test_live_token_is_not_renewed(capsys):
    tool = make_tool(True)
    assert refresh_token.Operation().run(tool, None) == 2
    assert tool.renew_calls == 0
    assert "не истек" in capsys.readouterr().out


def test_expired_token_is_renewed(capsys):
    tool = make_tool(True, expired=True)
    assert refresh_token.Operation().run(tool, None) is None
    assert tool.renew_calls == 1
    assert "✅ Токен успешно обновлен." in capsys.readouterr().out


def test_renew_failure(capsys):
    tool = make_tool(False, expired=True, renewed=False)
    assert refresh_token.Operation().run(tool, None) == 1
    out = capsys.readouterr().out
    assert "⚠️ Токен не был обновлен!" in out
    # Как и раньше: при неудаче обновления сессию сайта не проверяем
    assert refresh_token.WEB_SESSION_EXPIRED_MARKER not in out
