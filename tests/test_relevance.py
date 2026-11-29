"""Релевантность откликов: ключевые слова в промпте AI-фильтра, дневной лимит
AI, сброс отказов AI, рекомендации hh, капча до готовности письма, итог."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hh_applicant_tool.ai.openrouter import OpenRouterDailyLimit
from hh_applicant_tool.api.errors import CaptchaRequired
from hh_applicant_tool.operations import apply_vacancies
from hh_applicant_tool.operations.apply_vacancies import (
    AI_REJECTED_REASON,
    APPLY_FAILED_REASON,
    Operation,
    _Pushback,
    keywords_from_regex,
)
from hh_applicant_tool.storage import StorageFacade
from hh_applicant_tool.tgbot.bot import APPLIED_RE, summarize_log

RESUME = {"id": "r1", "title": "Dev", "alternate_url": "u"}
USER = {"first_name": "A", "last_name": "B", "email": "a@b.c", "phone": ""}


def _vacancy(i, name: str | None = None) -> dict:
    return {
        "id": str(i),
        "name": name or f"Vacancy {i}",
        "alternate_url": f"https://hh.ru/vacancy/{i}",
        "employer": {},
        "snippet": {},
    }


def _make_operation() -> Operation:
    op = Operation()
    op.vacancy_fetch_delay = (0.0, 0.0)
    op.apply_interval = (0.0, 0.0)
    op.captcha_cooldown = (0.0, 0.0)
    op._args = SimpleNamespace(
        skip_tests=False,
        send_email=False,
        letter_file=None,
        use_ai=False,
        system_prompt="",
        ai_rate_limit=0,
    )
    op.max_responses = 0
    op.dry_run = False
    op.ai_filter = None
    op.ai_filter_prompt = None
    op.vacancy_filter_ai = None
    op.cover_letter_ai = None
    op.excluded_filter = None
    op.cover_letter = "hello"
    op.force_message = False
    op._resume_analysis_cache = {}
    tool = MagicMock()
    tool.storage.skipped_vacancies.find.return_value = []
    tool.api_client = MagicMock()
    tool.api_client.post.return_value = {}
    op.tool = tool
    return op


def _captcha() -> CaptchaRequired:
    return CaptchaRequired(
        MagicMock(),
        {
            "errors": [
                {
                    "value": "captcha_required",
                    "captcha_url": "https://hh.ru/account/captcha",
                }
            ]
        },
    )


# --- C1 -------------------------------------------------------------------


def test_keywords_from_regex_example():
    pattern = (
        r"llm|\brag\b|ai engineer|искусственн\w* интеллект|node\.js|\bml"
        r"|^(?!x).*y|(a|b)|c\d+"
    )
    assert keywords_from_regex(pattern) == [
        "llm",
        "rag",
        "ai engineer",
        "искусственн интеллект",
        "node.js",
        "ml",
    ]


def test_keywords_from_regex_empty_none_limit_and_duplicates():
    assert keywords_from_regex("") == []
    assert keywords_from_regex(None) == []
    assert keywords_from_regex("a1|b2|c3|d4", limit=2) == ["a1", "b2"]
    assert keywords_from_regex(r"LLM|llm|Rag|\brag\b") == ["LLM", "Rag"]


def test_keywords_from_regex_escapes_and_separators():
    pattern = r"c\+\+|c\#|ai[- ]?engineer|gen\s*ai|full[- ]stack|x|[abc]+"
    assert keywords_from_regex(pattern) == [
        "c++",
        "c#",
        "ai engineer",
        "gen ai",
        "full stack",
    ]


def test_light_prompt_has_keywords_paragraph():
    op = _make_operation()
    prompt = op._build_filter_system_prompt_light(
        "Должность: AI Engineer", ["python", "node.js"]
    )
    paragraph = (
        "Кандидат сам ищет вакансии по этим словам в названии:\n"
        "python, node.js\n"
        "Вакансия разработчика, инженера или программиста, в названии которой есть\n"
        "одно из этих слов, ему подходит, даже если её стек шире или частично\n"
        "отличается от резюме. Такой вакансии отказывай, только если работа по сути\n"
        "не разработка и не инженерия."
    )
    assert paragraph in prompt
    assert prompt.index(paragraph) < prompt.index("suitable = false, только если")


def test_light_prompt_without_keywords_has_no_paragraph():
    op = _make_operation()
    for keywords in (None, []):
        prompt = op._build_filter_system_prompt_light("Должность: X", keywords)
        assert "Кандидат сам ищет вакансии" not in prompt
        assert "suitable = false, только если" in prompt


def test_apply_resume_passes_owner_keywords_to_light_prompt():
    op = _make_operation()
    op.ai_filter = "light"
    op.included_filter = r"python|node\.js"
    op._analyze_resume_light = lambda resume: "Должность: Dev"
    op._get_vacancies = lambda resume_id=None: iter(())
    op._apply_resume(resume=RESUME, user=USER, seen_employers=set())
    system_prompt = op.tool.get_vacancy_filter_ai.call_args.args[0]
    assert "python, node.js" in system_prompt


# --- C2 -------------------------------------------------------------------


def test_ask_ai_suitability_returns_none_on_daily_limit():
    op = _make_operation()
    op.vacancy_filter_ai = MagicMock()
    op.vacancy_filter_ai.complete.side_effect = OpenRouterDailyLimit("limit")
    assert op._ask_ai_suitability("p", "v") is None


def _two_resumes_operation():
    op = _make_operation()
    op.ai_filter = "light"
    op._analyze_resume_light = lambda resume: "Должность: Dev"
    filter_ai = MagicMock()
    filter_ai.complete.side_effect = OpenRouterDailyLimit("limit")
    op.tool.get_vacancy_filter_ai.return_value = filter_ai
    op.tool.get_resumes.return_value = [
        {"id": rid, "title": "Dev", "alternate_url": "u", "status": {"id": "published"}}
        for rid in ("r1", "r2")
    ]
    op.tool.get_me.return_value = USER
    op.resume_id = None
    started = []

    def get_vacancies(resume_id=None):
        started.append(resume_id)
        return iter([_vacancy(1), _vacancy(2)])

    op._get_vacancies = get_vacancies
    op.tool.api_client.get.return_value = {}
    return op, started


def test_daily_limit_in_filter_stops_run_without_rejection(capsys):
    op, started = _two_resumes_operation()
    op._apply_vacancies()

    assert op.ai_limit_reached
    assert started == ["r1"]  # следующее резюме не начинается
    assert op.tool.get_vacancy_filter_ai.return_value.complete.call_count == 1
    assert not op.tool.storage.skipped_vacancies.save.called
    assert not op.tool.api_client.post.called
    assert "⛔ Дневной лимит AI исчерпан" in capsys.readouterr().out


def test_daily_limit_in_letter_stops_run():
    op = _make_operation()
    op.force_message = True
    op.cover_letter_ai = MagicMock()
    op.cover_letter_ai.complete.side_effect = OpenRouterDailyLimit("limit")
    op._build_cover_letter_prompt = lambda v, r, p: "prompt"
    op._get_vacancies = lambda resume_id=None: iter([_vacancy(1), _vacancy(2)])
    op._apply_resume(resume=RESUME, user=USER, seen_employers=set())

    assert op.ai_limit_reached
    assert op.cover_letter_ai.complete.call_count == 1
    assert not op.tool.api_client.post.called


def test_operation_without_run_has_ai_limit_flag():
    assert Operation().ai_limit_reached is False


# --- C3 -------------------------------------------------------------------


@pytest.fixture
def storage():
    return StorageFacade(sqlite3.connect(":memory:"))


def _skip(storage, resume_id, vacancy_id, reason):
    storage.skipped_vacancies.save(
        {
            "resume_id": resume_id,
            "vacancy_id": vacancy_id,
            "reason": reason,
            "created_at": datetime.now(),
        }
    )


def _reasons(storage):
    cur = storage.skipped_vacancies.conn.execute(
        "SELECT resume_id, vacancy_id, reason FROM skipped_vacancies ORDER BY id"
    )
    return [tuple(row) for row in cur.fetchall()]


def test_prompt_change_resets_ai_rejections(storage):
    op = _make_operation()
    op.ai_filter = "light"
    op.tool.storage = storage
    _skip(storage, "r1", 1, AI_REJECTED_REASON)
    _skip(storage, "", 2, AI_REJECTED_REASON)
    _skip(storage, "r1", 3, APPLY_FAILED_REASON)
    _skip(storage, "r2", 4, AI_REJECTED_REASON)

    op._reset_ai_rejected_if_prompt_changed("r1", "prompt A")
    assert _reasons(storage) == [
        ("r1", 3, APPLY_FAILED_REASON),
        ("r2", 4, AI_REJECTED_REASON),
    ]

    # Тот же промпт — ничего не удаляется
    _skip(storage, "r1", 5, AI_REJECTED_REASON)
    op._reset_ai_rejected_if_prompt_changed("r1", "prompt A")
    assert ("r1", 5, AI_REJECTED_REASON) in _reasons(storage)

    # Новый промпт — снова сброс
    op._reset_ai_rejected_if_prompt_changed("r1", "prompt B")
    assert ("r1", 5, AI_REJECTED_REASON) not in _reasons(storage)


def test_empty_resume_analysis_does_not_reset(storage):
    op = _make_operation()
    op.ai_filter = "heavy"
    op.tool.storage = storage
    op._analyze_resume_heavy = lambda resume: ""
    op._get_vacancies = lambda resume_id=None: iter(())
    _skip(storage, "r1", 1, AI_REJECTED_REASON)

    op._apply_resume(resume=RESUME, user=USER, seen_employers=set())
    assert _reasons(storage) == [("r1", 1, AI_REJECTED_REASON)]

    op._analyze_resume_heavy = lambda resume: "Должность: Dev"
    op._apply_resume(resume=RESUME, user=USER, seen_employers=set())
    assert _reasons(storage) == []


def test_reset_errors_do_not_stop_run():
    op = _make_operation()
    op.ai_filter = "light"
    op.tool.storage.settings.get_value.side_effect = RuntimeError("db locked")
    op._reset_ai_rejected_if_prompt_changed("r1", "prompt")  # без исключения


# --- C4 -------------------------------------------------------------------


def _recommendation_calls(op, other_areas, priority_area=("16",)):
    op.search = "llm"
    op.search_field = ["name"]
    op.area = None
    op.recommended_first = True
    op.priority_area = list(priority_area) if priority_area else None
    op.other_areas = other_areas
    op.total_pages = 1
    calls = []

    def api_get(url, params, *a, **k):
        calls.append((url, dict(params)))
        return {"items": [], "found": 0, "pages": 1}

    op.tool.api_client.get.side_effect = api_get
    op._get_search_params = lambda page: {"page": page, "text": "llm"}
    list(op._get_vacancies(resume_id="r1"))
    return [params for url, params in calls if url.endswith("similar_vacancies")]


def test_recommendations_for_other_areas_all():
    op = _make_operation()
    local, other = _recommendation_calls(op, "all")
    assert local["area"] == ["16"]
    assert "area" not in other and "work_format" not in other
    assert "text" not in other and "search_field" not in other


def test_recommendations_for_other_areas_remote():
    op = _make_operation()
    local, other = _recommendation_calls(op, "remote")
    assert local["area"] == ["16"]
    assert "area" not in other and other["work_format"] == ["REMOTE"]


def test_recommendations_for_other_areas_none():
    op = _make_operation()
    (local,) = _recommendation_calls(op, "none")
    assert local["area"] == ["16"]


def test_recommendations_without_priority_area():
    op = _make_operation()
    (only,) = _recommendation_calls(op, "remote", priority_area=None)
    assert "area" not in only and "work_format" not in only


def test_recommendations_order_per_search_order():
    op = _make_operation()
    op.search_order = "both"
    calls = _recommendation_calls(op, "all")
    assert [(c.get("order_by"), "area" in c) for c in calls] == [
        ("relevance", True),
        ("relevance", False),
        ("publication_time", True),
        ("publication_time", False),
    ]


def test_recommended_ids_are_tracked_without_queries():
    op = _make_operation()
    op.search = None
    op.search_queries = None
    op.total_pages = 1
    op.tool.api_client.get.side_effect = lambda url, params, *a, **k: {
        "items": [{"id": "5"}],
        "found": 1,
        "pages": 1,
    }
    op._get_search_params = lambda page: {"page": page}
    assert [v["id"] for v in op._get_vacancies(resume_id="r1")] == ["5"]
    assert op._recommended_ids == {"5"}


# --- C5 -------------------------------------------------------------------


def test_recommended_engineering_titles_pass_keywords():
    op = _make_operation()
    op.included_filter = r"llm"
    op.search_field = ["name"]
    op._recommended_ids = {"1", "2"}
    assert op._is_included(_vacancy(1, "Software Engineer"))
    assert not op._is_included(_vacancy(2, "Агент по недвижимости"))
    assert not op._is_included(_vacancy(3, "Software Engineer"))


# --- C6 -------------------------------------------------------------------


def test_pushback_returns_pushed_item_next():
    it = _Pushback([1, 2, 3])
    assert next(it) == 1
    it.push(1)
    assert next(it) == 1
    it.push("a")
    it.push("b")
    assert list(it) == ["b", "a", 2, 3]


def _captcha_operation(monkeypatch, get_responses):
    """get_responses: id -> список ответов /vacancies/{id} (исключение — бросить)."""
    monkeypatch.setattr(apply_vacancies.time, "sleep", lambda s: None)
    op = _make_operation()
    op.included_filter = r"llm"
    op.force_message = True
    op.cover_letter_ai = MagicMock()
    op.cover_letter_ai.complete.side_effect = lambda msg: f"Письмо {msg}"
    op._build_cover_letter_prompt = lambda v, r, p: v["id"]
    op.letter_contact = ""
    op._solve_captcha_with_ai = MagicMock(return_value=True)
    op._retry_after_captcha = MagicMock(return_value=True)
    fetched = []

    def api_get(url, *a, **k):
        fetched.append(url)
        queue = get_responses.get(url)
        if queue:
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return {"description": "LLM"}

    op.tool.api_client.get.side_effect = api_get
    return op, fetched


def _posted(op):
    return [
        (c.args[1]["vacancy_id"], c.args[1]["message"])
        for c in op.tool.api_client.post.call_args_list
    ]


def test_captcha_on_filter_requeues_vacancy_with_its_own_letter(monkeypatch):
    op, fetched = _captcha_operation(
        monkeypatch, {"/vacancies/2": [_captcha()]}
    )
    op._get_vacancies = lambda resume_id=None: iter([_vacancy(1), _vacancy(2)])
    op._apply_resume(resume=RESUME, user=USER, seen_employers=set())

    assert not op._retry_after_captcha.called
    assert _posted(op) == [("1", "Письмо 1"), ("2", "Письмо 2")]
    assert fetched.count("/vacancies/2") == 2


def test_second_captcha_on_same_vacancy_does_not_requeue(monkeypatch):
    op, fetched = _captcha_operation(
        monkeypatch, {"/vacancies/2": [_captcha(), _captcha(), _captcha()]}
    )
    op._get_vacancies = lambda resume_id=None: iter(
        [_vacancy(1), _vacancy(2), _vacancy(3)]
    )
    op._apply_resume(resume=RESUME, user=USER, seen_employers=set())

    assert not op._retry_after_captcha.called
    assert _posted(op) == [("1", "Письмо 1"), ("3", "Письмо 3")]
    assert fetched.count("/vacancies/2") == 2


def test_captcha_on_first_vacancy_filter_has_no_unbound_letter(monkeypatch):
    op, _ = _captcha_operation(monkeypatch, {"/vacancies/1": [_captcha()]})
    op._get_vacancies = lambda resume_id=None: iter([_vacancy(1)])
    op._apply_resume(resume=RESUME, user=USER, seen_employers=set())
    assert _posted(op) == [("1", "Письмо 1")]


def test_captcha_in_key_skills_is_not_swallowed(monkeypatch):
    op, _ = _captcha_operation(monkeypatch, {"/vacancies/1": [_captcha()]})
    with pytest.raises(apply_vacancies.VacancyCaptcha):
        op._get_vacancy_key_skills("1")


def test_captcha_with_ready_letter_retries_with_that_letter(monkeypatch):
    op, _ = _captcha_operation(monkeypatch, {})
    op.tool.api_client.post.side_effect = [_captcha()]
    op._get_vacancies = lambda resume_id=None: iter([_vacancy(1)])
    op._apply_resume(resume=RESUME, user=USER, seen_employers=set())
    op._retry_after_captcha.assert_called_once_with(RESUME, "1", "Письмо 1")


# --- C7 -------------------------------------------------------------------


def test_summary_line_counts_stages(capsys):
    op = _make_operation()
    op.included_filter = r"llm"
    op.excluded_filter = r"php"
    op.search_field = ["name"]
    op.ai_filter = "light"
    op._analyze_resume_light = lambda resume: "Должность: Dev"
    filter_ai = MagicMock()
    filter_ai.complete.side_effect = lambda prompt: (
        '{"suitable": false}' if "LLM Sales" in prompt else '{"suitable": true}'
    )
    op.tool.get_vacancy_filter_ai.return_value = filter_ai
    op.tool.api_client.get.return_value = {}
    vacancies = [
        {**_vacancy(1, "LLM Engineer"), "relations": ["got_response"]},
        {**_vacancy(2, "LLM Engineer"), "response_url": "https://example.com"},
        _vacancy(3, "Java QA"),
        _vacancy(4, "LLM PHP"),
        _vacancy(5, "LLM Sales"),
        _vacancy(6, "LLM Engineer"),
    ]
    op._get_vacancies = lambda resume_id=None: iter(vacancies)
    op._apply_resume(resume=RESUME, user=USER, seen_employers=set())

    out = capsys.readouterr().out
    line = next(x for x in out.splitlines() if x.startswith("📊"))
    assert line == (
        "📊 Просмотрено: 6 · уже откликались: 1 · без ключевых слов: 1"
        " · стоп-слова: 1 · AI отклонил: 1 · отклик на сайте работодателя: 1"
        " · новых откликов: 1"
    )
    assert "Отправлено:" not in line
    assert line in summarize_log(out)
    # Бот суммирует «Отправлено: N» — строка итога не удваивает счёт
    assert sum(int(n) for n in APPLIED_RE.findall(out)) == 1


def test_summary_line_omits_zero_terms(capsys):
    op = _make_operation()
    op._get_vacancies = lambda resume_id=None: iter([_vacancy(1)])
    op._apply_resume(resume=RESUME, user=USER, seen_employers=set())
    out = capsys.readouterr().out
    assert "📊 Просмотрено: 1 · новых откликов: 1" in out.splitlines()


def test_already_rejected_counts_as_ai_rejected(capsys):
    op = _make_operation()
    op.ai_filter = "light"
    op._analyze_resume_light = lambda resume: "Должность: Dev"
    op.tool.storage.skipped_vacancies.find.side_effect = lambda **kw: (
        [{"reason": kw["reason"]}] if kw["reason"] == AI_REJECTED_REASON else []
    )
    op._get_vacancies = lambda resume_id=None: iter([_vacancy(1)])
    op._apply_resume(resume=RESUME, user=USER, seen_employers=set())
    out = capsys.readouterr().out
    assert "📊 Просмотрено: 1 · AI отклонил: 1 · новых откликов: 0" in out.splitlines()
