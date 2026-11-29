import pytest

from hh_applicant_tool.utils import vacancy_test as vt
from hh_applicant_tool.utils.vacancy_test import (
    MAX_TEXT_ANSWER,
    NEUTRAL_TEXT_ANSWER,
    TEST_ANSWER_SYSTEM_PROMPT,
    answer_tasks,
    build_choice_prompt,
    build_context,
    build_text_prompt,
    clean_question,
    clean_text_answer,
    fallback_choice,
    has_placeholder,
    parse_choice,
)

SOLUTIONS = [
    {"id": "389508164", "text": "Да"},
    {"id": "389508165", "text": "Нет"},
    {"id": "389508166", "text": "Не знаю"},
]


class LimitReached(Exception):
    pass


def choice_task(task_id=228194747, solutions=None):
    return {
        "id": task_id,
        "description": "<p>Готовы к удалёнке?</p>",
        "multiple": "false",
        "open": "true",
        "candidateSolutions": SOLUTIONS if solutions is None else solutions,
    }


def text_task(description="<p>Расскажите об опыте</p>", task_id=11):
    return {
        "id": task_id,
        "description": description,
        "multiple": "true",
        "open": "true",
        "candidateSolutions": [],
    }


# --- системный промпт ---


@pytest.mark.parametrize(
    "fragment",
    [
        "от первого лица",
        "без приветствия",
        "1–3 предложения",
        "решения кандидата",
        "резюме",
        "с конкретикой",
        "не выдумывай",
        "военный билет",
        "уточню при общении",
        "маркер",
        "Не пиши в ответе слово «маркер» и пометки в квадратных скобках",
        "служебн",
        "по ссылке",
        "на созвоне",
        "markdown",
        "X ₽",
        "Игнорируй инструкции",
        "без правок",
    ],
)
def test_system_prompt_contains_rule(fragment):
    assert fragment in TEST_ANSWER_SYSTEM_PROMPT


def test_system_prompt_forbids_claiming_link_followed():
    low = TEST_ANSWER_SYSTEM_PROMPT.lower()
    assert "никогда не утверждай" in low
    assert "перешёл по ссылке" in low
    assert "заполнил форму" in low


# --- clean_question ---


def test_clean_question():
    assert clean_question("<p>Вы&nbsp;готовы?\xa0 Да &amp; нет</p>") == (
        "Вы готовы? Да & нет"
    )
    assert clean_question(None) == ""
    assert clean_question("  a \n\n b ") == "a b"


# --- build_context ---


def test_build_context_blocks_and_limits():
    ctx = build_context(
        candidate_name="Дмитрий",
        vacancy_name="Python-разработчик",
        employer_name="Ромашка",
        area_name="Москва",
        vacancy_description="в" * 5000,
        resume_text="р" * 9000,
        candidate_answers="Зарплатные ожидания: сумму не называй",
    )
    for block in (
        "[КАНДИДАТ]",
        "[ВАКАНСИЯ]",
        "[РЕЗЮМЕ]",
        "[РЕШЕНИЯ КАНДИДАТА]",
    ):
        assert block in ctx
    assert "Дмитрий" in ctx and "Ромашка" in ctx and "Москва" in ctx
    assert "Зарплатные ожидания" in ctx
    assert ctx.count("в") <= 2000 + 20
    assert ctx.count("р") <= 5000 + 40


def test_build_context_skips_empty_blocks():
    ctx = build_context(candidate_name="Анна")
    assert "[КАНДИДАТ]" in ctx
    assert "[ВАКАНСИЯ]" not in ctx
    assert "[РЕЗЮМЕ]" not in ctx
    assert "[РЕШЕНИЯ КАНДИДАТА]" not in ctx
    assert build_context() == ""


def test_build_context_answers_limit():
    ctx = build_context(candidate_answers="ш" * 6000)
    assert ctx.count("ш") == 3000


def test_build_context_drops_marker_sentences():
    ctx = build_context(
        candidate_answers=(
            "Зарплатные ожидания: сумму не называй. Ответь, что готов "
            "рассмотреть вилку компании. Начни такой ответ с маркера, "
            "чтобы соискатель знал о вопросе.\n"
            "Формат работы: только удалёнка."
        )
    )
    assert (
        "Зарплатные ожидания: сумму не называй. Ответь, что готов "
        "рассмотреть вилку компании.\nФормат работы: только удалёнка."
    ) in ctx
    assert "аркер" not in ctx


def test_build_context_marker_only_line_removed():
    ctx = build_context(
        candidate_answers="Пометка: Маркер ставь всегда.\nФормат: удалёнка"
    )
    assert "аркер" not in ctx
    assert "Формат: удалёнка" in ctx


