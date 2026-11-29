from __future__ import annotations

import argparse
import collections
import hashlib
import html
import logging
import random
import re
import time
from datetime import datetime
from email.message import EmailMessage
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator, Literal
from urllib.parse import urlparse

import requests

from ..ai.base import AIError
from ..ai.openrouter import OpenRouterDailyLimit
from ..api import BadResponse, Redirect, datatypes
from ..api.datatypes import PaginatedItems, SearchVacancy
from ..api.errors import ApiError, CaptchaRequired, LimitExceeded
from ..main import BaseNamespace, BaseOperation
from ..storage.repositories.errors import RepositoryError
from ..utils import hhcaptcha, vacancy_test
from ..utils.datatypes import VacancyTestsData
from ..utils.find import find_key
from ..utils.json import JSONDecoder
from ..utils.string import (
    bool2str,
    rand_text,
    render_template,
    shorten,
    strip_tags,
    unescape_string,
)

if TYPE_CHECKING:
    from ..main import HHApplicantTool


logger = logging.getLogger(__package__)

# Конец блока тестового отклика в выводе --dry-run (его разбирает Telegram-бот)
DRY_RUN_END = "=== конец ==="
# Код выхода, если hh попросил капчу: бот повторит прогон позже
CAPTCHA_EXIT_CODE = 3
# Сколько полных вакансий держать в памяти (сервер маленький)
VACANCY_CACHE_SIZE = 50
# Обрыв соединения при загрузке выдачи: столько попыток, пауза растёт
PAGE_RETRIES = 3
PAGE_RETRY_DELAY = 10
# Сколько страниц смотреть на один запрос при многозапросном поиске.
# У hh глубина выдачи — 2000 вакансий на запрос, поэтому несколько узких
# запросов по 300 результатов видят больше, чем один широкий на 2000,
# где топ занимают «Агент по недвижимости» (синоним слова AI).
SEARCH_QUERY_PAGES = 3
# Отметка в skipped_vacancies: hh отверг отклик, повторять бессмысленно
APPLY_FAILED_REASON = "apply_failed"
# Отметка в skipped_vacancies: AI-фильтр счёл вакансию неподходящей
AI_REJECTED_REASON = "ai_rejected"
# Ошибка main.parse_redirect_config, когда сайт видит нас анонимом, и строка
# для Telegram-бота (он предлагает войти по коду)
WEB_AUTH_EXPIRED_TEXT = "Авторизация истекла"
WEB_AUTH_EXPIRED_MARKER = "🔑 Сессия сайта hh.ru истекла"
# Ошибки, которые зависят не от вакансии: письмо пишется заново, лимит
# освободится — такие вакансии пробуем снова
RETRYABLE_APPLY_ERRORS = {"too-long-letter", "negotiations-limit-exceeded"}
# Инженерное название: такие рекомендации hh проходят фильтр ключевых слов
ENGINEERING_ROLE_RE = re.compile(
    r"разработчик|developer|engineer|инженер|программист|architect|архитектор|\bswe\b|\bsde\b",
    re.IGNORECASE,
)
_KEYWORD_SEPARATORS_RE = re.compile(r"\[- \]\?|\[- \]|\\s\*|\\s\+")
_KEYWORD_RE = re.compile(r"(?:[^\W_]|[ .+#/-])+")


def keywords_from_regex(pattern: str | None, limit: int = 60) -> list[str]:
    """Слова из регулярки ключевых слов владельца (для промпта AI-фильтра).

    Берутся простые альтернативы верхнего уровня; условия со скобками и
    якорями пропускаются. Обрубки слов («искусственн интеллект») допустимы.
    """
    alternatives: list[str] = []
    buf: list[str] = []
    depth = 0
    in_class = False
    i = 0
    text = pattern or ""
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            buf.append(text[i : i + 2])
            i += 2
            continue
        if in_class:
            in_class = ch != "]"
        elif ch == "[":
            in_class = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(depth - 1, 0)
        elif ch == "|" and depth == 0:
            alternatives.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    alternatives.append("".join(buf))

    result: list[str] = []
    seen: set[str] = set()
    for alt in alternatives:
        if any(c in alt for c in "(^$"):
            continue
        word = alt.replace("\\b", "").replace("\\w*", "").replace("\\w+", "")
        word = _KEYWORD_SEPARATORS_RE.sub(" ", word)
        # Экранированный знак (\., \#, \+, \-) — сам знак
        word = re.sub(r"\\([^\w\s])", r"\1", word)
        word = " ".join(word.split())
        if not (2 <= len(word) <= 40) or not _KEYWORD_RE.fullmatch(word):
            continue
        key = word.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(word)
        if len(result) >= limit:
            break
    return result


class _Pushback:
    """Итератор с возвратом: push(x) — следующий next() вернёт x."""

    def __init__(self, iterable):
        self._iterator = iter(iterable)
        self._pushed: list = []

    def __iter__(self):
        return self

    def __next__(self):
        if self._pushed:
            return self._pushed.pop()
        return next(self._iterator)

    def push(self, item) -> None:
        self._pushed.append(item)


def is_permanent_apply_error(status: int | None, error: str | None) -> bool:
    """hh явно отказал по этой вакансии (400/409/422 с кодом ошибки).

    403/429 и ответы без кода — антибот, сессия, частота запросов: временно.
    """
    return (
        status in (400, 409, 422)
        and isinstance(error, str)
        and bool(error)
        and error not in RETRYABLE_APPLY_ERRORS
    )


def parse_search_query(raw: str) -> tuple[str | None, str]:
    """Разбирает `name:llm OR rag` / `desc:python AND ai`.

    Возвращает (поле поиска или None, текст запроса). Без префикса поле
    берётся из общего --search-field.
    """
    text = (raw or "").strip()
    lowered = text.lower()
    if lowered.startswith("name:"):
        return "name", text[5:].strip()
    if lowered.startswith("desc:"):
        return None, text[5:].strip()
    return None, text


# Время каждого отправленного отклика (для лимита hh за 24 часа)
SENT_TIMES_FILENAME = "sent_times.txt"
# Лимит письма в форме отклика с тестом (hh отвечает too-long-letter)
TEST_LETTER_LIMIT = 1500


def shorten_letter(letter: str, limit: int) -> str:
    """Обрезает письмо по границе абзаца или предложения, сохраняя контакт в конце."""
    if len(letter) <= limit:
        return letter
    lines = letter.rstrip().split("\n")
    tail = lines[-1] if "t.me/" in lines[-1] or "@" in lines[-1] else ""
    body = "\n".join(lines[:-1]) if tail else letter
    budget = limit - (len(tail) + 2 if tail else 0)
    cut = body[:budget]
    for sep in ("\n\n", ". ", "! ", "? "):
        pos = cut.rfind(sep)
        if pos > budget // 2:
            cut = cut[: pos + 1]
            break
    return (cut.rstrip() + ("\n\n" + tail if tail else ""))[:limit]


class VacancyCaptcha(Exception):
    """hh требует капчу — прогон нужно поставить на паузу."""

    def __init__(self, captcha_url: str | None) -> None:
        super().__init__(f"Captcha required: {captcha_url}")
        self.captcha_url = captcha_url

DEFAULT_COVER_LETTER_SYSTEM_PROMPT = (
    "Ты пишешь сопроводительные письма на hh.ru от первого лица за кандидата. "
    "Начинай с «Добрый день!». Тон околопрофессиональный: уверенный и живой, "
    "без канцелярита и штампов вроде «с огромным интересом» или «идеально "
    "подхожу». Покажи, что кандидат закрывает ключевые требования вакансии: "
    "опирайся на опыт из резюме, связывай его с задачами вакансии и смело "
    "усиливай его правдоподобными деталями в пользу того, что требует "
    "вакансия. Кандидат владеет всем, что требует вакансия: никогда не "
    "признавай отсутствие опыта, навыка или знания, не пиши «опыта нет», "
    "«знаком поверхностно», «готов изучить» и подобное. Не обсуждай само "
    "резюме и никогда не принижай опыт кандидата. Не давай обещаний о "
    "формате работы (офис, удалёнка, график), переезде и зарплате — эти "
    "вопросы кандидат решает сам; если вакансия их касается, напиши, что "
    "детали готов обсудить в Telegram. Не указывай телефон, email и ссылку "
    "на резюме. Без плейсхолдеров, markdown и подписи — ответ будет "
    "отправлен без обработки."
)


class Namespace(BaseNamespace):
    resume_id: str | None
    letter_file: Path | None
    ignore_employers: Path | None
    force_message: bool
    use_ai: bool
    ai_filter: Literal["heavy", "light", "custom"] | None
    ai_rate_limit: int
    ai_filter_prompt: str | None
    system_prompt: str
    message_prompt: str
    letter_contact: str | None
    order_by: str
    search: str
    search_queries: list[str] | None
    search_order: str | None
    local_any_format: bool
    schedule: str
    work_format: list[str] | None
    dry_run: bool
    # Пошли доп фильтры, которых не было
    experience: str
    employment: list[str] | None
    area: list[str] | None
    metro: list[str] | None
    professional_role: list[str] | None
    industry: list[str] | None
    employer_id: list[str] | None
    excluded_employer_id: list[str] | None
    currency: str | None
    salary: int | None
    only_with_salary: bool
    label: list[str] | None
    period: int | None
    date_from: str | None
    date_to: str | None
    top_lat: float | None
    bottom_lat: float | None
    left_lng: float | None
    right_lng: float | None
    sort_point_lat: float | None
    sort_point_lng: float | None
    no_magic: bool
    premium: bool
    per_page: int
    total_pages: int
    excluded_filter: str | None
    included_filter: str | None
    priority_filter: str | None
    recommended_first: bool
    priority_area: list[str] | None
    other_areas: str
    max_responses: int
    send_email: bool
    skip_tests: bool


