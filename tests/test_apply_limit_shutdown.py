"""Deterministic tests for two apply fixes:

1. --max-responses is actually enforced in the apply loop.
2. Ctrl+C (SIGINT) triggers graceful shutdown, not a raw traceback.

These tests avoid live hh.ru credentials — they mock the network/API layer,
so they run in any environment (the real /me and /resumes/mine calls return
403 here because the HH token is server-rejected, unrelated to the code).
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

from hh_applicant_tool.operations.apply_vacancies import Operation


def _make_vacancy(i: int) -> dict:
    return {
        "id": str(i),
        "name": f"Vacancy {i}",
        "alternate_url": f"https://hh.ru/vacancy/{i}",
        "employer": {},  # no employer id -> no profile fetch
        "snippet": {},
    }


def _make_operation(max_responses: int = 5) -> Operation:
    op = Operation()
    op.vacancy_fetch_delay = (0.0, 0.0)
    op.apply_interval = (0.0, 0.0)
    # Namespace-like args used by _apply_resume.
    # NOTE: `args` is a read-only property backed by `_args` (set in run()).
    op._args = SimpleNamespace(
        skip_tests=False,
        send_email=False,
        letter_file=None,
        use_ai=False,
        system_prompt="",
        ai_rate_limit=0,
    )
    op.max_responses = max_responses
    op.dry_run = False
    op.ai_filter = None
    op.vacancy_filter_ai = None
    op.excluded_filter = None
    op.cover_letter = "hello"
    op.force_message = False
    op.send_email = False
    op.json_decoder = __import__(
        "hh_applicant_tool.utils.json",
        fromlist=["JSONDecoder"],
    ).JSONDecoder()

    # Mocked tool with a storage that no-ops saves
    tool = MagicMock()
    tool.storage.vacancies.save.return_value = None
    tool.storage.vacancy_contacts.save.return_value = None
    tool.storage.employers.save.return_value = None
    tool.storage.skipped_vacancies.find.return_value = []
    tool.storage.negotiations.save.return_value = None
    op.tool = tool

    # Each post returns empty dict -> assert res == {} passes, applied_count++.
    # `api_client` is a read-only property returning `tool.api_client`.
    op.tool.api_client = MagicMock()
    op.tool.api_client.post.return_value = {}
    return op


class TestMaxResponses:
    def test_loop_stops_after_max_responses(self):
        """With --max-responses 5 and 20 vacancies, only 5 are applied."""
        op = _make_operation(max_responses=5)
        total = 20
        op._get_vacancies = lambda resume_id=None: iter(
            _make_vacancy(i) for i in range(total)
        )

        resume = {"id": "r1", "title": "Dev", "alternate_url": "u"}
        user = {"first_name": "A", "last_name": "B", "email": "a@b.c", "phone": ""}
        op._apply_resume(resume=resume, user=user, seen_employers=set())

        assert op.tool.api_client.post.call_count == 5

    def test_no_limit_means_no_early_stop(self):
        """Without max-responses, all vacancies are attempted."""
        op = _make_operation(max_responses=0)
        total = 8
        op._get_vacancies = lambda resume_id=None: iter(
            _make_vacancy(i) for i in range(total)
        )

        resume = {"id": "r1", "title": "Dev", "alternate_url": "u"}
        user = {"first_name": "A", "last_name": "B", "email": "a@b.c", "phone": ""}
        op._apply_resume(resume=resume, user=user, seen_employers=set())

        assert op.tool.api_client.post.call_count == total


class TestGracefulShutdown:
    def test_cancel_event_stops_loop_between_vacancies(self):
        """Setting _cancel_event gracefully halts the loop (UI + new CLI path)."""
        op = _make_operation(max_responses=0)
        cancel_event = threading.Event()
        op._cancel_event = cancel_event

        applied = []

        def fake_get(resume_id=None):
            for i in range(20):
                applied.append(i)
                if i == 2:
                    cancel_event.set()
                yield _make_vacancy(i)

        op._get_vacancies = fake_get
        resume = {"id": "r1", "title": "Dev", "alternate_url": "u"}
        user = {"first_name": "A", "last_name": "B", "email": "a@b.c", "phone": ""}
        op._apply_resume(resume=resume, user=user, seen_employers=set())

        # The cancel event yields the first 3, then the loop must break
        assert len(applied) == 3
        assert op.tool.api_client.post.call_count <= 3


class TestMaxResponsesAcrossResumes:
    def test_limit_is_shared_by_all_resumes(self):
        """--max-responses 5 при двух резюме — всего 5 откликов, а не 10."""
        op = _make_operation(max_responses=5)
        op._get_vacancies = lambda resume_id=None: iter(
            _make_vacancy(f"{resume_id}-{i}") for i in range(20)
        )
        user = {"first_name": "A", "last_name": "B", "email": "a@b.c", "phone": ""}

        for rid in ("r1", "r2"):
            resume = {"id": rid, "title": "Dev", "alternate_url": "u"}
            op._apply_resume(resume=resume, user=user, seen_employers=set())

        assert op.tool.api_client.post.call_count == 5
        assert op.total_applied == 5


class TestCoverLetterPrompt:
    def test_prompt_has_vacancy_and_resume_but_no_contacts(self):
        op = _make_operation()
        op.message_prompt = "Напиши письмо."
        op.letter_contact = "https://t.me/krou4"
        op._resume_analysis_cache = {}
        op.api_client.get.side_effect = lambda url, *a, **k: (
            {
                "description": "<p>Строить <b>RAG</b> и AI-агентов</p>",
                "key_skills": [{"name": "LLM"}, {"name": "Python"}],
            }
            if url.startswith("/vacancies/")
            else {
                "title": "Senior AI Engineer",
                "skill_set": ["RAG", "FastAPI"],
                "experience": [
                    {"company": "Хэппи ИИ", "position": "AI Engineer",
                     "start": "2024-01-01", "description": "LLM-оркестрация"}
                ],
            }
        )
        placeholders = {
            "vacancy_name": "AI Engineer", "employer_name": "Лайфтех",
            "resume_title": "Senior AI Engineer", "resume_url": "https://hh.ru/resume/x",
            "first_name": "Дмитрий", "last_name": "В", "phone": "375000", "email": "a@b.c",
        }
        prompt = op._build_cover_letter_prompt(
            {"id": "1", "name": "AI Engineer"}, {"id": "r1"}, placeholders
        )
        assert "Строить RAG и AI-агентов" in prompt
        assert "Ключевые навыки: LLM, Python" in prompt
        assert "Хэппи ИИ" in prompt and "LLM-оркестрация" in prompt
        assert "https://t.me/krou4" in prompt
        for secret in ("375000", "a@b.c", "https://hh.ru/resume/x"):
            assert secret not in prompt

    def test_contact_is_appended_when_model_forgets_it(self):
        op = _make_operation()
        op.letter_contact = "https://t.me/krou4"
        assert op._finalize_letter("Добрый день! Текст.").endswith(
            "Жду обратной связи в Telegram: https://t.me/krou4"
        )
        kept = "Добрый день! Пишите: https://t.me/krou4"
        assert op._finalize_letter(kept) == kept


class TestIncludedFilter:
    def test_vacancies_without_keywords_are_skipped_not_blacklisted(self):
        op = _make_operation(max_responses=0)
        op.included_filter = r"llm|rag"
        vacancies = [
            {**_make_vacancy(1), "name": "LLM Engineer"},
            {**_make_vacancy(2), "name": "Java QA"},
            {**_make_vacancy(3), "name": "Python dev"},
        ]
        descriptions = {
            "/vacancies/2": {"description": "<p>Тестирование на Java</p>"},
            "/vacancies/3": {"description": "<p>Строим <b>RAG</b></p>"},
        }
        op.tool.api_client.get.side_effect = lambda url, *a, **k: descriptions.get(url, {})
        op._get_vacancies = lambda resume_id=None: iter(vacancies)

        resume = {"id": "r1", "title": "Dev", "alternate_url": "u"}
        user = {"first_name": "A", "last_name": "B", "email": "a@b.c", "phone": ""}
        op._apply_resume(resume=resume, user=user, seen_employers=set())

        applied = [c.args[0] for c in op.tool.api_client.post.call_args_list]
        assert len(applied) == 2
        # Без совпадения — просто пропуск, не чёрный список hh
        assert not op.tool.api_client.put.called


class TestDryRun:
    def test_dry_run_prints_letters_and_respects_limit(self, capsys):
        op = _make_operation(max_responses=2)
        op.dry_run = True
        op.force_message = True
        op.cover_letter_ai = None
        op._get_vacancies = lambda resume_id=None: iter(
            _make_vacancy(i) for i in range(10)
        )
        resume = {"id": "r1", "title": "Dev", "alternate_url": "u"}
        user = {"first_name": "A", "last_name": "B", "email": "a@b.c", "phone": ""}
        op._apply_resume(resume=resume, user=user, seen_employers=set())

        out = capsys.readouterr().out
        assert out.count("🧪 Тест: откликнулся бы на") == 2
        assert "--- письмо ---" in out and "=== конец ===" in out
        assert not op.tool.api_client.post.called


def test_finalize_letter_strips_markdown():
    op = _make_operation()
    op.letter_contact = ""
    text = "## Опыт\n**LLM в проде.** Делал __RAG__.\n* пункт"
    assert op._finalize_letter(text) == "Опыт\nLLM в проде. Делал RAG.\n* пункт"


class TestExcludedAndNetworkErrors:
    def test_excluded_uses_api_and_network_error_skips_only_one_vacancy(self):
        import requests

        op = _make_operation(max_responses=0)
        op.excluded_filter = r"php"

        def api_get(url, *a, **k):
            if url == "/vacancies/2":
                return {"description": "<p>Нужен PHP</p>"}
            if url == "/vacancies/3":
                raise requests.ConnectionError("сеть упала")
            return {"description": "Python"}

        op.tool.api_client.get.side_effect = api_get
        op._get_vacancies = lambda resume_id=None: iter(_make_vacancy(i) for i in range(1, 5))

        resume = {"id": "r1", "title": "Dev", "alternate_url": "u"}
        user = {"first_name": "A", "last_name": "B", "email": "a@b.c", "phone": ""}
        op._apply_resume(resume=resume, user=user, seen_employers=set())

        # 1 и 4 — отклик; 2 — стоп-слово из API; 3 — сетевая ошибка, но прогон жив
        assert op.tool.api_client.post.call_count == 2
        assert not op.tool.session.get.called


class TestCaptchaPause:
    def test_captcha_pauses_run_without_marking_vacancies_skipped(self, capsys):
        from hh_applicant_tool.api.errors import CaptchaRequired

        op = _make_operation(max_responses=0)
        op.included_filter = r"llm"
        op.tool.handle_captcha.return_value = False

        def api_get(url, *a, **k):
            if url == "/vacancies/2":
                raise CaptchaRequired(MagicMock(), {"errors": [{"value": "captcha_required", "captcha_url": "https://hh.ru/account/captcha"}]})
            return {"description": "LLM"}

        op.tool.api_client.get.side_effect = api_get
        op._get_vacancies = lambda resume_id=None: iter(_make_vacancy(i) for i in range(1, 6))
        resume = {"id": "r1", "title": "Dev", "alternate_url": "u"}
        user = {"first_name": "A", "last_name": "B", "email": "a@b.c", "phone": ""}
        op._apply_resume(resume=resume, user=user, seen_employers=set())

        assert op.captcha_paused
        assert op.tool.api_client.post.call_count == 1  # только вакансия 1
        assert not op.tool.storage.skipped_vacancies.save.called
        assert "hh запросил капчу" in capsys.readouterr().out

    def test_solved_captcha_retries_the_same_vacancy(self, monkeypatch, capsys):
        from hh_applicant_tool.api.errors import CaptchaRequired

        from hh_applicant_tool.operations import apply_vacancies

        monkeypatch.setattr(apply_vacancies.time, "sleep", lambda s: None)
        op = _make_operation(max_responses=0)
        op.captcha_cooldown = (0.0, 0.0)
        op._solve_captcha_with_ai = MagicMock(return_value=True)
        op.tool.api_client.post.side_effect = [CaptchaRequired(MagicMock(), {
            "errors": [{"value": "captcha_required", "captcha_url": "https://hh.ru/account/captcha"}]
        }), {}]
        op._get_vacancies = lambda resume_id=None: iter([_make_vacancy(1)])
        resume = {"id": "r1", "title": "Dev", "alternate_url": "u"}
        user = {"first_name": "A", "last_name": "B", "email": "a@b.c", "phone": ""}
        op._apply_resume(resume=resume, user=user, seen_employers=set())

        # капча решена — вакансия повторена, а не потеряна
        assert op.tool.api_client.post.call_count == 2
        assert "после капчи" in capsys.readouterr().out

    def test_failed_captcha_retry_pauses_run(self, tmp_path):
        from hh_applicant_tool.api.errors import CaptchaRequired

        op = _make_operation(max_responses=0)
        op.tool.config_path = tmp_path
        op.captcha_cooldown = (0.0, 0.0)
        op._solve_captcha_with_ai = MagicMock(return_value=True)
        op.tool.api_client.post.side_effect = CaptchaRequired(MagicMock(), {
            "errors": [{"value": "captcha_required", "captcha_url": "https://hh.ru/account/captcha"}]
        })
        op._get_vacancies = lambda resume_id=None: iter([_make_vacancy(1)])
        resume = {"id": "r1", "title": "Dev", "alternate_url": "u"}
        user = {"first_name": "A", "last_name": "B", "email": "a@b.c", "phone": ""}
        from hh_applicant_tool.utils import hhcaptcha

        hhcaptcha.pending_path(tmp_path).write_text("{}", encoding="utf-8")
        op._apply_resume(resume=resume, user=user, seen_employers=set())

        assert op.captcha_paused

    def test_vacancy_is_fetched_once_per_run(self):
        op = _make_operation(max_responses=0)
        op.included_filter = r"llm"
        op.excluded_filter = r"php"
        op.tool.api_client.get.return_value = {"description": "LLM"}
        assert op._is_included(_make_vacancy(7))
        assert not op._is_excluded(_make_vacancy(7))
        urls = [c.args[0] for c in op.tool.api_client.get.call_args_list]
        assert urls.count("/vacancies/7") == 1


def test_vacancy_is_dropped_from_cache_after_processing():
    op = _make_operation(max_responses=0)
    op.included_filter = r"llm"
    op.tool.api_client.get.return_value = {"description": "LLM"}
    op._get_vacancies = lambda resume_id=None: iter(_make_vacancy(i) for i in range(1, 4))
    resume = {"id": "r1", "title": "Dev", "alternate_url": "u"}
    user = {"first_name": "A", "last_name": "B", "email": "a@b.c", "phone": ""}
    op._apply_resume(resume=resume, user=user, seen_employers=set())
    assert op.tool.api_client.post.call_count == 3
    assert op.__dict__.get("_vacancy_cache", {}) == {}


def test_title_search_checks_keywords_without_opening_vacancy():
    op = _make_operation(max_responses=0)
    op.included_filter = r"llm"
    op.search_field = ["name"]
    assert op._is_included({**_make_vacancy(1), "name": "LLM Engineer"})
    assert not op._is_included({**_make_vacancy(2), "name": "Менеджер по продажам"})
    assert not op.tool.api_client.get.called



def test_sent_responses_are_timestamped(tmp_path):
    op = _make_operation(max_responses=3)
    op.tool.config_path = tmp_path
    op._get_vacancies = lambda resume_id=None: iter(_make_vacancy(i) for i in range(10))
    resume = {"id": "r1", "title": "Dev", "alternate_url": "u"}
    user = {"first_name": "A", "last_name": "B", "email": "a@b.c", "phone": ""}
    op._apply_resume(resume=resume, user=user, seen_employers=set())
    assert len((tmp_path / "sent_times.txt").read_text().split()) == 3


def test_vacancy_sources_priority_and_dedup():
    op = _make_operation(max_responses=0)
    op.search = "llm"
    op.search_field = ["name"]
    op.area = None
    op.recommended_first = True
    op.priority_area = ["16"]
    op.total_pages = 1
    calls = []

    def api_get(url, params, *a, **k):
        calls.append((url, params))
        if "similar_vacancies" in url:
            items = [{"id": "1"}, {"id": "2"}]
        elif params.get("area") == ["16"]:
            items = [{"id": "2"}, {"id": "3"}]
        else:
            items = [{"id": "3"}, {"id": "4"}]
        return {"items": items, "found": len(items), "pages": 1}

    op.tool.api_client.get.side_effect = api_get
    op._get_search_params = lambda page: {"page": page, "text": "llm", "search_field": ["name"]}
    ids = [v["id"] for v in op._get_vacancies(resume_id="r1")]

    assert ids == ["1", "2", "3", "4"]
    # Рекомендации: сначала регион, затем остальные регионы
    assert calls[0][0] == "/resumes/r1/similar_vacancies"
    assert "text" not in calls[0][1] and "search_field" not in calls[0][1]
    assert calls[0][1]["area"] == ["16"]
    assert calls[1][0] == "/resumes/r1/similar_vacancies"
    assert "text" not in calls[1][1] and "area" not in calls[1][1]
    assert calls[2][1]["area"] == ["16"] and calls[2][1]["text"] == "llm"
    assert "area" not in calls[3][1] and calls[3][1]["text"] == "llm"



def test_other_countries_remote_only_and_recommendations_in_region():
    op = _make_operation(max_responses=0)
    op.search = "llm"
    op.area = None
    op.recommended_first = True
    op.priority_area = ["16"]
    op.other_areas = "remote"
    op.total_pages = 1
    calls = []

    def api_get(url, params, *a, **k):
        calls.append((url, dict(params)))
        return {"items": [], "found": 0, "pages": 1}

    op.tool.api_client.get.side_effect = api_get
    op._get_search_params = lambda page: {"page": page, "text": "llm"}
    list(op._get_vacancies(resume_id="r1"))
    assert calls[0][0].endswith("similar_vacancies") and calls[0][1]["area"] == ["16"]
    # Рекомендации из других стран — тоже только удалёнка
    assert calls[1][0].endswith("similar_vacancies")
    assert calls[1][1]["work_format"] == ["REMOTE"] and "area" not in calls[1][1]
    assert calls[2][1]["area"] == ["16"]
    assert calls[3][1]["work_format"] == ["REMOTE"] and "area" not in calls[3][1]

    calls.clear()
    op.other_areas = "none"
    list(op._get_vacancies(resume_id="r1"))
    assert len(calls) == 2


def test_title_search_ignores_keywords_in_snippet():
    op = _make_operation(max_responses=0)
    op.included_filter = r"python|\bml"
    op.search_field = ["name"]
    assistant = {
        **_make_vacancy(1),
        "name": "Ассистент Помощник",
        "snippet": {"requirement": "Знание Python и ML", "responsibility": ""},
    }
    assert not op._is_included(assistant)
    assert op._is_included({**_make_vacancy(2), "name": "ML-инженер"})


def test_title_conditions_do_not_see_company_name():
    op = _make_operation(max_responses=0)
    op.search_field = ["name"]
    op.excluded_filter = r"сбер|^(?!(?=.*engineer)(?=.*\bai\b)).*(маркетинг|аналитик)"

    def vacancy(name, employer):
        return {**_make_vacancy(1), "name": name, "employer": {"name": employer}}

    # «маркетинг» в названии компании не отсекает разработчика
    assert not op._is_excluded(vacancy("Python Developer", "Продажи B2B, маркетинг"))
    # а в названии вакансии без AI-инженерии — отсекает
    assert op._is_excluded(vacancy("Маркетинг-менеджер", "Ромашка"))
    assert not op._is_excluded(vacancy("AI Engineer (маркетинг)", "Ромашка"))
    # Простые стоп-слова по-прежнему ловят и компанию
    assert op._is_excluded(vacancy("Python Developer", "СберТех"))


def test_page_load_survives_connection_drop(monkeypatch):
    import requests

    from hh_applicant_tool.operations import apply_vacancies

    monkeypatch.setattr(apply_vacancies.time, "sleep", lambda s: None)
    op = _make_operation(max_responses=0)
    page = {"items": [], "found": 0, "pages": 1}
    op.tool.api_client.get.side_effect = [requests.ConnectionError("Remote end closed"), page]
    assert op._get_page("/vacancies", {}) == page

    op.tool.api_client.get.side_effect = requests.ConnectionError("down")
    try:
        op._get_page("/vacancies", {})
    except requests.ConnectionError:
        pass
    else:
        raise AssertionError("после всех попыток ошибка должна дойти до прогона")


def test_rejected_test_vacancy_is_remembered_and_not_retried():
    from hh_applicant_tool.operations.apply_vacancies import APPLY_FAILED_REASON

    op = _make_operation(max_responses=0)
    vacancy = {**_make_vacancy(7), "has_test": True}
    op._solve_vacancy_test = MagicMock(
        return_value={"error": "change-resume-visibility-denied", "_http_status": 400}
    )
    op._get_vacancies = lambda resume_id=None: iter([vacancy])
    resume = {"id": "r1", "title": "Dev", "alternate_url": "u"}
    user = {"first_name": "A", "last_name": "B", "email": "a@b.c", "phone": ""}
    op._apply_resume(resume=resume, user=user, seen_employers=set())
    saved = op.tool.storage.skipped_vacancies.save.call_args.args[0]
    assert saved["vacancy_id"] == "7" and saved["reason"] == APPLY_FAILED_REASON

    # Следующий прогон: отметка есть — ни письма, ни запроса к hh
    op._solve_vacancy_test.reset_mock()
    op.tool.storage.skipped_vacancies.find.return_value = [saved]
    op._get_vacancies = lambda resume_id=None: iter([vacancy])
    op._apply_resume(resume=resume, user=user, seen_employers=set())
    assert not op._solve_vacancy_test.called


def test_only_permanent_hh_errors_block_vacancy():
    from hh_applicant_tool.operations.apply_vacancies import is_permanent_apply_error

    assert is_permanent_apply_error(400, "change-resume-visibility-denied")
    assert not is_permanent_apply_error(400, "too-long-letter")
    assert not is_permanent_apply_error(403, "forbidden")
    assert not is_permanent_apply_error(429, "too-many-requests")
    assert not is_permanent_apply_error(400, None)
    assert not is_permanent_apply_error(None, "x")


def test_applies_are_spaced_out(monkeypatch):
    from hh_applicant_tool.operations import apply_vacancies

    clock = [1000.0]
    sleeps = []
    monkeypatch.setattr(apply_vacancies.time, "monotonic", lambda: clock[0])

    def fake_sleep(s):
        sleeps.append(s)
        clock[0] += s

    monkeypatch.setattr(apply_vacancies.time, "sleep", fake_sleep)
    monkeypatch.setattr(apply_vacancies.random, "uniform", lambda a, b: b)
    op = _make_operation(max_responses=0)
    op.apply_interval = (150.0, 300.0)
    op._get_vacancies = lambda resume_id=None: iter(_make_vacancy(i) for i in range(3))
    resume = {"id": "r1", "title": "Dev", "alternate_url": "u"}
    user = {"first_name": "A", "last_name": "B", "email": "a@b.c", "phone": ""}
    op._apply_resume(resume=resume, user=user, seen_employers=set())
    assert op.tool.api_client.post.call_count == 3
    # Первый отклик сразу, дальше — пауза перед каждым
    assert sleeps == [300.0, 300.0]


def test_pauses_grow_after_captchas(monkeypatch):
    from hh_applicant_tool.operations import apply_vacancies

    clock = [1000.0]
    sleeps = []

    def fake_sleep(s):
        sleeps.append(s)
        clock[0] += s

    monkeypatch.setattr(apply_vacancies.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(apply_vacancies.time, "sleep", fake_sleep)
    monkeypatch.setattr(apply_vacancies.random, "uniform", lambda a, b: b)
    op = _make_operation(max_responses=0)
    op.apply_interval = (100.0, 100.0)
    op._captcha_count = 2

    assert op._pace_apply() is True  # первый отклик — сразу
    assert op._pace_apply() is True
    # фактор 1 + 0.75*2 = 2.5 -> пауза 250 с вместо 100
    assert sleeps == [250.0]


def test_test_vacancy_captcha_is_solved_and_retried(monkeypatch):
    from hh_applicant_tool.operations import apply_vacancies

    monkeypatch.setattr(apply_vacancies.time, "sleep", lambda s: None)
    op = _make_operation(max_responses=0)
    op.captcha_cooldown = (0.0, 0.0)
    op._get_vacancy_tests = lambda url: {
        "7": {"uidPk": "u", "guid": "g", "startTime": "1", "required": "false", "tasks": []}
    }
    op._solve_captcha_with_ai = MagicMock(return_value=True)
    op.tool.session.post.side_effect = [
        SimpleNamespace(
            request=SimpleNamespace(method="POST"),
            url="https://hh.ru/applicant/vacancy_response/popup",
            status_code=403,
            json=lambda: {"hhcaptcha": {"captchaState": "STATE"}},
        ),
        SimpleNamespace(
            request=SimpleNamespace(method="POST"),
            url="https://hh.ru/applicant/vacancy_response/popup",
            status_code=200,
            json=lambda: {"success": "true"},
        ),
    ]

    result = op._solve_vacancy_test("7", "r1", "letter")

    assert result["success"] == "true"
    assert op.tool.session.post.call_count == 2
    assert op._captcha_count == 1
    op._solve_captcha_with_ai.assert_called_once_with(
        "https://hh.ru/account/captcha?state=STATE"
    )


def test_test_vacancy_captcha_failure_prepares_image(monkeypatch):
    from hh_applicant_tool.operations import apply_vacancies

    monkeypatch.setattr(apply_vacancies.time, "sleep", lambda s: None)
    op = _make_operation(max_responses=0)
    op._get_vacancy_tests = lambda url: {
        "7": {"uidPk": "u", "guid": "g", "startTime": "1", "required": "false", "tasks": []}
    }
    op._solve_captcha_with_ai = MagicMock(return_value=False)
    op._prepare_captcha = MagicMock()
    op.tool.session.post.return_value = SimpleNamespace(
        request=SimpleNamespace(method="POST"),
        url="https://hh.ru/applicant/vacancy_response/popup",
        status_code=403,
        json=lambda: {"hhcaptcha": {"captchaState": "STATE"}},
    )

    result = op._solve_vacancy_test("7", "r1", "letter")

    assert result["_http_status"] == 403
    op._prepare_captcha.assert_called_once_with(
        "https://hh.ru/account/captcha?state=STATE"
    )


def test_stop_during_apply_pause_sends_nothing_more():
    op = _make_operation(max_responses=0)
    op.apply_interval = (300.0, 300.0)
    cancel = threading.Event()
    op._cancel_event = cancel
    # Первый отклик уходит сразу; к паузе перед вторым пришла остановка
    op.tool.api_client.post.side_effect = lambda *a, **k: cancel.set() or {}
    op._get_vacancies = lambda resume_id=None: iter(_make_vacancy(i) for i in range(3))
    resume = {"id": "r1", "title": "Dev", "alternate_url": "u"}
    user = {"first_name": "A", "last_name": "B", "email": "a@b.c", "phone": ""}
    op._apply_resume(resume=resume, user=user, seen_employers=set())
    assert op.tool.api_client.post.call_count == 1


def test_expired_site_session_skips_remaining_test_vacancies(capsys):
    op = _make_operation(max_responses=0)
    op._solve_vacancy_test = MagicMock(side_effect=Exception("Авторизация истекла требуется новая!"))
    vacancies = [{**_make_vacancy(i), "has_test": True} for i in range(3)] + [_make_vacancy(9)]
    op._get_vacancies = lambda resume_id=None: iter(vacancies)
    resume = {"id": "r1", "title": "Dev", "alternate_url": "u"}
    user = {"first_name": "A", "last_name": "B", "email": "a@b.c", "phone": ""}
    op._apply_resume(resume=resume, user=user, seen_employers=set())
    # Сайт разлогинил один раз — остальные с тестом не трогаем, обычная ушла
    assert op._solve_vacancy_test.call_count == 1
    assert op.tool.api_client.post.call_count == 1
    out = capsys.readouterr().out
    assert out.count("вакансии с тестом пропускаю") == 1
    # В итоге прогона — сколько подходящих вакансий с тестом не отправлено
    assert "пропущено вакансий с тестом: 3" in out


def test_expired_session_counts_only_suitable_test_vacancies(capsys):
    op = _make_operation(max_responses=0)
    op._web_auth_expired = True
    op.excluded_filter = "smm"
    op.search_field = ["name"]
    op._solve_vacancy_test = MagicMock()
    vacancies = [
        {**_make_vacancy(1), "name": "LLM Engineer", "has_test": True},
        {**_make_vacancy(2), "name": "SMM AI-креатор", "has_test": True},
    ]
    op._get_vacancies = lambda resume_id=None: iter(vacancies)
    resume = {"id": "r1", "title": "Dev", "alternate_url": "u"}
    user = {"first_name": "A", "last_name": "B", "email": "a@b.c", "phone": ""}
    op._apply_resume(resume=resume, user=user, seen_employers=set())
    assert not op._solve_vacancy_test.called
    # Стоп-слово отсеяло SMM раньше, чем дошло до теста
    saved = op.tool.storage.skipped_vacancies.save.call_args.args[0]
    assert saved["vacancy_id"] == "2" and saved["reason"] == "excluded_filter"
    assert "пропущено вакансий с тестом: 1" in capsys.readouterr().out


def test_skipped_test_vacancies_are_not_opened_by_description_filters():
    op = _make_operation(max_responses=0)
    op._args.skip_tests = True
    op.included_filter = "llm"
    op.search_field = None
    vacancies = [{**_make_vacancy(i), "has_test": True} for i in range(5)]
    op._get_vacancies = lambda resume_id=None: iter(vacancies)
    resume = {"id": "r1", "title": "Dev", "alternate_url": "u"}
    user = {"first_name": "A", "last_name": "B", "email": "a@b.c", "phone": ""}
    op._apply_resume(resume=resume, user=user, seen_employers=set())
    # Фильтры по описанию не тянут вакансию целиком ради пропуска
    assert not op.tool.api_client.get.called


def test_already_rejected_test_vacancy_is_not_counted(capsys):
    from hh_applicant_tool.operations.apply_vacancies import APPLY_FAILED_REASON

    op = _make_operation(max_responses=0)
    op._web_auth_expired = True
    op.search_field = ["name"]
    op.tool.storage.skipped_vacancies.find.side_effect = lambda **kw: (
        [{"vacancy_id": "1", "reason": APPLY_FAILED_REASON}]
        if kw.get("vacancy_id") == "1"
        else []
    )
    vacancies = [{**_make_vacancy(i), "has_test": True} for i in (1, 2)]
    op._get_vacancies = lambda resume_id=None: iter(vacancies)
    resume = {"id": "r1", "title": "Dev", "alternate_url": "u"}
    user = {"first_name": "A", "last_name": "B", "email": "a@b.c", "phone": ""}
    op._apply_resume(resume=resume, user=user, seen_employers=set())
    op._apply_resume(resume=resume, user=user, seen_employers=set())
    out = capsys.readouterr().out
    # Отвергнутая hh не в счёт, повтор той же вакансии у второго резюме — тоже
    assert "пропущено вакансий с тестом: 1" in out
    assert "пропущено вакансий с тестом: 2" not in out


def test_priority_titles_go_first_from_all_sources():
    op = _make_operation(max_responses=0)
    op.search = "python OR llm"
    op.area = None
    op.recommended_first = True
    op.priority_area = ["16"]
    op.other_areas = "remote"
    op.total_pages = 1
    op.priority_filter = r"llm|\bml\b"
    pages = {
        "similar": ["Python-разработчик", "LLM Engineer"],
        "area": ["Backend Python", "ML Engineer"],
        "remote": ["Fullstack Python", "Senior LLM-инженер", "LLM Engineer"],
    }

    def api_get(url, params, *a, **k):
        key = "similar" if "similar" in url else "area" if params.get("area") else "remote"
        items = [
            {"id": "LLM Engineer" if name == "LLM Engineer" else f"{key}-{i}", "name": name}
            for i, name in enumerate(pages[key])
        ]
        return {"items": items, "found": len(items), "pages": 1}

    op.tool.api_client.get.side_effect = api_get
    op._get_search_params = lambda page: {"page": page, "text": op.search}
    names = [v["name"] for v in op._get_vacancies(resume_id="r1")]
    # Главные — в порядке источников и без повторов, затем остальные
    assert names == [
        "LLM Engineer",
        "ML Engineer",
        "Senior LLM-инженер",
        "Python-разработчик",
        "Backend Python",
        "Fullstack Python",
    ]

    op.priority_filter = None
    names = [v["name"] for v in op._get_vacancies(resume_id="r1")]
    assert names[:2] == ["Python-разработчик", "LLM Engineer"]


def test_parse_search_query_field_prefixes():
    from hh_applicant_tool.operations.apply_vacancies import parse_search_query

    assert parse_search_query("name:llm OR rag") == ("name", "llm OR rag")
    assert parse_search_query("desc:python AND ai") == (None, "python AND ai")
    assert parse_search_query("  llm  ") == (None, "llm")


def test_search_queries_are_searched_separately_in_both_orders():
    op = _make_operation(max_responses=0)
    op.search = None
    op.search_queries = [("name", "llm"), ("name", "rag")]
    op.search_order = "both"
    op.search_field = ["name"]
    op.area = None
    op.priority_area = None
    op.recommended_first = False
    op.total_pages = 5
    calls = []

    def api_get(url, params, *a, **k):
        calls.append(dict(params))
        # Одна вакансия в обеих выдачах: должна прийти один раз
        items = [
            {"id": "same", "name": "LLM Engineer"},
            {"id": f"{params['text']}-{params['order_by']}", "name": params["text"]},
        ]
        return {"items": items, "found": len(items), "pages": 1}

    op.tool.api_client.get.side_effect = api_get
    op._get_search_params = lambda page: {"page": page, "per_page": 100}
    names = [v["name"] for v in op._get_vacancies(resume_id="r1")]

    assert [c["text"] for c in calls] == ["llm", "llm", "rag", "rag"]
    assert [c["order_by"] for c in calls] == [
        "relevance",
        "publication_time",
        "relevance",
        "publication_time",
    ]
    assert [c["search_field"] for c in calls] == [["name"]] * 4
    assert names.count("LLM Engineer") == 1


def test_main_search_runs_after_narrow_queries_at_full_depth():
    op = _make_operation(max_responses=0)
    op.search = "python OR backend"
    op.search_queries = [("name", "llm")]
    op.search_order = "publication_time"
    op.search_field = ["name"]
    op.area = None
    op.priority_area = None
    op.recommended_first = False
    op.total_pages = 4
    op._all_fields_ids = set()
    calls = []

    def api_get(url, params, *a, **k):
        calls.append(dict(params))
        text, page = params["text"], params["page"]
        items = [{"id": f"{text}-{page}", "name": f"{text} {page}"}]
        return {"items": items, "found": 400, "pages": 4}

    op.tool.api_client.get.side_effect = api_get
    op._get_search_params = lambda page: {"page": page, "per_page": 100}
    list(op._get_vacancies(resume_id="r1"))

    texts = [c["text"] for c in calls]
    # Узкий — на первые страницы, общий — на всю глубину --total-pages
    assert texts == ["llm"] * 3 + ["python OR backend"] * 4
    # Общий --search-field name: слова ищутся только в названии, описание
    # (лишний просмотр вакансии и шаг к капче) не открываем
    assert all(c["search_field"] == ["name"] for c in calls)
    assert not op._all_fields_ids


def test_only_ai_rejections_are_remembered():
    from hh_applicant_tool.operations.apply_vacancies import AI_REJECTED_REASON

    op = _make_operation(max_responses=0)
    found = []

    def find(**kwargs):
        found.append(kwargs)
        return []

    op.tool.storage.skipped_vacancies.find.side_effect = find
    assert op._is_vacancy_already_skipped({"id": "1"}, "r1") is False
    # Пропуск по старым ключевым словам не блокирует вакансию навсегда
    assert found and all(k["reason"] == AI_REJECTED_REASON for k in found)


def test_light_filter_prompt_is_lenient():
    op = _make_operation(max_responses=0)
    prompt = op._build_filter_system_prompt_light("Должность: AI Engineer")
    assert "Если сомневаешься — suitable = true" in prompt
    assert "Должность: AI Engineer" in prompt


def test_local_any_format_keeps_office_vacancies_in_priority_area():
    op = _make_operation(max_responses=0)
    op.search = None
    op.search_queries = [("name", "llm")]
    op.area = None
    op.priority_area = ["16"]
    op.other_areas = "remote"
    op.local_any_format = True
    op.recommended_first = False
    op.total_pages = 1
    calls = []

    def api_get(url, params, *a, **k):
        calls.append(dict(params))
        return {"items": [], "found": 0, "pages": 1}

    op.tool.api_client.get.side_effect = api_get
    op._get_search_params = lambda page: {
        "page": page,
        "work_format": ["REMOTE", "HYBRID"],
    }
    list(op._get_vacancies(resume_id="r1"))

    local, remote = calls
    assert local["area"] == ["16"] and "work_format" not in local
    assert "area" not in remote and remote["work_format"] == ["REMOTE"]


class _FakeAnswerAI:
    def __init__(self, answers):
        self.answers = list(answers)
        self.prompts: list[str] = []

    def complete(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.answers.pop(0)


def _questionnaire_op(answers):
    op = _make_operation(max_responses=0)
    ai = _FakeAnswerAI(answers)
    op.cover_letter_ai = object()
    op.tool.get_cover_letter_ai = MagicMock(return_value=ai)
    op._candidate_answers = lambda: "Формат работы: только удалёнка."
    op._analyze_resume_heavy = lambda resume: "Должность: AI Engineer"
    return op, ai


QUESTIONNAIRE_TASKS = [
    {
        "id": 1,
        "description": "<p>Готовы к офису?</p>",
        "candidateSolutions": [
            {"id": "11", "text": "Да"},
            {"id": "12", "text": "Нет"},
        ],
    },
    {"id": 2, "description": "Какой опыт с LLM?", "candidateSolutions": []},
]


def test_questionnaire_answers_use_resume_and_candidate_decisions():
    from hh_applicant_tool.utils import vacancy_test

    op, ai = _questionnaire_op(["12", "Добрый день! Три года строю RAG-системы."])
    vacancy = {
        "id": "7",
        "name": "LLM Engineer",
        "employer": {"name": "Acme"},
        "area": {"name": "Минск"},
    }

    fields = op._test_answer_fields(
        "7", QUESTIONNAIRE_TASKS, vacancy, {"id": "r1"}, "Иван Петров"
    )

    assert fields == {"task_1": "12", "task_2_text": "Три года строю RAG-системы."}
    op.tool.get_cover_letter_ai.assert_called_once_with(
        vacancy_test.TEST_ANSWER_SYSTEM_PROMPT
    )
    for prompt in ai.prompts:
        assert "только удалёнка" in prompt
        assert "Должность: AI Engineer" in prompt
        assert "LLM Engineer" in prompt and "Иван Петров" in prompt


def test_questionnaire_answers_are_not_asked_twice_for_same_vacancy():
    op, ai = _questionnaire_op(["12", "Опыт три года.", "11", "Другой ответ."])

    first = op._test_answer_fields("7", QUESTIONNAIRE_TASKS, {}, {"id": "r1"}, "")
    again = op._test_answer_fields("7", QUESTIONNAIRE_TASKS, {}, {"id": "r1"}, "")
    assert again == first and len(ai.prompts) == 2

    # Другая вакансия — ответы новые
    other = op._test_answer_fields("8", QUESTIONNAIRE_TASKS, {}, {"id": "r1"}, "")
    assert other == {"task_1": "11", "task_2_text": "Другой ответ."}
    assert len(ai.prompts) == 4


def test_questionnaire_without_ai_keeps_simple_answers():
    op = _make_operation(max_responses=0)
    op.cover_letter_ai = None

    fields = op._test_answer_fields("7", QUESTIONNAIRE_TASKS, {}, {"id": "r1"}, "")

    assert fields == {"task_1": "11", "task_2_text": "Да"}
    assert not op.tool.get_cover_letter_ai.called


def test_questionnaire_fields_go_into_response_form(monkeypatch):
    from hh_applicant_tool.operations import apply_vacancies

    monkeypatch.setattr(apply_vacancies.time, "sleep", lambda s: None)
    op, _ai = _questionnaire_op(["12", "Опыт три года."])
    op._get_vacancy_tests = lambda url: {
        "7": {
            "uidPk": "u",
            "guid": "g",
            "startTime": "1",
            "required": "true",
            "tasks": QUESTIONNAIRE_TASKS,
        }
    }
    op.tool.session.post.return_value = SimpleNamespace(
        request=SimpleNamespace(method="POST"),
        url="https://hh.ru/applicant/vacancy_response/popup",
        status_code=200,
        json=lambda: {"success": "true"},
    )

    op._solve_vacancy_test(
        "7", "r1", "letter", vacancy={"id": "7"}, resume={"id": "r1"}
    )

    data = op.tool.session.post.call_args.kwargs["data"]
    assert data["task_1"] == "12" and data["task_2_text"] == "Опыт три года."
    assert data["letter"] == "letter"


def test_questionnaire_description_comes_only_from_cache():
    """Запрос вакансии внутри блока анкеты мог бы упереться в капчу."""
    op, ai = _questionnaire_op(["12", "Опыт три года."])
    op._full_vacancy = MagicMock(side_effect=AssertionError("сетевой запрос"))
    op.__dict__["_vacancy_cache"] = {
        "7": {"description": "<p>Строим агентов на LangGraph</p>"}
    }

    op._test_answer_fields("7", QUESTIONNAIRE_TASKS, {"id": "7"}, {"id": "r1"}, "")

    assert "Строим агентов на LangGraph" in ai.prompts[0]


def test_ai_daily_limit_in_questionnaire_stops_run_without_sending():
    from hh_applicant_tool.ai.openrouter import OpenRouterDailyLimit

    op = _make_operation(max_responses=0)
    vacancies = [{**_make_vacancy(7), "has_test": True}, _make_vacancy(8)]
    op._solve_vacancy_test = MagicMock(side_effect=OpenRouterDailyLimit("лимит"))
    op._get_vacancies = lambda resume_id=None: iter(vacancies)
    resume = {"id": "r1", "title": "Dev", "alternate_url": "u"}
    user = {"first_name": "A", "last_name": "B", "email": "a@b.c", "phone": ""}

    op._apply_resume(resume=resume, user=user, seen_employers=set())

    assert op.ai_limit_reached is True
    # Вторая вакансия не тронута: без AI прогон остановлен
    assert not op.tool.api_client.post.called
    assert not op.tool.storage.skipped_vacancies.save.called


def test_questionnaire_gets_vacancy_resume_and_candidate_name():
    op = _make_operation(max_responses=0)
    vacancy = {**_make_vacancy(7), "has_test": True}
    op._solve_vacancy_test = MagicMock(return_value={"success": "true"})
    op._get_vacancies = lambda resume_id=None: iter([vacancy])
    resume = {"id": "r1", "title": "Dev", "alternate_url": "u"}
    user = {"first_name": "Иван", "last_name": "Петров", "email": "", "phone": ""}

    op._apply_resume(resume=resume, user=user, seen_employers=set())

    kwargs = op._solve_vacancy_test.call_args.kwargs
    assert kwargs["vacancy"] is vacancy and kwargs["resume"] is resume
    assert kwargs["candidate_name"] == "Иван Петров"