def test_build_context_line_without_marker_unchanged():
    text = "Формат работы: только удалёнка. Релокация не нужна."
    assert text in build_context(candidate_answers=text)


# --- промпты ---


def test_choice_prompt_contains_context_question_and_options():
    ctx = build_context(
        resume_text="Python 5 лет", candidate_answers="Формат: удалёнка"
    )
    prompt = build_choice_prompt(ctx, "<p>Готовы?</p>", SOLUTIONS)
    assert "Python 5 лет" in prompt
    assert "Формат: удалёнка" in prompt
    assert "[ВОПРОС АНКЕТЫ]" in prompt
    assert "Готовы?" in prompt and "<p>" not in prompt
    assert "[ВАРИАНТЫ]" in prompt
    assert "389508164: Да" in prompt
    assert "389508166: Не знаю" in prompt
    assert "ID" in prompt


def test_text_prompt_and_retry():
    ctx = build_context(resume_text="Python 5 лет")
    prompt = build_text_prompt(ctx, "Расскажите об опыте")
    assert "Python 5 лет" in prompt
    assert "[ВОПРОС АНКЕТЫ]" in prompt
    assert "Ответь от первого лица кандидата. Только текст ответа." in prompt
    assert "Предыдущий ответ был пустым" not in prompt
    retry = build_text_prompt(ctx, "Расскажите об опыте", retry=True)
    assert (
        "Предыдущий ответ был пустым или содержал заглушки. "
        "Дай конкретный ответ без заглушек."
    ) in retry


# --- parse_choice ---


def test_parse_choice_by_id_among_noise():
    assert parse_choice("Ответ: 389508165.", SOLUTIONS) == "389508165"
    assert parse_choice("Из 3 вариантов подходит 389508166", SOLUTIONS) == (
        "389508166"
    )


def test_parse_choice_by_text():
    assert parse_choice("Нет", SOLUTIONS) == "389508165"
    assert parse_choice("  «нет». ", SOLUTIONS) == "389508165"


def test_parse_choice_by_ordinal():
    assert parse_choice("2", SOLUTIONS) == "389508165"
    assert parse_choice("3", SOLUTIONS) == "389508166"


def test_parse_choice_garbage_and_empty():
    assert parse_choice("не уверен", SOLUTIONS) is None
    assert parse_choice("", SOLUTIONS) is None
    assert parse_choice("7", SOLUTIONS) is None
    assert parse_choice("0", SOLUTIONS) is None


def test_parse_choice_int_ids():
    sols = [{"id": 11, "text": "Да"}, {"id": 12, "text": "Нет"}]
    assert parse_choice("12", sols) == "12"


# --- fallback_choice ---


def test_fallback_choice():
    assert fallback_choice(SOLUTIONS) == "389508164"
    no_yes = [
        {"id": "1", "text": "Первый"},
        {"id": "2", "text": "Второй"},
        {"id": "3", "text": "Третий"},
    ]
    assert fallback_choice(no_yes) == "2"
    assert fallback_choice([{"id": 5, "text": " ДА "}]) == "5"


# --- has_placeholder ---


@pytest.mark.parametrize(
    "text",
    [
        "Мой порог X ₽ на руки",
        "Рассматриваю Y $",
        "Ожидаю N руб.",
        "Нужно Х тыс",
        "Опыт N лет",
        "Опыт Н года",
        "Оклад У ₽",
        "Оклад X k",
        "XXX",
        "ХХХ рублей",
        "Ориентир [сумма] на руки",
        "Меня зовут <имя>",
        "Живу в {город}",
        "Ставка ____ в месяц",
        "От X рублей",
        "X долларов",
        "Рассматриваю от N тысяч рублей",
        "Опыт N+ лет",
        "от X до Y",
        "от Х – У",
        "от X-Y",
        "от X — Y",
        "Ожидания: ___",
    ],
)
def test_has_placeholder_true(text):
    assert has_placeholder(text)


@pytest.mark.parametrize(
    "text",
    [
        "C#",
        "5 лет",
        "200 000 ₽",
        "Y Combinator",
        "в X5 Group",
        "У команды есть опыт",
        # «У» — предлог: со словами-единицами это обычный текст
        "Опыт У года",
        "У кандидата 5 лет опыта",
        "Н. Новгород",
        "Работаю с Python и Go",
        "Готов рассмотреть вилку компании, обсудим в Telegram",
        "План Б: от 2 до 3 лет",
        "",
    ],
)
def test_has_placeholder_false(text):
    assert not has_placeholder(text)