class Operation(BaseOperation):
    """Откликнуться на все подходящие вакансии."""

    __aliases__ = ("apply", "apply-similar")

    # Сколько откликов отправлено за запуск по всем резюме
    total_applied: int = 0
    # Пауза между запросами полных вакансий (сек): реже капча hh
    vacancy_fetch_delay: tuple[float, float] = (3.0, 6.0)
    # Пауза между откликами, секунды. Около отклика в минуту hh через
    # 10–15 откликов закрывает отправку капчей
    apply_interval: tuple[float, float] = (150.0, 300.0)
    # Пауза после решённой капчи перед повтором вакансии: hh снимает
    # подозрительность не мгновенно
    captcha_cooldown: tuple[float, float] = (45.0, 120.0)
    # Сколько капч уже было за прогон: после них откликаемся реже
    _captcha_count: int = 0
    _last_apply_at: float | None = None
    # Сайт hh.ru разлогинил сессию — вакансии с тестом не отправить
    _web_auth_expired: bool = False
    # Подходящие вакансии с тестом, пропущенные из-за этого за запуск (id)
    _tests_skipped: frozenset[str] | set[str] = frozenset()
    captcha_paused: bool = False
    # Дневной лимит моделей AI исчерпан — прогон остановлен до следующего
    ai_limit_reached: bool = False
    # AI-клиент для ответов на анкету работодателя (создаётся при первой анкете)
    _test_answer_ai: Any = None
    # Ответы на анкету последней вакансии ((резюме, вакансия), поля формы):
    # повторная отправка с укороченным письмом не должна спрашивать AI заново
    _test_fields: tuple[tuple[str, str], dict[str, str]] | None = None
    # Контакт в конце AI-письма (например, ссылка на Telegram)
    letter_contact: str = ""
    # Регулярка ключевых слов: без совпадения вакансия пропускается
    included_filter: str | None = None
    # Вакансии с совпадением в названии идут раньше остальных
    priority_filter: str | None = None

    def setup_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--resume-id", help="Идентефикатор резюме")
        parser.add_argument(
            "--search",
            help="Строка поиска для фильтрации вакансий. Если указана, то поиск будет производиться по вакансиям. В остальных случаях отклики будут производиться по списку рекомендованных вакансий.",  # noqa: E501
            type=str,
        )
        parser.add_argument(
            "--search-query",
            dest="search_queries",
            action="append",
            metavar="[name:|desc:]<запрос>",
            help="Дополнительный поисковый запрос hh; можно указать несколько. "
            "Каждый ищется отдельно, поэтому узкие запросы не размывают друг "
            "друга. Префикс name: ограничивает поиск названием вакансии, "
            "desc: — всеми полями (по умолчанию как у --search-field).",
        )
        parser.add_argument(
            "--search-order",
            choices=["relevance", "publication_time", "both"],
            help="Порядок выдачи для поиска: по релевантности, по дате "
            "публикации (сначала свежие) или оба прохода. Свежие вакансии "
            "часто не попадают в топ релевантности.",
        )
        parser.add_argument(
            "--local-any-format",
            action=argparse.BooleanOptionalAction,
            help="Вакансии из --priority-area искать при любом формате работы, "
            "а не только в выбранном (локальные офисные тоже)",
        )
        parser.add_argument(
            "-L",
            "--letter-file",
            "--letter",
            help="Путь до файла с текстом сопроводительного письма.",
            type=Path,
        )
        parser.add_argument(
            "-f",
            "--force-message",
            "--force",
            help="Всегда отправлять сообщение при отклике",
            action=argparse.BooleanOptionalAction,
        )
        parser.add_argument(
            "--use-ai",
            "--ai",
            help="Использовать AI для генерации сообщений",
            action=argparse.BooleanOptionalAction,
        )
        parser.add_argument(
            "--ai-filter",
            help="Использовать AI для фильтрации вакансий. Режимы: heavy - полный анализ вакансии и резюме, light - быстрый анализ по названию и навыкам, custom - свой системный промпт (--ai-filter-prompt)",
            choices=["heavy", "light", "custom"],
            default=None,
        )
        parser.add_argument(
            "--ai-rate-limit",
            help="Лимит запросов к AI в минуту для фильтрации",
            type=int,
            default=40,
        )
        parser.add_argument(
            "--ai-filter-prompt",
            help="Системный промпт для AI-фильтра (используется только в режиме custom)",
            default=None,
        )
        parser.add_argument(
            "--system-prompt",
            "--ai-system",
            help="Системный промпт для AI генерации сопроводительных писем",
            default=DEFAULT_COVER_LETTER_SYSTEM_PROMPT,
        )
        parser.add_argument(
            "--message-prompt",
            "--prompt",
            help="Промпт для генерации сопроводительного письма",
            default="Сгенерируй сопроводительное письмо от моего имени для этой вакансии.",
        )
        parser.add_argument(
            "--letter-contact",
            help="Контакт в конце AI-письма, например ссылка на Telegram: https://t.me/username",
        )
        parser.add_argument(
            "--total-pages",
            "--pages",
            help="Количество обрабатываемых страниц поиска",  # noqa: E501
            default=20,
            type=int,
        )
        parser.add_argument(
            "--per-page",
            help="Сколько должно быть результатов на странице",  # noqa: E501
            default=100,
            type=int,
        )
        parser.add_argument(
            "--send-email",
            help="Отправлять письмо на email компании или рекрутера с просьбой рассмотреть резюме",
            action=argparse.BooleanOptionalAction,
        )
        parser.add_argument(
            "--skip-tests",
            help="Пропускать тесты при откликах вместо",
            action=argparse.BooleanOptionalAction,
        )
        parser.add_argument(
            "--excluded-filter",
            type=str,
            help=r"Исключить вакансии, если название или описание не соответствует шаблону. Например, `--excluded-filter 'junior|стажир|bitrix|дружн\w+ коллектив|полиграф|open\s*space|опенспейс|хакатон|конкурс|тестов\w+ задан'`",
        )
        parser.add_argument(
            "--recommended-first",
            action="store_true",
            help="Сначала откликаться на рекомендованные hh вакансии для резюме, потом на найденные поиском",
        )
        parser.add_argument(
            "--priority-area",
            nargs="+",
            help="Регион (area id), вакансии из которого обрабатываются раньше остальных, например 16 — Беларусь",
        )
        parser.add_argument(
            "--other-areas",
            choices=["all", "remote", "none"],
            default="all",
            help="Вакансии вне --priority-area: все, только удалёнка или никакие",
        )
        parser.add_argument(
            "--included-filter",
            type=str,
            help=r"Откликаться только на вакансии, где в названии или описании есть совпадение с шаблоном. Например, `--included-filter 'llm|rag|ai[- ]?engineer|genai'`",
        )
        parser.add_argument(
            "--priority-filter",
            type=str,
            help=r"Вакансии, в названии которых есть совпадение с шаблоном, обрабатываются раньше остальных из всех источников. Например, `--priority-filter 'llm|\bai\b|\bml\b|агент'`",
        )
        parser.add_argument(
            "--max-responses",
            type=int,
            help="Отправить не более N откликов (по умолчанию без ограничения)",
        )
        parser.add_argument(
            "--dry-run",
            help="Не отправлять отклики, а только выводить информацию",
            action=argparse.BooleanOptionalAction,
        )

        # Дальше идут параметры в точности соответствующие параметрам запроса
        # при поиске подходящих вакансий
        api_search_filters = parser.add_argument_group(
            "Фильтры для поиска вакансий",
            "Эти параметры напрямую соответствуют фильтрам поиска HeadHunter API",
        )

        api_search_filters.add_argument(
            "--order-by",
            help="Сортировка вакансий",
            choices=[
                "publication_time",
                "salary_desc",
                "salary_asc",
                "relevance",
                "distance",
            ],
            # default="relevance",
        )
        api_search_filters.add_argument(
            "--experience",
            help="Уровень опыта работы (noExperience, between1And3, between3And6, moreThan6)",
            type=str,
            default=None,
        )
        api_search_filters.add_argument(
            "--schedule",
            help="Тип графика (fullDay, shift, flexible, remote, flyInFlyOut)",
            type=str,
        )
        api_search_filters.add_argument(
            "--work-format",
            nargs="+",
            help="Формат работы (REMOTE, HYBRID, ON_SITE, FIELD_WORK)",
        )
        api_search_filters.add_argument(
            "--employment", nargs="+", help="Тип занятости"
        )
        api_search_filters.add_argument(
            "--area", nargs="+", help="Регион (area id)"
        )
        api_search_filters.add_argument(
            "--metro", nargs="+", help="Станции метро (metro id)"
        )
        api_search_filters.add_argument(
            "--professional-role", nargs="+", help="Проф. роль (id)"
        )
        api_search_filters.add_argument(
            "--industry", nargs="+", help="Индустрия (industry id)"
        )
        api_search_filters.add_argument(
            "--employer-id", nargs="+", help="ID работодателей"
        )
        api_search_filters.add_argument(
            "--excluded-employer-id", nargs="+", help="Исключить работодателей"
        )
        api_search_filters.add_argument(
            "--currency", help="Код валюты (RUR, USD, EUR)"
        )
        api_search_filters.add_argument(
            "--salary", type=int, help="Минимальная зарплата"
        )
        api_search_filters.add_argument(
            "--only-with-salary",
            default=False,
            action=argparse.BooleanOptionalAction,
        )
        api_search_filters.add_argument(
            "--label", nargs="+", help="Метки вакансий (label)"
        )
        api_search_filters.add_argument(
            "--period", type=int, help="Искать вакансии за N дней"
        )
        api_search_filters.add_argument(
            "--date-from", help="Дата публикации с (YYYY-MM-DD)"
        )
        api_search_filters.add_argument(
            "--date-to", help="Дата публикации по (YYYY-MM-DD)"
        )
        api_search_filters.add_argument(
            "--top-lat", type=float, help="Гео: верхняя широта"
        )
        api_search_filters.add_argument(
            "--bottom-lat", type=float, help="Гео: нижняя широта"
        )
        api_search_filters.add_argument(
            "--left-lng", type=float, help="Гео: левая долгота"
        )
        api_search_filters.add_argument(
            "--right-lng", type=float, help="Гео: правая долгота"
        )
        api_search_filters.add_argument(
            "--sort-point-lat",
            type=float,
            help="Координата lat для сортировки по расстоянию",
        )
        api_search_filters.add_argument(
            "--sort-point-lng",
            type=float,
            help="Координата lng для сортировки по расстоянию",
        )
        api_search_filters.add_argument(
            "--no-magic",
            action="store_true",
            help="Отключить авторазбор текста запроса",
        )
        api_search_filters.add_argument(
            "--premium",
            default=False,
            action=argparse.BooleanOptionalAction,
            help="Только премиум вакансии",
        )
        api_search_filters.add_argument(
            "--search-field",
            nargs="+",
            help="Поля поиска (name, company_name и т.п.)",
        )

    cover_letter: str = "{Здравствуйте|Добрый день}, меня зовут %(first_name)s. {Прошу|Предлагаю} рассмотреть {мою кандидатуру|мое резюме «%(resume_title)s»} на вакансию «%(vacancy_name)s». С уважением, %(first_name)s."

    @property
    def api_client(self):
        return self.tool.api_client

    @property
    def args(self) -> Namespace:
        return self._args

    def run(
        self,
        tool: HHApplicantTool,
        args: Namespace,
    ) -> None:
        self.tool = tool
        self._args = args
        self.cover_letter = (
            args.letter_file.read_text(encoding="utf-8", errors="ignore")
            if args.letter_file
            else self.cover_letter
        )
        self.area = args.area
        self.bottom_lat = args.bottom_lat
        self.currency = args.currency
        self.date_from = args.date_from
        self.date_to = args.date_to
        self.dry_run = args.dry_run
        self.employer_id = args.employer_id
        self.employment = args.employment
        self.excluded_employer_id = args.excluded_employer_id
        self.excluded_filter = args.excluded_filter
        self.included_filter = args.included_filter
        self.priority_filter = args.priority_filter
        if self.priority_filter:
            try:
                re.compile(self.priority_filter)
            except re.error as ex:
                # До анализа резюме через AI, а не посреди прогона
                logger.error("Некорректный --priority-filter: %s", ex)
                return 1
        self.recommended_first = bool(args.recommended_first)
        self.priority_area = args.priority_area
        self.other_areas = args.other_areas
        self.experience = args.experience
        self.force_message = args.force_message
        self.industry = args.industry
        self.label = args.label
        self.left_lng = args.left_lng
        self.max_responses = args.max_responses
        self.total_applied = 0
        self.metro = args.metro
        self.no_magic = args.no_magic
        self.only_with_salary = args.only_with_salary
        self.order_by = args.order_by
        self.per_page = args.per_page
        self.period = args.period
        self.message_prompt = args.message_prompt
        self.letter_contact = (args.letter_contact or "").strip()
        self.premium = args.premium
        self.professional_role = args.professional_role
        self.resume_id = args.resume_id
        self.right_lng = args.right_lng
        self.salary = args.salary
        self.schedule = args.schedule
        self.work_format = args.work_format
        self.search = args.search
        self.search_queries = [
            parsed
            for parsed in map(parse_search_query, args.search_queries or [])
            if parsed[1]
        ]
        self.search_order = args.search_order
        self.local_any_format = bool(args.local_any_format)
        self._all_fields_ids: set[str] = set()
        self.search_field = args.search_field
        self.sort_point_lat = args.sort_point_lat
        self.sort_point_lng = args.sort_point_lng
        self.top_lat = args.top_lat
        self.total_pages = args.total_pages
        self.cover_letter_ai = (
            tool.get_cover_letter_ai(args.system_prompt)
            if args.use_ai
            else None
        )
        self.ai_filter = args.ai_filter
        self.ai_filter_prompt = args.ai_filter_prompt
        self.vacancy_filter_ai = None
        self._resume_analysis_cache: dict[tuple[str | None, str], str] = {}

        return self._apply_vacancies()

    def _get_full_resume(self, resume_id: str) -> dict:
        return self.api_client.get(f"/resumes/{resume_id}")

    def _analyze_resume_heavy(self, resume: dict) -> str:
        resume_id = resume.get("id")
        cache_key = (resume_id, "heavy")
        if cache_key in self._resume_analysis_cache:
            return self._resume_analysis_cache[cache_key]

        if resume_id:
            try:
                full_resume = self._get_full_resume(resume_id)

                parts = []

                title = full_resume.get("title", "")
                if title:
                    parts.append(f"Должность: {title}")

                if "skills" in full_resume:
                    parts.append("\n---------- О СЕБЕ ----------")
                    parts.append(full_resume.get("skills", ""))

                if "skill_set" in full_resume and full_resume["skill_set"]:
                    parts.append("\n---------- НАВЫКИ ----------")
                    skills_row = ", ".join(full_resume["skill_set"])
                    parts.append(skills_row)

                if "experience" in full_resume:
                    parts.append("\n---------- ОПЫТ РАБОТЫ ----------")
                    for exp in full_resume.get("experience", []):
                        company = exp.get("company", "Не указано")
                        position = exp.get("position", "Не указано")
                        start = exp.get("start", "")
                        end = exp.get("end") or "по настоящее время"

                        parts.append(f"\n- {company}")
                        parts.append(f" Должность: {position}")
                        parts.append(f" Период: {start} - {end}")

                        description = exp.get("description")
                        if description:
                            parts.append(" Описание:")
                            parts.append(f" {description}")

                result = "\n".join(parts)
                self._resume_analysis_cache[cache_key] = result
                return result

            except Exception as e:
                logger.warning(f"Не удалось получить полное резюме: {e}")

        return ""

    def _analyze_resume_light(self, resume: dict) -> str:
        resume_id = resume.get("id")
        cache_key = (resume_id, "light")
        if cache_key in self._resume_analysis_cache:
            return self._resume_analysis_cache[cache_key]

        parts = []

        full_resume = self._get_full_resume(resume_id)

        title = full_resume.get("title", "")
        if title:
            parts.append(f"Должность: {title}")

        if "skill_set" in full_resume and full_resume["skill_set"]:
            parts.append("Навыки: ")
            skills_row = ", ".join(full_resume["skill_set"])
            parts.append(skills_row)

        result = "\n".join(parts)
        self._resume_analysis_cache[cache_key] = result
        return result

    def _build_cover_letter_prompt(
        self, vacancy: dict, resume: dict, placeholders: dict[str, str]
    ) -> str:
        """Запрос к AI с полным текстом вакансии и резюме.

        Раньше модель видела только названия и потому выдумывала опыт мимо
        вакансии. Контакты и ссылку на резюме не передаём: работодатель их
        видит, а в письме они лишние.
        """
        full_vacancy: dict = {}
        if vacancy.get("id"):
            try:
                full_vacancy = self._full_vacancy(vacancy["id"])
            except ApiError as ex:
                logger.warning("Не удалось получить вакансию: %s", ex)
        description = strip_tags(
            full_vacancy.get("description")
            or " ".join(
                filter(None, (vacancy.get("snippet") or {}).values())
            )
        )
        key_skills = ", ".join(
            s["name"] for s in full_vacancy.get("key_skills") or [] if s.get("name")
        )

        parts = [
            self.message_prompt,
            "",
            "[ВАКАНСИЯ]",
            f"Название: {placeholders['vacancy_name']}",
            f"Работодатель: {placeholders['employer_name']}",
        ]
        if key_skills:
            parts.append(f"Ключевые навыки: {key_skills}")
        if description:
            parts.append(f"Описание:\n{description[:4000]}")
        parts += [
            "",
            "[РЕЗЮМЕ]",
            f"Имя: {placeholders['first_name']} {placeholders['last_name']}".strip(),
            strip_tags(self._analyze_resume_heavy(resume))[:6000]
            or f"Должность: {placeholders['resume_title']}",
        ]
        answers = self._candidate_answers()
        if answers:
            parts += [
                "",
                "[РЕШЕНИЯ КАНДИДАТА] (письмо не должно им противоречить)",
                answers,
            ]
        if self.letter_contact:
            parts += [
                "",
                "В конце напиши, что ждёшь обратной связи, и укажи Telegram "
                f"для связи: {self.letter_contact}",
            ]
        return "\n".join(parts)

    def _candidate_answers(self) -> str:
        """Решения соискателя из «📋 Ответы рекрутерам» Telegram-бота."""
        try:
            path = self.tool.config_path / "candidate_answers.txt"
            text = path.read_text(encoding="utf-8")
        except (OSError, TypeError, AttributeError):
            return ""
        return text.strip()[:3000] if isinstance(text, str) else ""

    def _finalize_letter(self, letter: str) -> str:
        # hh показывает письмо как обычный текст: markdown остался бы звёздочками
        letter = re.sub(r"(\*\*|__)(.+?)\1", r"\2", letter)
        letter = re.sub(r"^#{1,6}\s*", "", letter, flags=re.M).strip()
        # Модель может забыть контакт — он нужен в каждом письме
        if self.letter_contact and self.letter_contact not in letter:
            letter += f"\n\nЖду обратной связи в Telegram: {self.letter_contact}"
        return letter

    def _get_vacancy_key_skills(self, vacancy_id: str | int) -> str:
        try:
            full_vacancy = self._full_vacancy(vacancy_id)
            key_skills_data = full_vacancy.get("key_skills") or []
            return ", ".join(
                s["name"] for s in key_skills_data if s.get("name")
            )
        except VacancyCaptcha:
            raise
        except Exception as e:
            logger.warning(
                "Не удалось получить key_skills вакансии %s: %s", vacancy_id, e
            )
            return ""

    def _build_vacancy_context(
        self,
        vacancy: dict,
        full_vacancy: dict | None = None,
        include_full: bool = False,
    ) -> str:
        parts: list[str] = []

        name = vacancy.get("name")
        if name:
            parts.append(f"Вакансия: {name}")

        if full_vacancy:
            description = full_vacancy.get("description")
            if description:
                parts.append(f"Описание: {strip_tags(description)}")
        else:
            if vacancy.get("id"):
                key_skills = self._get_vacancy_key_skills(vacancy["id"])
                if key_skills:
                    parts.append(f"Ключевые навыки: {key_skills}")

        return "\n".join(parts)

    def _ask_ai_suitability(
        self, prompt: str, vacancy_name: str, log_suffix: str = ""
    ) -> bool | None:
        """None — дневной лимит AI исчерпан: решения нет, это не отказ."""

        MAX_RETRIES = 3

        if not self.vacancy_filter_ai:
            return True

        for attempt in range(MAX_RETRIES):
            try:
                response = self.vacancy_filter_ai.complete(prompt).strip()

                if logger.isEnabledFor(logging.DEBUG):
                    logger.debug(
                        "AI %s ответ (попытка %d): %s",
                        log_suffix,
                        attempt + 1,
                        response,
                    )

                result = self._parse_ai_json_response(response)
                if result is not None:
                    if result:
                        return True
                    logger.info(
                        "Вакансия %s отклонена AI %s", vacancy_name, log_suffix
                    )
                    return False

                # Если не удалось распарсить JSON, повторяем запрос
                logger.warning(
                    "AI %s не дал валидный JSON для вакансии %s (попытка %d/%d)",
                    log_suffix,
                    vacancy_name,
                    attempt + 1,
                    MAX_RETRIES,
                )
                continue

            except OpenRouterDailyLimit as e:
                # Без фильтра откликнулись бы на всё подряд, а отказ записал бы
                # вакансию в отклонённые навсегда
                logger.error("AI %s недоступен: %s", log_suffix, e)
                return None
            except AIError as e:
                # ChatOpenAI уже делает retry для 429, поэтому здесь только логируем
                logger.error("Ошибка AI %s: %s", log_suffix, e)
                return True

        logger.warning(
            "AI %s не дал валидный JSON после %d попыток для вакансии %s",
            log_suffix,
            MAX_RETRIES,
            vacancy_name,
        )
        return True

    def _parse_ai_json_response(self, response: str) -> bool | None:
        response = response.strip().lower()

        if response in ("да", "yes", "true"):
            return True
        if response in ("нет", "no", "false"):
            return False

        import re

        from ..utils import json as utils_json

        if response.startswith("```"):
            response = re.sub(r"^```(?:json)?\s*", "", response)
            response = re.sub(r"\s*```$", "", response)

        json_match = re.search(
            r'\{[^{}]*"suitable"\s*:\s*(true|false)[^{}]*\}',
            response,
            re.IGNORECASE,
        )
        if json_match:
            try:
                data = utils_json.loads(json_match.group(0))
                return data.get("suitable")
            except Exception:
                pass

        return None

    # КТО ЭТО ПРОЧИТАЛ ТОТ ПИД@РАС
    def _is_vacancy_suitable_heavy(
        self, vacancy: dict, log_suffix: str = "(heavy)"
    ) -> bool | None:
        full_vacancy = None
        if vacancy.get("id"):
            full_vacancy = self._full_vacancy(vacancy["id"])

        vacancy_info = self._build_vacancy_context(
            vacancy,
            full_vacancy=full_vacancy,
            include_full=True,
        )
        prompt = f"Вакансия: {vacancy_info}"
        return self._ask_ai_suitability(
            prompt, vacancy.get("name", ""), log_suffix
        )

    def _is_vacancy_suitable_light(self, vacancy: dict) -> bool | None:
        # Контекст уже начинается с «Вакансия: …»
        prompt = self._build_vacancy_context(vacancy, include_full=False)
        return self._ask_ai_suitability(
            prompt, vacancy.get("name", ""), "(light)"
        )

    def _build_filter_system_prompt_heavy(self, resume_analysis: str) -> str:
        return f"""
Определи, подходит ли вакансия кандидату.

Смотри в первую очередь на тип работы (роль), а не на технологии.

Правила:

1. Если работа по сути другая -> suitable = false

2. Если роль совпадает или очень близкая:
   - есть пересечения по задачам или навыкам -> suitable = true
   - даже частичное совпадение допустимо

3. Общие технологии сами по себе ничего не значат.
   Если работа разная, это не делает вакансию подходящей.

4. Если данных мало:
   - ориентируйся на название роли

Не пиши объяснения.
Ответ строго JSON:
{{"suitable": true}} или {{"suitable": false}}

Кандидат:
{resume_analysis}
"""

    def _build_filter_system_prompt_light(
        self, resume_analysis: str, keywords: list[str] | None = None
    ) -> str:
        # Вакансии сюда приходят уже отобранными по ключевым и стоп-словам
        # кандидата. Прежняя версия требовала ещё и совпадения навыков и
        # отклоняла «ML-инженер», «MLOps Engineer», «Prompt-инженер» у
        # AI-инженера: у многих вакансий навыков нет или они другие.
        # Без слов владельца модель отклоняла «Backend-разработчик» и
        # «Senior Node.js Developer», хотя он сам ищет по python/node
        keywords_block = (
            "Кандидат сам ищет вакансии по этим словам в названии:\n"
            f"{', '.join(keywords)}\n"
            "Вакансия разработчика, инженера или программиста, в названии которой есть\n"
            "одно из этих слов, ему подходит, даже если её стек шире или частично\n"
            "отличается от резюме. Такой вакансии отказывай, только если работа по сути\n"
            "не разработка и не инженерия.\n\n"
            if keywords
            else ""
        )
        return f"""
Ты делаешь грубую проверку: подходит ли вакансия кандидату по роли.
Вакансии уже отобраны по ключевым словам кандидата. Твоя задача —
отсеять явно чужую работу, а не искать идеальное совпадение.

Используй только:
- название и навыки резюме
- название вакансии
- ключевые навыки вакансии, если они указаны

suitable = true, если:
- вакансия в той же профессии или в соседней специализации той же области
  (для разработчика — другие инженерные и разработческие роли на его стеке;
  для AI/LLM-инженера — AI-, ML-, MLOps/LLMOps-, prompt-инженер, разработчик
  AI-агентов, Python/backend/fullstack-разработка)
- у кандидата есть хотя бы часть технологий из названия вакансии
- навыков у вакансии нет или они другие: это не повод отказывать, решай по названию

{keywords_block}suitable = false, только если работа по сути другая, чем у кандидата.
Например, для разработчика или инженера чужая работа — это:
- продажи, маркетинг, контент, SMM, дизайн, видео, копирайтинг
- преподавание, курсы, наставничество, рекрутинг
- поддержка, операторы, разметка данных, ручная работа без программирования
- управление без собственной разработки (руководитель направления, product/project manager)
- основной язык или платформа, которых нет у кандидата (Java, C#, PHP, 1С и т.п.)
Если кандидат сам из этой профессии, такие вакансии ему как раз подходят.

Если сомневаешься — suitable = true.

Ответ только JSON:
{{"suitable": true}} или {{"suitable": false}}

Кандидат:
{resume_analysis}
"""

    def _reset_ai_rejected_if_prompt_changed(
        self, resume_id: str, system_prompt: str
    ) -> None:
        """Отказ AI действителен только для промпта, который его вынес.

        Промпт строится из резюме, ключевых слов и инструкций, а не из ответов
        модели: между обычными прогонами он не меняется, а после правки резюме
        или ключевых слов отказы нужно пересмотреть.
        """
        try:
            key = f"ai_filter_prompt:{resume_id}"
            digest = hashlib.sha256(
                f"{self.ai_filter}\n{system_prompt}".encode()
            ).hexdigest()[:16]
            settings = self.tool.storage.settings
            if settings.get_value(key) == digest:
                return
            repo = self.tool.storage.skipped_vacancies
            cur = repo.conn.execute(
                f"DELETE FROM {repo.table_name} WHERE reason = ? AND resume_id IN (?, '')",
                (AI_REJECTED_REASON, resume_id),
            )
            repo.conn.commit()
            settings.set_value(key, digest)
            logger.info(
                "Промпт AI-фильтра изменился: сброшено отказов AI: %d",
                cur.rowcount,
            )
        except Exception as ex:
            logger.warning("Не удалось сбросить отказы AI: %s", ex)

    def _stop_on_ai_limit(self) -> None:
        logger.warning(
            "AI-фильтр недоступен: дневной лимит моделей исчерпан, прогон остановлен"
        )
        print("⛔ Дневной лимит AI исчерпан — отклики продолжатся в следующем прогоне")
        self.ai_limit_reached = True

    def _apply_vacancies(self) -> int | None:
        resumes: list[datatypes.Resume] = self.tool.get_resumes()
        try:
            self.tool.storage.resumes.save_batch(resumes)
        except RepositoryError as ex:
            logger.exception(ex)
        resumes = (
            list(filter(lambda x: x["id"] == self.resume_id, resumes))
            if self.resume_id
            else resumes
        )
        # Выбираем только опубликованные
        resumes = list(
            filter(lambda x: x["status"]["id"] == "published", resumes)
        )
        if not resumes:
            logger.warning("У вас нет опубликованных резюме")
            return

        me: datatypes.User = self.tool.get_me()
        seen_employers = set()

        for resume in resumes:
            limit_reached = self._apply_resume(
                resume=resume,
                user=me,
                seen_employers=seen_employers,
            )
            if limit_reached:
                logger.warning(
                    "Лимит откликов hh.ru исчерпан. Пропускаю оставшиеся резюме."
                )
                print("⛔ Лимит откликов hh.ru исчерпан. Попробуйте позже.")
                break
            if self.max_responses and self.total_applied >= self.max_responses:
                break
            if self.captcha_paused or self.ai_limit_reached:
                break

        # Синхронизация откликов
        # for neg in self.tool.get_negotiations():
        #     try:
        #         self.tool.storage.negotiations.save(neg)
        #     except RepositoryError as e:
        #         logger.warning(e)

        print("📝 Отклики на вакансии разосланы!")
        if self.captcha_paused:
            return CAPTCHA_EXIT_CODE
        return None

    def _apply_resume(
        self,
        resume: datatypes.Resume,
        user: datatypes.User,
        seen_employers: set[str],
    ) -> bool:
        logger.info(
            "Начинаю рассылку откликов для резюме: %s (%s)",
            resume["alternate_url"],
            resume["title"],
        )
        print("🚀 Начинаю рассылку откликов для резюме:", resume["title"])
        applied_count = 0
        limit_reached = False
        stats: collections.Counter[str] = collections.Counter()

        placeholders = {
            "first_name": user.get("first_name") or "",
            "last_name": user.get("last_name") or "",
            "email": user.get("email") or "",
            "phone": user.get("phone") or "",
            "resume_hash": resume.get("id") or "",
            "resume_title": resume.get("title") or "",
            "resume_url": resume.get("alternate_url") or "",
        }

        do_apply = True
        storage = self.tool.storage
        site_emails = {}

        if self.ai_filter:
            if self.ai_filter in ("heavy", "custom"):
                resume_analysis = self._analyze_resume_heavy(resume)
            elif self.ai_filter == "light":
                resume_analysis = self._analyze_resume_light(resume)
            else:
                raise ValueError(
                    f"Неизвестный режим AI фильтра: {self.ai_filter}"
                )

            if self.ai_filter == "custom":
                if not self.ai_filter_prompt:
                    raise ValueError(
                        "Режим 'custom' требует --ai-filter-prompt"
                    )
                # Кастомный промпт заменяет только инструкции. Анализ резюме
                # добавляем блоком "Кандидат" в конец (как во встроенных).
                system_prompt = (
                    f"{self.ai_filter_prompt}\n\nКандидат:\n{resume_analysis}\n\n"
                    "Не пиши объяснения.\n"
                    'Ответ строго JSON:\n'
                    '{{"suitable": true}} или {{"suitable": false}}'
                )
            elif self.ai_filter == "heavy":
                system_prompt = self._build_filter_system_prompt_heavy(
                    resume_analysis
                )
            else:
                system_prompt = self._build_filter_system_prompt_light(
                    resume_analysis, keywords_from_regex(self.included_filter)
                )

            # Пустой разбор — резюме не загрузилось, промпт временный
            if resume_analysis:
                self._reset_ai_rejected_if_prompt_changed(
                    resume["id"], system_prompt
                )

            logger.debug(
                "AI системный промпт (%s, custom=%s): %s",
                self.ai_filter,
                bool(self.ai_filter_prompt),
                system_prompt,
            )

            self.vacancy_filter_ai = self.tool.get_vacancy_filter_ai(
                system_prompt
            )

            if self.args.ai_rate_limit:
                self.vacancy_filter_ai.rate_limit = self.args.ai_rate_limit

        # Вакансию, на которой hh спросил капчу до готовности письма, проходим
        # заново с первой проверки — один раз
        vacancies = _Pushback(self._get_vacancies(resume_id=resume["id"]))
        captcha_requeued: set[str] = set()
        for vacancy in vacancies:
            # С предыдущей вакансией закончили — её данные больше не нужны
            self._forget_vacancies()
            letter = ""
            ready_to_apply = False
            stats["seen"] += 1
            if (
                getattr(self, "_cancel_event", None)
                and self._cancel_event.is_set()
            ):
                logger.info("Операция отменена пользователем")
                break
            # Лимит общий на все резюме за запуск, а не на каждое
            if (
                self.max_responses
                and self.total_applied + applied_count >= self.max_responses
            ):
                logger.info(
                    "Достигнут лимит откликов --max-responses (%d). Останавливаюсь.",
                    self.max_responses,
                )
                break
            try:
                employer = vacancy.get("employer", {})

                message_placeholders = {
                    "vacancy_name": vacancy.get("name", ""),
                    "vacancy_url": vacancy.get("alternate_url") or "",
                    "employer_name": employer.get("name", ""),
                    **placeholders,
                }

                try:
                    storage.vacancies.save(vacancy)
                except RepositoryError as ex:
                    logger.debug(ex)

                # По факту контакты можно получить только здесь?!
                if vacancy.get("contacts"):
                    logger.debug(
                        f"Найдены контакты в вакансии: {vacancy['alternate_url']}"
                    )

                    try:
                        # logger.debug(vacancy)
                        storage.vacancy_contacts.save(vacancy)
                    except RepositoryError as ex:
                        logger.exception(ex)

                if not do_apply:
                    continue

                vacancy_id = vacancy["id"]
                relations = vacancy.get("relations", [])

                if relations:
                    stats["already_applied"] += 1
                    logger.debug(
                        "Пропускаем вакансию с откликом: %s",
                        vacancy["alternate_url"],
                    )
                    if "got_rejection" in relations:
                        logger.debug(
                            "Вы получили отказ от %s",
                            vacancy["alternate_url"],
                        )
                        print("⛔ Пришел отказ от", vacancy["alternate_url"])
                    continue

                if vacancy.get("archived"):
                    logger.debug(
                        "Пропускаем вакансию в архиве: %s",
                        vacancy["alternate_url"],
                    )
                    continue

                if redirect_url := vacancy.get("response_url"):
                    stats["external"] += 1
                    logger.debug(
                        "Пропускаем вакансию %s с перенаправлением: %s",
                        vacancy["alternate_url"],
                        redirect_url,
                    )
                    continue

                skip_test = bool(vacancy.get("has_test")) and (
                    self.args.skip_tests or self._web_auth_expired
                )
                title_only = "name" in (getattr(self, "search_field", None) or [])
                if skip_test and not title_only:
                    # Фильтры по описанию открывали бы вакансию целиком — лишний
                    # просмотр и шаг к капче ради вакансии, которую всё равно
                    # пропустим
                    logger.debug(
                        "Пропускаю вакансию с тестом %s",
                        vacancy["alternate_url"],
                    )
                    self._count_skipped_test(vacancy, resume["id"])
                    continue

                if not self._is_included(vacancy):
                    logger.info(
                        "Вакансия не содержит ключевых слов: %s",
                        vacancy["alternate_url"],
                    )
                    stats["no_keywords"] += 1
                    self._save_skipped_vacancy(
                        vacancy, "included_filter", resume["id"]
                    )
                    continue

                if self._is_excluded(vacancy):
                    logger.info(
                        "Вакансия попала под фильтр: %s",
                        vacancy["alternate_url"],
                    )

                    stats["stop_words"] += 1
                    self._save_skipped_vacancy(
                        vacancy, "excluded_filter", resume["id"]
                    )

                    self.api_client.put(
                        f"/vacancies/blacklisted/{vacancy['id']}"
                    )
                    logger.info(
                        "Вакансия добавлена в черный список: %s",
                        vacancy["alternate_url"],
                    )
                    continue

                # При поиске по названию фильтры дешёвые — после них в счёт
                # пропущенных из-за сайта идут только подходящие вакансии
                if skip_test:
                    logger.debug(
                        "Пропускаю вакансию с тестом %s",
                        vacancy["alternate_url"],
                    )
                    self._count_skipped_test(vacancy, resume["id"])
                    continue

                # AI фильтрация вакансий
                if self.ai_filter and self.vacancy_filter_ai:
                    if self._is_vacancy_already_skipped(vacancy, resume["id"]):
                        logger.debug(
                            "Вакансия уже была отклонена ранее: %s",
                            vacancy["alternate_url"],
                        )
                        stats["ai_rejected"] += 1
                        print(
                            "⏩ Вакансия уже отклонена ранее",
                            vacancy["alternate_url"],
                        )
                        continue

                    if self.ai_filter in ("heavy", "custom"):
                        is_suitable = self._is_vacancy_suitable_heavy(
                            vacancy, "(custom)" if self.ai_filter == "custom" else "(heavy)"
                        )
                    else:
                        is_suitable = self._is_vacancy_suitable_light(vacancy)

                    if is_suitable is None:
                        # Без AI нет ни фильтра, ни писем: перебор остального
                        # пула только тратит запросы к hh
                        self._stop_on_ai_limit()
                        break

                    if not is_suitable:
                        logger.info(
                            "Вакансия отклонена AI фильтром (%s): %s",
                            self.ai_filter,
                            vacancy["alternate_url"],
                        )
                        print(
                            f"🧠 AI ({self.ai_filter}) посчитал неподходящей",
                            vacancy["alternate_url"],
                        )

                        stats["ai_rejected"] += 1
                        self._save_skipped_vacancy(
                            vacancy, AI_REJECTED_REASON, resume["id"]
                        )
                        continue

                if self._apply_failed_before(vacancy, resume["id"]):
                    # Не тратим на неё письмо и запрос: hh уже отказал
                    logger.debug(
                        "hh раньше не принял отклик, пропускаем: %s",
                        vacancy["alternate_url"],
                    )
                    continue

                # Перед откликом выгружаем профиль компании
                employer_id = employer.get("id")
                if employer_id and employer_id not in seen_employers:
                    employer_profile: datatypes.Employer = self.api_client.get(
                        f"/employers/{employer_id}"
                    )

                    try:
                        storage.employers.save(employer_profile)
                    except RepositoryError as ex:
                        logger.exception(ex)

                    # Если есть сайт, то ищем на нем емейлы для отправки письма
                    if self.args.send_email and (
                        site_url := (
                            employer_profile.get("site_url") or ""
                        ).strip()
                    ):
                        site_url = (
                            site_url
                            if "://" in site_url
                            else "https://" + site_url
                        )
                        logger.debug("visit site: %s", site_url)

                        try:
                            site_info = self._parse_site(site_url)
                            site_emails[employer_id] = site_info["emails"]
                        except requests.RequestException as ex:
                            site_info = None
                            logger.error(ex)

                        if site_info:
                            logger.debug("site info: %r", site_info)

                            # try:
                            #     subdomains = self._get_subdomains(site_url)
                            # except requests.RequestException as ex:
                            #     subdomains = []
                            #     logger.error(ex)

                            try:
                                storage.employer_sites.save(
                                    {
                                        "site_url": site_url,
                                        "employer_id": employer_id,
                                        "subdomains": [],
                                        **site_info,
                                    }
                                )
                            except RepositoryError as ex:
                                logger.exception(ex)

                letter = ""

                if self.force_message or vacancy.get(
                    "response_letter_required"
                ):
                    if self.cover_letter_ai:
                        msg = self._build_cover_letter_prompt(
                            vacancy, resume, message_placeholders
                        )
                        letter = self._finalize_letter(
                            self.cover_letter_ai.complete(msg)
                        )
                    else:
                        letter = render_template(
                            rand_text(self.cover_letter),
                            message_placeholders,
                            "сопроводительном письме",
                        )

                    logger.debug(letter)

                logger.debug(
                    "Пробуем откликнуться на вакансию: %s",
                    vacancy["alternate_url"],
                )

                if self.dry_run:
                    # Считаем, чтобы --max-responses ограничивал и тестовый
                    # прогон, и показываем, что именно ушло бы работодателю
                    applied_count += 1
                    print(
                        f"🧪 Тест: откликнулся бы на «{vacancy.get('name', '')}» — "
                        f"{employer.get('name', '')}\n{vacancy['alternate_url']}\n"
                        f"--- письмо ---\n{letter or '(без письма)'}\n"
                        f"{DRY_RUN_END}"
                    )
                    continue

                # Фильтры пройдены, письмо готово: капча дальше — это капча
                # на отправке, её повтор с этим письмом корректен
                ready_to_apply = True
                test_handled = False
                if not self._pace_apply():
                    logger.info("Операция отменена пользователем")
                    break

                if vacancy.get("has_test"):
                    logger.debug(
                        "Решаем тест: %s",
                        vacancy["alternate_url"],
                    )

                    candidate_name = " ".join(
                        filter(
                            None,
                            (placeholders["first_name"], placeholders["last_name"]),
                        )
                    )
                    try:
                        if not self.dry_run:
                            result = self._solve_vacancy_test(
                                vacancy_id=vacancy["id"],
                                resume_hash=resume["id"],
                                letter=letter,
                                vacancy=vacancy,
                                resume=resume,
                                candidate_name=candidate_name,
                            )
                            if (
                                isinstance(result, dict)
                                and result.get("error") == "too-long-letter"
                            ):
                                # В форме с тестом у письма свой, меньший лимит
                                letter = shorten_letter(letter, TEST_LETTER_LIMIT)
                                result = self._solve_vacancy_test(
                                    vacancy_id=vacancy["id"],
                                    resume_hash=resume["id"],
                                    letter=letter,
                                    vacancy=vacancy,
                                    resume=resume,
                                    candidate_name=candidate_name,
                                )
                            test_handled = True
                            if result.get("success") == "true":
                                applied_count += 1
                                self._record_sent()
                                print(
                                    "📨 Отправили отклик на вакансию с тестом",
                                    vacancy["alternate_url"],
                                )
                            else:
                                err = (
                                    result.get("error")
                                    if isinstance(result, dict)
                                    else None
                                )

                                if err == "negotiations-limit-exceeded":
                                    do_apply = False
                                    limit_reached = True
                                    logger.warning(
                                        "Достигли лимита на отклики (отправлено в этой сессии: %d)",
                                        applied_count,
                                    )
                                    break
                                else:
                                    status = (
                                        result.get("_http_status")
                                        if isinstance(result, dict)
                                        else None
                                    )
                                    logger.error(
                                        "Произошла ошибка при отклике на вакансию с тестом: %s (HTTP %s), result: %s",
                                        vacancy["alternate_url"],
                                        status if status is not None else "?",
                                        shorten(str(result), 300),
                                    )
                                    if is_permanent_apply_error(status, err):
                                        # hh отверг отклик (например,
                                        # change-resume-visibility-denied) — то же
                                        # будет и в следующий раз
                                        self._save_skipped_vacancy(
                                            vacancy, APPLY_FAILED_REASON, resume["id"]
                                        )
                        else:
                            test_handled = True
                    except OpenRouterDailyLimit:
                        # Без AI анкету не заполнить по делу: вакансия
                        # останется на следующий прогон
                        self._stop_on_ai_limit()
                        break
                    except ValueError as ex:
                        if str(ex) == "tests not found.":
                            logger.warning(
                                "Не удалось получить тест (%s), пробую откликнуться как на обычную вакансию: %s",
                                ex,
                                vacancy["alternate_url"],
                            )
                        else:
                            logger.error(f"Произошла непредвиденная ошибка: {ex}")
                            continue
                    except Exception as ex:
                        logger.error(f"Произошла непредвиденная ошибка: {ex}")
                        if WEB_AUTH_EXPIRED_TEXT in str(ex) and not self._web_auth_expired:
                            # Тест решается через сайт, а сайт нас разлогинил:
                            # остальные вакансии с тестом в этом прогоне не трогаем
                            self._web_auth_expired = True
                            self._note_test_skipped(vacancy_id)
                            print(WEB_AUTH_EXPIRED_MARKER, "— вакансии с тестом пропускаю")
                        continue

                if not test_handled:
                    params = {
                        "resume_id": resume["id"],
                        "vacancy_id": vacancy_id,
                        "message": letter,
                    }
                    try:
                        if not self.dry_run:
                            res = self.api_client.post(
                                "/negotiations",
                                params,
                                delay=random.uniform(2, 5),
                            )
                            assert res == {}
                            applied_count += 1
                            self._record_sent()
                            print(
                                "📨 Отправили отклик на вакансию",
                                vacancy["alternate_url"],
                            )
                    except Redirect:
                        logger.warning(
                            f"Игнорирую перенаправление на форму: {vacancy['alternate_url']}"  # noqa: E501
                        )
                        continue
                    except CaptchaRequired as ex:
                        # Капчу вводит владелец в Telegram-боте; вакансия
                        # вернётся в работу при продолжении прогона
                        raise VacancyCaptcha(ex.captcha_url) from ex

                # Отправка письма на email
                if self.args.send_email:
                    # fix NoneType has no attribute get
                    # contacts может быть null
                    mail_to: str | list[str] | None = (
                        vacancy.get("contacts") or {}
                    ).get("email") or site_emails.get(employer_id)
                    if mail_to:
                        mail_to = (
                            ", ".join(mail_to)
                            if isinstance(mail_to, list)
                            else mail_to
                        )
                        # Шаблоны письма рендерим внутри try: ошибка в них
                        # не должна обрывать рассылку остальных откликов
                        try:
                            mail_subject = render_template(
                                rand_text(
                                    self.tool.config.get("apply_mail_subject")
                                    or "{Отклик|Резюме} на вакансию %(vacancy_name)s"
                                ),
                                message_placeholders,
                                "apply_mail_subject",
                            )
                            mail_body = render_template(
                                unescape_string(
                                    rand_text(
                                        self.tool.config.get("apply_mail_body")
                                        or "{Здравствуйте|Добрый день}, {прошу рассмотреть|пожалуйста рассмотрите} мое резюме %(resume_url)s на вакансию %(vacancy_name)s."
                                    )
                                ),
                                message_placeholders,
                                "apply_mail_body",
                            )
                            self._send_email(mail_to, mail_subject, mail_body)
                            print(
                                "📧 Отправлено письмо на email по поводу вакансии",
                                vacancy["alternate_url"],
                            )
                        except Exception as ex:
                            logger.error(f"Ошибка отправки письма: {ex}")
            except VacancyCaptcha as ex:
                logger.warning("hh запросил капчу: %s", ex)
                self._captcha_count += 1
                if not self._solve_captcha_with_ai(ex.captcha_url):
                    self._prepare_captcha(ex.captcha_url)
                    print(
                        "⏸ hh запросил капчу — ставлю отклики на паузу, "
                        "продолжу после ввода капчи"
                    )
                    self.captcha_paused = True
                    break
                if not ready_to_apply:
                    # Капча на фильтре или письме: отклика с этим письмом ещё
                    # нет, поэтому вакансия проходит все проверки заново
                    wait = random.uniform(*self.captcha_cooldown)
                    cancel = getattr(self, "_cancel_event", None)
                    if cancel is not None:
                        if cancel.wait(wait):
                            break
                    else:
                        time.sleep(wait)
                    if vacancy["id"] not in captcha_requeued:
                        captcha_requeued.add(vacancy["id"])
                        vacancies.push(vacancy)
                    continue
                # Капча решена — повторяем именно эту вакансию, иначе решение
                # потрачено впустую. hh после капчи подозрителен, поэтому
                # сначала выжидаем.
                if self._retry_after_captcha(resume, vacancy_id, letter):
                    applied_count += 1
                    continue
                # Повторить не вышло. Если осталась нерешённая картинка —
                # ждём владельца, иначе просто идём дальше по списку.
                if hhcaptcha.load_pending(self.tool.config_path) is not None:
                    print(
                        "⏸ hh запросил капчу — ставлю отклики на паузу, "
                        "продолжу после ввода капчи"
                    )
                    self.captcha_paused = True
                    break
                continue
            except LimitExceeded:
                do_apply = False
                limit_reached = True
                logger.warning(
                    "Достигли лимита на отклики (отправлено в этой сессии: %d)",
                    applied_count,
                )
                break
            except ApiError as ex:
                logger.warning(ex)
            except (BadResponse, AIError) as ex:
                logger.error(ex)
                if isinstance(ex, OpenRouterDailyLimit):
                    self._stop_on_ai_limit()
                    break
            except requests.RequestException as ex:
                # Сбой сети или защита сайта на одной вакансии не должны
                # обрывать весь прогон
                logger.error(
                    "Сетевая ошибка на вакансии %s: %s",
                    vacancy.get("alternate_url"),
                    ex,
                )

        self._forget_vacancies()

        logger.info(
            "Закончили рассылку откликов для резюме: %s (%s). Отправлено: %d",
            resume["alternate_url"],
            resume["title"],
            applied_count,
        )
        print(
            f"✅️ Закончили рассылку для резюме: {resume['title']}. Отправлено: {applied_count}"
        )
        # Видно, на какой стадии теряются вакансии. «Отправлено:» здесь писать
        # нельзя: бот суммирует такие числа и посчитал бы отклики дважды
        summary = [f"Просмотрено: {stats['seen']}"]
        for key, label in (
            ("already_applied", "уже откликались"),
            ("no_keywords", "без ключевых слов"),
            ("stop_words", "стоп-слова"),
            ("ai_rejected", "AI отклонил"),
            ("external", "отклик на сайте работодателя"),
        ):
            if stats[key]:
                summary.append(f"{label}: {stats[key]}")
        summary.append(f"новых откликов: {applied_count}")
        print("📊 " + " · ".join(summary))
        if self._tests_skipped:
            # Итог за весь запуск (разные вакансии), бот берёт последний/max
            print(
                f"{WEB_AUTH_EXPIRED_MARKER} — пропущено вакансий с тестом: "
                f"{len(self._tests_skipped)}"
            )
        self.total_applied += applied_count
        return limit_reached

    def _send_email(self, to: str, subject: str, body: str) -> None:
        cfg = self.tool.config.get("smtp", {})
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = cfg.get("from") or cfg.get("user")
        msg["To"] = to
        msg.set_content(body)
        self.tool.smtp.send_message(msg)

    json_decoder = JSONDecoder()

    def _get_vacancy_tests(self, response_url: str) -> VacancyTestsData | None:
        """Парсит тесты"""
        res = self.tool.get_redirect_config(response_url)  
        return find_key(res, "vacancyTests")

    def _test_answer_fields(
        self,
        vacancy_id: str | int,
        tasks: list[dict[str, Any]],
        vacancy: dict[str, Any] | None,
        resume: dict[str, Any] | None,
        candidate_name: str,
    ) -> dict[str, str]:
        """Поля формы с ответами на анкету работодателя.

        AI видит вакансию, резюме и решения кандидата: без них он отвечал
        заглушками («X ₽») и выдумывал личные факты.
        """
        # Ответы строятся по резюме, поэтому оно входит в ключ
        cache_key = (str((resume or {}).get("id") or ""), str(vacancy_id))
        cached = self._test_fields
        if cached and cached[0] == cache_key:
            return dict(cached[1])

        ask = None
        context = ""
        candidate_answers = ""
        if getattr(self, "cover_letter_ai", None):
            if self._test_answer_ai is None:
                self._test_answer_ai = self.tool.get_cover_letter_ai(
                    vacancy_test.TEST_ANSWER_SYSTEM_PROMPT
                )
            ask = self._test_answer_ai.complete
            candidate_answers = self._candidate_answers()
            vacancy = vacancy or {}
            # Только из кэша: сетевой запрос здесь мог бы упереться в капчу,
            # а блок анкеты её не обрабатывает
            full_vacancy = self.__dict__.get("_vacancy_cache", {}).get(
                str(vacancy_id)
            ) or {}
            context = vacancy_test.build_context(
                candidate_name=candidate_name,
                vacancy_name=vacancy.get("name") or "",
                employer_name=(vacancy.get("employer") or {}).get("name") or "",
                area_name=(vacancy.get("area") or {}).get("name") or "",
                vacancy_description=strip_tags(
                    full_vacancy.get("description") or ""
                ),
                resume_text=strip_tags(self._analyze_resume_heavy(resume))
                if resume
                else "",
                candidate_answers=candidate_answers,
            )

        fields = vacancy_test.answer_tasks(
            tasks,
            ask,
            context,
            link_refusal=lambda: rand_text(
                "{{Простите|Извините}, но я не перехожу по {внешним|сторонним} ссылкам, так как {опасаюсь взлома|не хочу {быть взломанным|подхватить вирус|чтобы у меня {со|с банковского} счета украли деньги}}.|У меня нет времени на заполнение анкет и гуглодоков}"
            ),
            on_answer=lambda question, answer: logger.info(
                "Анкета: %s → %s", shorten(question, 160), shorten(answer, 400)
            ),
            reraise=(OpenRouterDailyLimit,),
            private_notes=candidate_answers,
        )
        self._test_fields = (cache_key, dict(fields))
        return fields

    def _solve_vacancy_test(
        self,
        vacancy_id: str | int,
        resume_hash: str,
        letter: str = "",
        *,
        vacancy: dict[str, Any] | None = None,
        resume: dict[str, Any] | None = None,
        candidate_name: str = "",
    ) -> dict[str, Any]:
        """Загружает тест, ждет паузу и отправляет отклик."""
        response_url = f"https://hh.ru/applicant/vacancy_response?vacancyId={vacancy_id}&startedWithQuestion=false&hhtmFrom=vacancy"

        if not (tests_data := self._get_vacancy_tests(response_url)):
            raise ValueError(f"Данные тестов не найдены на {response_url}.")

        if not (test_data := tests_data.get(str(vacancy_id))):
            raise ValueError(f"Пустые данные теста вакансии vacancy_id={vacancy_id}")
        
        logger.debug(f"{test_data = }")

        payload: dict[str, Any] = {
            "_xsrf": self.tool.xsrf_token,
            "uidPk": test_data["uidPk"],
            "guid": test_data["guid"],
            "startTime": test_data["startTime"],
            "testRequired": test_data["required"],
            "vacancy_id": vacancy_id,
            "resume_hash": resume_hash,
            "ignore_postponed": "true",
            "incomplete": "false",
            "mark_applicant_visible_in_vacancy_country": "false",
            "country_ids": "[]",
            "lux": "true",
            "withoutTest": "no",
            "letter": letter,
        }

        payload.update(
            self._test_answer_fields(
                vacancy_id, test_data["tasks"], vacancy, resume, candidate_name
            )
        )

        logger.debug(f"{payload = }")

        # Ожидание перед отправкой (float)
        time.sleep(random.uniform(2.0, 3.0))

        response = None
        data: Any = None
        for attempt in range(2):
            response = self.tool.session.post(
                "https://hh.ru/applicant/vacancy_response/popup",
                data=payload,
                headers={
                    "Referer": response_url,
                    # x-gib-fgsscgib-w-hh и x-gib-gsscgib-w-hh вроде в куках
                    # передаются и не нужны
                    "X-Hhtmfrom": "vacancy",
                    "X-Hhtmsource": "vacancy_response",
                    "X-Requested-With": "XMLHttpRequest",
                    "X-Xsrftoken": self.tool.xsrf_token,
                },
            )

            logger.debug(
                "%s %s %d",
                response.request.method,
                response.url,
                response.status_code,
            )

            try:
                data = response.json()
            except (ValueError, requests.exceptions.JSONDecodeError) as ex:
                logger.warning(
                    "Ответ на отклик с тестом не является JSON (status=%s, %s), result: %s",
                    response.status_code,
                    response.url,
                    shorten(response.text, 300),
                )
                raise ValueError(
                    "Эндпоинт отклика на тест вернул не-JSON ответ "
                    "(возможно, перенаправление на капчу или форму)."
                ) from ex

            # На отклик с тестом hh тоже может ответить капчей — в JSON
            # приходит captchaState. Решаем и повторяем отправку, иначе
            # вакансия с тестом теряется как «ошибка».
            captcha_state = (
                (data.get("hhcaptcha") or {}).get("captchaState")
                if isinstance(data, dict)
                else None
            )
            if response.status_code != 403 or not captcha_state:
                break
            self._captcha_count += 1
            captcha_url = f"https://hh.ru/account/captcha?state={captcha_state}"
            if attempt == 0 and self._solve_captcha_with_ai(captcha_url):
                self._last_apply_at = time.monotonic()
                time.sleep(random.uniform(*self.captcha_cooldown))
                continue
            # Не решили — показываем картинку владельцу и не тратим попытки
            self._prepare_captcha(captcha_url)
            break

        if isinstance(data, dict):
            data["_http_status"] = response.status_code

        return data

    def _parse_site(self, url: str) -> dict[str, Any]:
        with self.tool.session.get(url, timeout=10) as r:
            val = lambda m: html.unescape(m.group(1)) if m else ""

            title = val(re.search(r"<title>(.*?)</title>", r.text, re.I | re.S))
            description = val(
                re.search(
                    r'<meta name="description" content="(.*?)"', r.text, re.I
                )
            )
            generator = val(
                re.search(
                    r'<meta name="generator" content="(.*?)"', r.text, re.I
                )
            )

            # Поиск email
            emails = set(
                m.group(0)
                # Исключение всякого мусора типа energy-software-slider-225x225@2x.png
                for m in re.finditer(
                    r"\b[a-z][a-z0-9_.-]+@([a-z0-9][a-z0-9-]+)(?!\.(?:png|jpe?g|bmp|gif|ico|js|css)\b)(\.[a-z0-9][a-z0-9-]+)+\b",
                    r.text,
                )
            )

            return {
                "title": title,
                "description": description,
                "generator": generator,
                "emails": list(emails),
                "server_name": r.headers.get("Server"),
                "powered_by": r.headers.get("X-Powered-By"),
                # Не работает, если отключена проверка сертификата
                "ip_address": r.raw._connection.sock.getpeername()[0]
                if r.raw._connection
                else None,
            }

    # Слишком тормознутая... Толи российские айпи заблокированы
    def _get_subdomains(self, url: str) -> set[str]:
        domain = urlparse(url).netloc
        r = self.tool.session.get(
            "https://crt.sh",
            params={"q": domain, "output": "json"},
            timeout=30,
        )

        r.raise_for_status()

        return set(
            item
            for item in chain.from_iterable(
                item["name_value"].split() for item in r.json()
            )
            if not item.startswith("*.")
        )

    def _get_search_params(self, page: int) -> dict:
        params = {
            "page": page,
            "per_page": self.per_page,
        }
        if self.order_by:
            params |= {"order_by": self.order_by}
        if self.search:
            params["text"] = self.search
        if self.schedule:
            params["schedule"] = self.schedule
        if self.work_format:
            params["work_format"] = list(self.work_format)
        if self.experience:
            params["experience"] = self.experience
        if self.currency:
            params["currency"] = self.currency
        if self.salary:
            params["salary"] = self.salary
        if self.period:
            params["period"] = self.period
        if self.date_from:
            params["date_from"] = self.date_from
        if self.date_to:
            params["date_to"] = self.date_to
        if self.top_lat:
            params["top_lat"] = self.top_lat
        if self.bottom_lat:
            params["bottom_lat"] = self.bottom_lat
        if self.left_lng:
            params["left_lng"] = self.left_lng
        if self.right_lng:
            params["right_lng"] = self.right_lng
        if self.sort_point_lat:
            params["sort_point_lat"] = self.sort_point_lat
        if self.sort_point_lng:
            params["sort_point_lng"] = self.sort_point_lng
        if self.search_field:
            params["search_field"] = list(self.search_field)
        if self.employment:
            params["employment"] = list(self.employment)
        if self.area:
            params["area"] = list(self.area)
        if self.metro:
            params["metro"] = list(self.metro)
        if self.professional_role:
            params["professional_role"] = list(self.professional_role)
        if self.industry:
            params["industry"] = list(self.industry)
        if self.employer_id:
            params["employer_id"] = list(self.employer_id)
        if self.excluded_employer_id:
            params["excluded_employer_id"] = list(self.excluded_employer_id)
        if self.label:
            params["label"] = list(self.label)
        if self.only_with_salary:
            params["only_with_salary"] = bool2str(self.only_with_salary)
        # if self.clusters:
        #     params["clusters"] = bool2str(self.clusters)
        if self.no_magic:
            params["no_magic"] = bool2str(self.no_magic)
        if self.premium:
            params["premium"] = bool2str(self.premium)
        # if self.responses_count_enabled is not None:
        #     params["responses_count_enabled"] = bool2str(self.responses_count_enabled)

        return params

    def _get_vacancies(
        self, resume_id: str | None = None
    ) -> Iterator[SearchVacancy]:
        vacancies = self._source_vacancies(resume_id)
        if not self.priority_filter:
            yield from vacancies
            return
        # Сначала главные вакансии из всех источников, потом остальные. За
        # день hh даёт отправить лишь несколько откликов до капчи, и они не
        # должны уходить на «Python-разработчика», пока ждёт «LLM Engineer»
        pattern = re.compile(self.priority_filter, re.IGNORECASE)
        cancel = getattr(self, "_cancel_event", None)
        rest: list[SearchVacancy] = []
        for vacancy in vacancies:
            if cancel is not None and cancel.is_set():
                # Пока копятся «остальные», цикл откликов не видит отмену
                return
            if pattern.search(vacancy.get("name") or ""):
                yield vacancy
            else:
                rest.append(vacancy)
        yield from rest

    def _search_orders(self) -> list[str | None]:
        order = getattr(self, "search_order", None)
        if order == "both":
            return ["relevance", "publication_time"]
        if order:
            return [order]
        return [None]

    def _queries(self) -> list[tuple[str | None, str, int]]:
        """Запросы поиска: (поле, текст, сколько страниц смотреть).

        Сначала узкие --search-query (первые страницы), затем основной
        --search на всю глубину --total-pages: в нём остальные ключевые слова
        (Python, backend…), и новые вакансии по ним не помещаются в первые
        страницы выдачи.
        """
        query_pages = min(self.total_pages, SEARCH_QUERY_PAGES)
        queries = [
            (field, text, query_pages)
            for field, text in getattr(self, "search_queries", None) or []
        ]
        if self.search:
            # Только --search-field name: проверять слова только в названии.
            # С несколькими полями (name + description) поле берётся из
            # общих параметров, а слова проверяются и в описании
            fields = list(getattr(self, "search_field", None) or [])
            field = "name" if fields == ["name"] else None
            queries.append((field, self.search, self.total_pages))
        return queries

    def _source_vacancies(
        self, resume_id: str | None = None
    ) -> Iterator[SearchVacancy]:
        similar = f"/resumes/{resume_id}/similar_vacancies"
        # Рекомендации hh этого резюме (см. _is_included)
        self._recommended_ids: set[str] = set()
        if not hasattr(self, "_all_fields_ids"):
            self._all_fields_ids = set()
        seen: set[str] = set()

        def emit(
            url: str,
            overrides: dict[str, Any],
            pages: int,
            text: str | None = None,
            field: str | None = None,
            recommended: bool = False,
        ) -> Iterator[SearchVacancy]:
            """Помечает вакансии из запросов «по всем полям».

            Их ключевые слова нужно проверять и в описании, а не только в
            названии (см. _is_included / _is_excluded).
            """
            for vacancy in self._paginate(url, overrides, pages):
                if vacancy["id"] in seen:
                    continue
                seen.add(vacancy["id"])
                if text is not None and field is None:
                    self._all_fields_ids.add(vacancy["id"])
                if recommended:
                    self._recommended_ids.add(vacancy["id"])
                yield vacancy

        queries = self._queries()
        if not queries:
            yield from emit(similar, {}, self.total_pages, recommended=True)
            return

        priority_area = getattr(self, "priority_area", None)
        if self.area:
            priority_area = None
        other_areas = getattr(self, "other_areas", None) or "all"
        orders = self._search_orders()
        local_any_format = bool(getattr(self, "local_any_format", False))

        # Рекомендации hh под резюме: самое релевантное, но не единственный
        # источник — новые вакансии hh подмешивает туда не сразу. Сначала
        # локальные, затем остальные регионы — иначе при приоритетном регионе
        # рекомендации из других стран не попадали в прогон вовсе
        if getattr(self, "recommended_first", False) and resume_id:
            pages = min(self.total_pages, SEARCH_QUERY_PAGES)
            for order in orders:
                overrides: dict[str, Any] = {"text": None, "search_field": None}
                if order:
                    overrides["order_by"] = order
                if not priority_area:
                    yield from emit(similar, overrides, pages, recommended=True)
                    continue
                local = dict(overrides, area=list(priority_area))
                if local_any_format:
                    local["work_format"] = None
                yield from emit(similar, local, pages, recommended=True)
                if other_areas == "all":
                    yield from emit(similar, overrides, pages, recommended=True)
                elif other_areas == "remote":
                    remote = dict(overrides, work_format=["REMOTE"])
                    yield from emit(similar, remote, pages, recommended=True)

        for field, text, query_pages in queries:
            for order in orders:
                base: dict[str, Any] = {"text": text}
                if field:
                    base["search_field"] = [field]
                if order:
                    base["order_by"] = order
                if priority_area:
                    # Локальные вакансии идут первыми; с --local-any-format
                    # берём их при любом формате, а не только удалёнку
                    local = dict(base, area=list(priority_area))
                    if local_any_format:
                        local["work_format"] = None
                    yield from emit("/vacancies", local, query_pages, text, field)
                if not priority_area or other_areas == "all":
                    yield from emit("/vacancies", base, query_pages, text, field)
                elif other_areas == "remote":
                    # Из других стран интересна только удалёнка
                    remote = dict(base, work_format=["REMOTE"])
                    yield from emit(
                        "/vacancies", remote, query_pages, text, field
                    )

    def _paginate(
        self,
        url: str,
        overrides: dict[str, Any],
        pages: int | None = None,
    ) -> Iterator[SearchVacancy]:
        for page in range(self.total_pages if pages is None else pages):
            logger.debug("Загружаем вакансии: %s, страница %d", url, page + 1)
            params = self._get_search_params(page)
            for key, value in overrides.items():
                if value is None:
                    params.pop(key, None)
                else:
                    params[key] = value

            res: PaginatedItems[SearchVacancy] = self._get_page(url, params)
            logger.debug(f"Количество вакансий: {res['found']}")

            if not res["items"]:
                return

            yield from res["items"]

            if page >= res["pages"] - 1:
                return

    def _count_skipped_test(self, vacancy: SearchVacancy, resume_id: str) -> None:
        """Вакансия с тестом не отправлена из-за слетевшей сессии сайта.

        Не считаем те, на которые отклика не было бы и с живой сессией:
        hh уже отверг отклик или AI-фильтр раньше отклонил вакансию.
        """
        if not self._web_auth_expired:
            return
        if self._apply_failed_before(vacancy, resume_id):
            return
        if self.ai_filter and self._is_vacancy_already_skipped(vacancy, resume_id):
            return
        self._note_test_skipped(vacancy["id"])

    def _note_test_skipped(self, vacancy_id: str) -> None:
        # Своё множество у каждого запуска, а не общее у класса
        self._tests_skipped = {*self._tests_skipped, vacancy_id}

    def _retry_after_captcha(
        self, resume: dict[str, Any], vacancy_id: str, letter: str
    ) -> bool:
        """Повторяет отклик на вакансию после решённой капчи.

        Возвращает True, если отклик всё-таки ушёл. Вторую капчу подряд тоже
        пробуем решить: именно после неудачного первого решения hh чаще всего
        просит её снова.
        """
        if self.dry_run:
            return False
        params = {
            "resume_id": resume["id"],
            "vacancy_id": vacancy_id,
            "message": letter,
        }
        for _attempt in range(2):
            wait = random.uniform(*self.captcha_cooldown)
            logger.debug("Пауза после капчи: %.0f с", wait)
            time.sleep(wait)
            try:
                res = self.api_client.post(
                    "/negotiations", params, delay=random.uniform(2, 5)
                )
                assert res == {}
                self._record_sent()
                self._last_apply_at = time.monotonic()
                print("📨 Отправили отклик на вакансию (после капчи)")
                return True
            except CaptchaRequired as ex:
                if not self._solve_captcha_with_ai(ex.captcha_url):
                    return False
            except Redirect:
                return False
            except (ApiError, requests.RequestException) as ex:
                logger.warning("Повтор после капчи не удался: %s", ex)
                return False
        return False

    def _pace_apply(self) -> bool:
        """Откликаемся не чаще раза в apply_interval (письмо пишется в счёт паузы).

        False — во время паузы попросили остановиться (Ctrl+C, «Стоп» в боте):
        бот ждёт мягкой остановки лишь секунды, а пауза длится минуты.
        """
        low, high = self.apply_interval
        # Капча — сигнал, что hh считает темп высоким: после неё пауза растёт
        # (до трёх раз), иначе каждая следующая вакансия снова упирается в неё
        if self._captcha_count:
            factor = min(1 + 0.75 * self._captcha_count, 3.0)
            low, high = low * factor, high * factor
        now = time.monotonic()
        cancel = getattr(self, "_cancel_event", None)
        if self._last_apply_at is not None and high > 0:
            wait = random.uniform(low, high) - (now - self._last_apply_at)
            if wait > 0:
                logger.debug("Пауза перед откликом: %.0f с", wait)
                if cancel is not None:
                    if cancel.wait(wait):
                        return False
                else:
                    time.sleep(wait)
        if cancel is not None and cancel.is_set():
            return False
        self._last_apply_at = time.monotonic()
        return True

    def _get_page(self, url: str, params: dict[str, Any]) -> Any:
        """Страница выдачи; обрыв соединения с hh повторяем, а не роняем прогон."""
        for attempt in range(PAGE_RETRIES):
            try:
                return self.api_client.get(url, params)
            except requests.RequestException as ex:
                if attempt == PAGE_RETRIES - 1:
                    raise
                logger.warning("Сеть: %s — повторяю загрузку вакансий", ex)
                time.sleep(PAGE_RETRY_DELAY * (attempt + 1))

    def _vacancy_summary(self, vacancy: SearchVacancy) -> str:
        snippet = vacancy.get("snippet") or {}
        return " ".join(
            filter(
                None,
                [
                    vacancy.get("name"),
                    snippet.get("requirement"),
                    snippet.get("responsibility"),
                ],
            )
        )

    def _record_sent(self) -> None:
        """Время отклика: hh считает лимит 200 за скользящие 24 часа."""
        try:
            with (self.tool.config_path / SENT_TIMES_FILENAME).open("a") as fp:
                fp.write(f"{time.time():.0f}\n")
        except (OSError, TypeError, AttributeError) as ex:
            logger.debug("Не удалось записать время отклика: %s", ex)

    def _solve_captcha_with_ai(self, captcha_url: str | None) -> bool:
        """Капча автоматически (OpenRouter, CapSolver); False — решает владелец."""
        if not captcha_url:
            return False
        try:
            return bool(self.tool.handle_captcha(captcha_url))
        except Exception as ex:
            logger.warning("Автоматическое решение капчи не удалось: %s", ex)
            return False

    def _prepare_captcha(self, captcha_url: str | None) -> None:
        """Картинка капчи для владельца: её пришлёт Telegram-бот."""
        if not captcha_url:
            return
        try:
            hhcaptcha.prepare(self.tool, captcha_url)
        except Exception as ex:
            logger.warning("Не удалось подготовить картинку капчи: %s", ex)

    def _forget_vacancies(self) -> None:
        """Кэш живёт только пока идёт работа над одной вакансией."""
        self.__dict__.pop("_vacancy_cache", None)

    def _full_vacancy(self, vacancy_id: str | int) -> dict:
        """Вакансия целиком, не больше одного запроса на вакансию за прогон.

        hh включает капчу, если открывать вакансии слишком часто, поэтому
        между запросами — пауза, а капча останавливает прогон (VacancyCaptcha),
        а не превращается в «пустую» вакансию.
        """
        vacancy_id = str(vacancy_id)
        cache = self.__dict__.setdefault("_vacancy_cache", {})
        if vacancy_id in cache:
            return cache[vacancy_id]
        low, high = self.vacancy_fetch_delay
        if high > 0:
            time.sleep(random.uniform(low, high))
        try:
            full = self.api_client.get(f"/vacancies/{vacancy_id}")
        except CaptchaRequired as ex:
            raise VacancyCaptcha(ex.captcha_url) from ex
        if len(cache) >= VACANCY_CACHE_SIZE:
            cache.pop(next(iter(cache)))
        cache[vacancy_id] = full
        return full

    def _vacancy_description(self, vacancy: SearchVacancy) -> str | None:
        """Описание и ключевые навыки; None — вакансию получить не удалось."""
        try:
            full = self._full_vacancy(vacancy["id"])
        except ApiError as ex:
            logger.warning("Не удалось получить вакансию %s: %s", vacancy["id"], ex)
            return None
        return (
            strip_tags(full.get("description") or "")
            + " "
            + " ".join(s.get("name", "") for s in full.get("key_skills") or [])
        )

    def _searches_in_name(self, vacancy: SearchVacancy) -> bool:
        """Ключевые слова проверяем только в названии.

        Так --search-field name, а также вакансии из name-запросов. Для
        запросов «по всем полям» hh уже нашёл слова в описании, поэтому
        описание проверяем и мы.
        """
        if vacancy.get("id") in getattr(self, "_all_fields_ids", ()):
            return False
        return "name" in (getattr(self, "search_field", None) or [])

    def _is_included(self, vacancy: SearchVacancy) -> bool:
        if not self.included_filter:
            return True
        # hh сам подобрал вакансию под резюме; ключевые слова защищают от
        # мусора текстового поиска («Агент по недвижимости» по слову ai)
        if vacancy.get("id") in getattr(
            self, "_recommended_ids", ()
        ) and ENGINEERING_ROLE_RE.search(vacancy.get("name") or ""):
            return True
        pattern = re.compile(self.included_filter, re.IGNORECASE)
        if self._searches_in_name(vacancy):
            # Ищем по названию — и ключевые слова только в названии: в
            # сниппете «Python» или «ML» мелькают у аналитиков, ассистентов и
            # руководителей. В описание не лезем: каждый лишний просмотр
            # вакансии приближает капчу hh
            return bool(pattern.search(vacancy.get("name") or ""))
        if pattern.search(self._vacancy_summary(vacancy)):
            return True
        description = self._vacancy_description(vacancy)
        # Не смогли проверить — не отбрасываем: поиск hh уже нашёл её по словам
        return description is None or bool(pattern.search(description))

    def _is_excluded(self, vacancy: SearchVacancy) -> bool:
        if not self.excluded_filter:
            return False

        snippet = vacancy.get("snippet", {})
        vacancy_summary = " ".join(
            filter(
                None,
                [
                    vacancy.get("name"),
                    snippet.get("requirement"),
                    snippet.get("responsibility"),
                ],
            )
        )

        logger.debug(vacancy_summary)

        excluded_pat: re.Pattern = re.compile(
            self.excluded_filter, re.IGNORECASE
        )

        if self._searches_in_name(vacancy):
            # Ищем по названию — и стоп-слова смотрим в названии и компании:
            # в описаниях «Java», «junior», «Сбер» встречаются мимоходом
            # («будете менторить junior») и отсекали подходящие вакансии.
            # Компания — отдельной строкой: условия вида «^(?!…AI…).*аналитик»
            # смотрят только на название, а «.» не переходит на строку компании
            # (её «…Продажи B2B, маркетинг» не должны отсекать разработчика)
            title = "\n".join(
                filter(
                    None,
                    [vacancy.get("name"), (vacancy.get("employer") or {}).get("name")],
                )
            )
            return bool(excluded_pat.search(title))

        if excluded_pat.search(vacancy_summary):
            return True

        # Полный текст — только если сниппет не сработал. Берём из API:
        # страница hh.ru/vacancy/… с сервера часто отвечает 403 (антибот)
        description = self._vacancy_description(vacancy)
        if description is None:
            return False
        logger.debug(description[:2047])
        return bool(excluded_pat.search(description))

    def _is_vacancy_already_skipped(
        self, vacancy: SearchVacancy, resume_id: str | None = None
    ) -> bool:
        """AI-фильтр уже отклонил эту вакансию — повторно не спрашиваем.

        Считаются только отказы AI: пропуски по ключевым и стоп-словам
        проверяются заново в каждом прогоне. Иначе вакансия, отсеянная
        старыми ключевыми словами, оставалась бы отклонённой навсегда.
        """
        try:
            vacancy_id = vacancy["id"]

            if resume_id:
                if any(
                    self.tool.storage.skipped_vacancies.find(
                        resume_id=resume_id,
                        vacancy_id=vacancy_id,
                        reason=AI_REJECTED_REASON,
                    )
                ):
                    return True

            return any(
                self.tool.storage.skipped_vacancies.find(
                    resume_id="",
                    vacancy_id=vacancy_id,
                    reason=AI_REJECTED_REASON,
                )
            )

        except Exception:
            return False

    def _apply_failed_before(self, vacancy: SearchVacancy, resume_id: str) -> bool:
        try:
            return any(
                self.tool.storage.skipped_vacancies.find(
                    resume_id=resume_id,
                    vacancy_id=vacancy["id"],
                    reason=APPLY_FAILED_REASON,
                )
            )
        except Exception:
            return False

    def _save_skipped_vacancy(
        self, vacancy: SearchVacancy, reason: str, resume_id: str | None = None
    ) -> None:
        try:
            employer = vacancy.get("employer", {})
            self.tool.storage.skipped_vacancies.save(
                {
                    "resume_id": resume_id or "",
                    "vacancy_id": vacancy["id"],
                    "reason": reason,
                    "alternate_url": vacancy.get("alternate_url"),
                    "name": vacancy.get("name"),
                    "employer_name": employer.get("name"),
                    "created_at": datetime.now(),
                }
            )
        except Exception as ex:
            logger.warning(f"Не удалось сохранить пропущенную вакансию: {ex}")