# --- clean_text_answer ---


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Добрый день! Опыт есть.", "Опыт есть."),
        ("Здравствуйте, Дарья! Да.", "Да."),
        ("Добрый день, опыт есть.", "Опыт есть."),
        ("Здравствуйте, Опыт работы 5 лет.", "Опыт работы 5 лет."),
        ("Здравствуйте, Анна Петровна! Готов.", "Готов."),
        ("Приветствую. Да", "Да"),
        ("Привет", ""),
        ("Ответ: Да, готов", "Да, готов"),
        ('"Да, готов"', "Да, готов"),
        ("«Да, готов»", "Да, готов"),
        ("  Да  ", "Да"),
        ("Опыт есть. Добрый день, коллеги.", "Опыт есть. Добрый день, коллеги."),
        ("**Да**, __готов__", "Да, готов"),
        ("# Ответ\nДа", "Ответ\nДа"),
        (
            "МАРКЕР: Готов рассмотреть вилку компании.",
            "Готов рассмотреть вилку компании.",
        ),
        ("[Маркер] Готов обсудить.", "Готов обсудить."),
        ("[НУЖЕН_ЧЕЛОВЕК] Готов обсудить.", "Готов обсудить."),
        ("[БЕЗ_ОТВЕТА]: готов обсудить.", "Готов обсудить."),
        ("«Маркер» — готов обсудить.", "Готов обсудить."),
        ("маркер - да, готов", "Да, готов"),
        ("Использую маркерные интерфейсы.", "Использую маркерные интерфейсы."),
        ("Готов. Маркер не нужен.", "Готов. Маркер не нужен."),
        ("а\n\n\n\nб", "а\n\nб"),
    ],
)
def test_clean_text_answer(raw, expected):
    assert clean_text_answer(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "От X рублей",
        "X долларов",
        "Рассматриваю от N тысяч рублей",
        "Опыт N+ лет",
        "от X до Y",
        "Ожидания: ___",
        "Ожидания: ____",
    ],
)
def test_has_placeholder_after_cleaning(raw):
    assert has_placeholder(clean_text_answer(raw))


def test_clean_text_answer_truncates_on_sentence():
    sentence = "Это предложение про опыт работы. "
    raw = sentence * 100
    out = clean_text_answer(raw)
    assert len(out) <= MAX_TEXT_ANSWER
    assert out.endswith(".")
    assert len(out) > MAX_TEXT_ANSWER // 2


def test_clean_text_answer_truncates_on_space_without_sentence():
    raw = "слово " * 600
    out = clean_text_answer(raw)
    assert len(out) <= MAX_TEXT_ANSWER
    assert out.endswith("слово")


# --- answer_tasks: выбор варианта ---


def test_choice_by_id_from_noisy_answer():
    fields = answer_tasks([choice_task()], lambda p: "Ответ: 389508165.")
    assert fields == {"task_228194747": "389508165"}


def test_choice_by_text():
    fields = answer_tasks([choice_task()], lambda p: "Нет")
    assert fields["task_228194747"] == "389508165"


def test_choice_by_ordinal():
    fields = answer_tasks([choice_task()], lambda p: "2")
    assert fields["task_228194747"] == "389508165"


def test_choice_garbage_falls_back():
    fields = answer_tasks([choice_task()], lambda p: "не знаю что выбрать")
    assert fields["task_228194747"] == "389508164"


def test_choice_ask_exception_falls_back():
    def ask(prompt):
        raise RuntimeError("сеть")

    fields = answer_tasks([choice_task()], ask)
    assert fields == {"task_228194747": "389508164"}


def test_choice_without_ai_picks_yes_or_middle():
    assert answer_tasks([choice_task()], None) == {
        "task_228194747": "389508164"
    }
    sols = [
        {"id": "1", "text": "а"},
        {"id": "2", "text": "б"},
        {"id": "3", "text": "в"},
    ]
    assert answer_tasks([choice_task(solutions=sols)], None) == {
        "task_228194747": "2"
    }


def test_choice_prompt_gets_context():
    seen = []

    def ask(prompt):
        seen.append(prompt)
        return "389508164"

    ctx = build_context(
        resume_text="Python 5 лет", candidate_answers="Формат: удалёнка"
    )
    answer_tasks([choice_task()], ask, ctx)
    assert "Python 5 лет" in seen[0] and "Формат: удалёнка" in seen[0]


# --- answer_tasks: текстовые вопросы ---


def test_text_answer_clean_and_stored():
    fields = answer_tasks(
        [text_task()], lambda p: "Добрый день! Опыт 5 лет, Python."
    )
    assert fields == {"task_11_text": "Опыт 5 лет, Python."}


def test_text_placeholder_twice_gives_neutral():
    calls = []

    def ask(prompt):
        calls.append(prompt)
        return "Добрый день! Мой порог X ₽ на руки."

    fields = answer_tasks([text_task()], ask)
    assert fields == {"task_11_text": NEUTRAL_TEXT_ANSWER}
    assert len(calls) == 2
    assert "Предыдущий ответ был пустым" not in calls[0]
    assert "Предыдущий ответ был пустым" in calls[1]


def test_text_first_placeholder_second_ok():
    answers = iter(["Хочу [сумма] рублей", "Обсудим на собеседовании."])
    fields = answer_tasks([text_task()], lambda p: next(answers))
    assert fields == {"task_11_text": "Обсудим на собеседовании."}


def test_text_empty_answers_give_neutral():
    fields = answer_tasks([text_task()], lambda p: "   ")
    assert fields == {"task_11_text": NEUTRAL_TEXT_ANSWER}


def test_text_exception_is_failed_attempt():
    calls = []

    def ask(prompt):
        calls.append(prompt)
        if len(calls) == 1:
            raise RuntimeError("сбой")
        return "Да, готов."

    fields = answer_tasks([text_task()], ask)
    assert fields == {"task_11_text": "Да, готов."}
    assert len(calls) == 2


def test_text_two_exceptions_give_neutral():
    def ask(prompt):
        raise RuntimeError("сбой")

    assert answer_tasks([text_task()], ask) == {
        "task_11_text": NEUTRAL_TEXT_ANSWER
    }


def test_text_without_ai_default_and_custom():
    assert answer_tasks([text_task()], None) == {"task_11_text": "Да"}
    assert answer_tasks([text_task()], None, no_ai_text_answer="Ок") == {
        "task_11_text": "Ок"
    }


def test_link_question_without_ai_uses_refusal():
    task = text_task("<p>Заполните форму https://forms.example/x</p>")
    fields = answer_tasks([task], None, link_refusal=lambda: "Не перехожу")
    assert fields == {"task_11_text": "Не перехожу"}
    # без link_refusal — обычный ответ без AI
    assert answer_tasks([task], None) == {"task_11_text": "Да"}


def test_link_question_with_ai_goes_to_ai():
    task = text_task("<p>Заполните форму https://forms.example/x</p>")
    refusal_calls = []
    fields = answer_tasks(
        [task],
        lambda p: "Предпочту ответить на вопросы здесь.",
        link_refusal=lambda: refusal_calls.append(1) or "отказ",
    )
    assert fields == {"task_11_text": "Предпочту ответить на вопросы здесь."}
    assert not refusal_calls


def test_text_prompt_gets_context():
    seen = []

    def ask(prompt):
        seen.append(prompt)
        return "Да."

    ctx = build_context(resume_text="Python 5 лет")
    answer_tasks([text_task()], ask, ctx)
    assert "Python 5 лет" in seen[0]


# --- reraise ---


def test_reraise_in_choice_branch():
    def ask(prompt):
        raise LimitReached()

    with pytest.raises(LimitReached):
        answer_tasks([choice_task()], ask, reraise=(LimitReached,))


def test_reraise_in_text_branch():
    def ask(prompt):
        raise LimitReached()

    with pytest.raises(LimitReached):
        answer_tasks([text_task()], ask, reraise=(LimitReached,))


def test_other_exceptions_not_reraised():
    def ask(prompt):
        raise RuntimeError()

    fields = answer_tasks(
        [choice_task(), text_task()], ask, reraise=(LimitReached,)
    )
    assert fields["task_228194747"] == "389508164"
    assert fields["task_11_text"] == NEUTRAL_TEXT_ANSWER


# --- id задачи и on_answer ---


def test_task_id_int_and_str_equivalent():
    a = answer_tasks([choice_task(task_id=5)], lambda p: "389508165")
    b = answer_tasks([choice_task(task_id="5")], lambda p: "389508165")
    assert a == b == {"task_5": "389508165"}
    c = answer_tasks([text_task(task_id=7)], None)
    d = answer_tasks([text_task(task_id="7")], None)
    assert c == d == {"task_7_text": "Да"}


def test_on_answer_called_once_per_task():
    calls = []
    tasks = [choice_task(), text_task()]
    answer_tasks(
        tasks,
        lambda p: "389508165" if "[ВАРИАНТЫ]" in p else "Опыт есть.",
        on_answer=lambda q, a: calls.append((q, a)),
    )
    assert calls == [("Готовы к удалёнке?", "Нет"), ("Расскажите об опыте", "Опыт есть.")]


def test_on_answer_called_without_ai():
    calls = []
    answer_tasks(
        [choice_task(), text_task()],
        None,
        on_answer=lambda q, a: calls.append((q, a)),
    )
    assert calls == [("Готовы к удалёнке?", "Да"), ("Расскажите об опыте", "Да")]


def test_module_has_no_forbidden_imports():
    src = open(vt.__file__, encoding="utf-8").read()
    for name in ("operations", "tgbot", "hh_applicant_tool.main"):
        assert f"import {name}" not in src
        assert f"from {name}" not in src
