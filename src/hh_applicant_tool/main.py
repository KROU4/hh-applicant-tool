from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import signal
import smtplib
import sqlite3
import sys
import threading
import time
from collections.abc import Sequence
from contextlib import contextmanager
from functools import cached_property
from http.cookiejar import MozillaCookieJar
from importlib import import_module
from itertools import count
from os import getenv
from pathlib import Path
from pkgutil import iter_modules
from typing import Any, Callable, Iterable

import requests
import urllib3

from . import ai, api, utils
from .api.user_agent import generate_android_useragent
from .constants import (
    CONFIG_DIR,
    CONFIG_FILENAME,
    COOKIES_FILENAME,
    DATABASE_FILENAME,
    DEFAULT_OPENAI_CONNECT_TIMEOUT,
    DEFAULT_OPENAI_TIMEOUT,
    DESKTOP_USER_AGENT,
    LOG_FILENAME,
)
from .storage import StorageFacade
from .utils import hhcaptcha
from .utils.cookiejar import HHOnlyCookieJar
from .utils.filelock import FileLock
from .utils.log import setup_logger
from .utils.mixins import MegaTool

logger = logging.getLogger(__package__)

OPERATIONS = "operations"
# Аноним получает здесь 403, но с обычной страницей и userType: anonymous
WEB_SESSION_CHECK_URL = "https://hh.ru/applicant/resumes"


def _is_local_url(url: str | None) -> bool:
    from urllib.parse import urlparse

    return bool(url) and urlparse(url).hostname in ("localhost", "127.0.0.1", "::1")


class Error(Exception):
    pass


class BaseOperation:
    def setup_parser(self, parser: argparse.ArgumentParser) -> None: ...

    def run(
        self,
        tool: HHApplicantTool,
        args: BaseNamespace,
    ) -> None | int:
        raise NotImplementedError()


class BaseNamespace(argparse.Namespace):
    profile_id: str
    config_dir: Path
    verbosity: int
    api_delay: float
    user_agent: str
    proxy_url: str
    openai_proxy_url: str
    openai_timeout: float
    openai_connect_timeout: float
    captcha_auto: bool | None
    operation_run: Callable[[HHApplicantTool, BaseNamespace], None | int] | None


class HHApplicantTool(MegaTool):
    """Утилита для автоматизации действий соискателя на сайте hh.ru.

    Исходники и предложения: <https://github.com/s3rgeym/hh-applicant-tool>

    Группа поддержки: <https://t.me/hh_applicant_tool>
    """

    class ArgumentFormatter(
        argparse.ArgumentDefaultsHelpFormatter,
        argparse.RawDescriptionHelpFormatter,
    ):
        pass

    @classmethod
    def _create_parser(cls) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(
            description=cls.__doc__,
            formatter_class=cls.ArgumentFormatter,
        )
        parser.add_argument(
            "-v",
            "--verbosity",
            help="При использовании от одного и более раз увеличивает количество отладочной информации в выводе",  # noqa: E501
            action="count",
            default=0,
        )
        parser.add_argument(
            "-c",
            "--config-dir",
            "--config",
            help="Путь до директории с конфигом",
            type=Path,
            default=None,
        )
        parser.add_argument(
            "--profile-id",
            "--profile",
            help="Используемый профиль — подкаталог в --config-dir. Так же можно передать через переменную окружения HH_PROFILE_ID.",
        )
        parser.add_argument(
            "-d",
            "--api-delay",
            "--delay",
            type=float,
            help="Задержка между запросами к API HH по умолчанию",
        )
        parser.add_argument(
            "--user-agent",
            help="User-Agent для каждого запроса",
        )
        parser.add_argument(
            "--proxy-url",
            help="Прокси, используемый для запросов и авторизации",
        )
        parser.add_argument(
            "--openai-proxy",
            "--ai-proxy",
            dest="openai_proxy_url",
            help="Отдельный прокси, используемый только для OpenAI чата",
        )
        parser.add_argument(
            "--openai-timeout",
            "--ai-timeout",
            type=float,
            help="Таймаут запроса к OpenAI в секундах: соединение и чтение ответа",
        )
        parser.add_argument(
            "--openai-connect-timeout",
            "--ai-connect-timeout",
            type=float,
            help="Таймаут соединения с OpenAI в секундах",
        )
        parser.add_argument(
            "--captcha-auto",
            action=argparse.BooleanOptionalAction,
            default=None,
            help="Автоматически решать капчу (OpenRouter, CapSolver). "
            "С --no-captcha-auto капча сразу уходит человеку",
        )
        subparsers = parser.add_subparsers(help="commands")
        package_dir = Path(__file__).resolve().parent / OPERATIONS
        for _, module_name, _ in iter_modules([str(package_dir)]):
            if module_name.startswith("_"):
                continue
            mod = import_module(f"{__package__}.{OPERATIONS}.{module_name}")
            op: BaseOperation = mod.Operation()
            kebab_name = module_name.replace("_", "-")
            op_parser = subparsers.add_parser(
                kebab_name,
                aliases=getattr(op, "__aliases__", []),
                description=op.__doc__,
                formatter_class=cls.ArgumentFormatter,
            )
            op_parser.set_defaults(operation_run=op.run)
            op.setup_parser(op_parser)
        parser.set_defaults(operation_run=None)
        return parser

    # Пауза перед повторной проверкой веб-сессии (тесты ставят 0)
    web_session_retry_delay = 3.0

    def __init__(self):
        self._parser = self._create_parser()
        # Сколько капч уже решено автоматически в этом процессе
        self._captcha_auto_count = 0

    @staticmethod
    def _proxy_url_to_dict(proxy_url: str | None) -> dict[str, str]:
        if not proxy_url:
            return {}

        return {
            "http": proxy_url,
            "https": proxy_url,
        }

    def _get_proxies(self) -> dict[str, str]:
        proxy_url = self.proxy_url or self.config.get("proxy_url")

        if proxy_url:
            return self._proxy_url_to_dict(proxy_url)

        proxies = {}
        http_env = getenv("HTTP_PROXY") or getenv("http_proxy")
        https_env = getenv("HTTPS_PROXY") or getenv("https_proxy") or http_env

        if http_env:
            proxies["http"] = http_env
        if https_env:
            proxies["https"] = https_env

        return proxies

    def _get_openai_proxies(self) -> dict[str, str]:
        openai_config = self.config.get("openai", {})
        proxy_url = self.openai_proxy_url or openai_config.get("proxy_url")
        if proxy_url:
            return self._proxy_url_to_dict(proxy_url)
        return self._get_proxies()

    def _create_http_session(
        self,
        proxies: dict[str, str],
        *,
        log_label: str,
    ) -> requests.Session:
        session = requests.Session()

        if proxies:
            logger.info("Use proxies for %s: %r", log_label, proxies)
            session.proxies = proxies

        session.headers.update(
            {
                "User-Agent": DESKTOP_USER_AGENT,
                "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
            }
        )
        return session

    @cached_property
    def session(self) -> requests.Session:
        session = self._create_http_session(
            self._get_proxies(),
            log_label="requests",
        )

        session.cookies = HHOnlyCookieJar(str(self.cookies_file))
        if self.cookies_file.exists():
            try:
                session.cookies.load(ignore_discard=True, ignore_expires=True)
            except OSError as ex:  # LoadError — подкласс OSError
                # Битый файл не должен ронять все операции
                logger.warning(
                    "Не удалось прочитать куки из %s, начинаем без них: %s",
                    self.cookies_file,
                    ex,
                )
                session.cookies.clear()

        return session

    @cached_property
    def openai_session(self) -> requests.Session:
        return self._create_http_session(
            self._get_openai_proxies(),
            log_label="OpenAI requests",
        )

    @cached_property
    def config_path(self) -> Path:
        return (
            (self.config_dir or Path(getenv("CONFIG_DIR", CONFIG_DIR)))
            / (self.profile_id or getenv("HH_PROFILE_ID", "."))
        ).resolve()

    @cached_property
    def config(self) -> utils.Config:
        return utils.Config(self.config_path / CONFIG_FILENAME)

    @cached_property
    def log_file(self) -> Path:
        # Telegram-бот даёт каждой задаче свой файл: несколько процессов с
        # ротацией одного файла затирали записи друг друга
        name = Path(getenv("HH_LOG_FILE") or LOG_FILENAME).name
        return self.config_path / name

    @cached_property
    def cookies_file(self) -> Path:
        return self.config_path / COOKIES_FILENAME

    @cached_property
    def db_path(self) -> Path:
        return self.config_path / DATABASE_FILENAME

    @cached_property
    def db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        return conn

    @cached_property
    def storage(self) -> StorageFacade:
        return StorageFacade(self.db)

    @cached_property
    def api_client(self) -> api.client.ApiClient:
        config = self.config
        token = config.get("token", {})
        captcha_config = config.get("captcha") or {}
        auto = (
            self.captcha_auto
            if self.captcha_auto is not None
            else captcha_config.get("auto", True)
        )
        return api.client.ApiClient(
            client_id=config.get("client_id"),
            client_secret=config.get("client_secret"),
            access_token=token.get("access_token"),
            refresh_token=token.get("refresh_token"),
            access_expires_at=token.get("access_expires_at"),
            token_renewer=self.renew_token,
            delay=self.api_delay or config.get("api_delay"),
            user_agent=self.user_agent or self._device_user_agent(),
            session=self.session,
            captcha_handler=self.handle_captcha if auto else None,
            max_captcha_attempts=int(captcha_config.get("max_attempts") or 3),
        )

    def handle_captcha(self, captcha_url: str) -> bool:
        """Пробует решить капчу автоматически (OpenRouter, затем CapSolver)."""
        captcha_config = self.config.get("captcha") or {}
        limit = int(captcha_config.get("max_auto") or 50)
        if self._captcha_auto_count >= limit:
            logger.info(
                "Автоматически решено %d капч за прогон — дальше решает человек",
                self._captcha_auto_count,
            )
            return False
        try:
            solved = hhcaptcha.solve_with_ai(self, captcha_url)
        except Exception as ex:
            logger.warning("Автоматическое решение капчи не удалось: %s", ex)
            return False
        self._captcha_auto_count += 1
        return solved

    def _device_user_agent(self) -> str:
        """Одно «устройство» на профиль.

        Раньше каждый запуск придумывал новый телефон и UUID: для hh это
        один аккаунт с десятков устройств, и он отвечал капчей на отклики.
        """
        if ua := self.config.get("user_agent"):
            return ua
        ua = generate_android_useragent()
        # Файл перечитываем: его могли изменить параллельные процессы
        saved = utils.Config(self.config_path / CONFIG_FILENAME)
        if saved.get("user_agent"):
            ua = saved["user_agent"]
        else:
            saved.save(user_agent=ua)
            # Два процесса стартовали разом — берём то, что осталось в файле
            ua = utils.Config(self.config_path / CONFIG_FILENAME).get("user_agent") or ua
        self.config["user_agent"] = ua
        return ua

    def get_me(self) -> api.datatypes.User:
        return self.api_client.get("/me")

    def get_resumes(self) -> list[api.datatypes.Resume]:
        return self.api_client.get("/resumes/mine").get("items", [])

    def first_resume_id(self) -> str:
        resume = self.get_resumes()[0]
        return resume["id"]

    def get_blacklisted(self) -> list[str]:
        rv = []
        for page in count():
            r: api.datatypes.PaginatedItems[api.datatypes.EmployerShort] = (
                self.api_client.get("/employers/blacklisted", page=page)
            )
            rv += [item["id"] for item in r["items"]]
            if page + 1 >= r["pages"]:
                break
        return rv

    def get_negotiations(
        self, status: str = "active"
    ) -> Iterable[api.datatypes.Negotiation]:
        for page in count():
            r: dict[str, Any] = self.api_client.get(
                "/negotiations",
                page=page,
                per_page=100,
                status=status,
            )

            items = r.get("items", [])

            if not items:
                break

            yield from items

            if page + 1 >= r.get("pages", 0):
                break
                
    def _is_authenticated(self, config: dict[str, Any]) -> bool:
        account = config.get('account') or {}
        if not account:
            return False
        # Если пользователь неавторизован содержит поля типа firstName, lastName и тд со значением None (все поля)
        return any(v is not None for v in account.values())
    
    @staticmethod
    def _initial_state(text: str) -> dict[str, Any] | None:
        """JSON из <template id="HH-Lux-InitialState"> или None, если его нет или он не разбирается."""
        try:
            raw_config = text.split('id="HH-Lux-InitialState">')[1].split("</template>")[0]
        except IndexError:
            return None
        # На проде шаблон приходит с кавычками-сущностями
        if raw_config.startswith("{&#34;"):
            raw_config = html.unescape(raw_config)
        try:
            state = json.loads(raw_config)
        except ValueError:
            return None
        return state if isinstance(state, dict) else None

    def parse_redirect_config(self, response: requests.Response, check_auth: bool = True) -> dict[str, Any]:
        if response.status_code != 200:
            raise Error(f"Неожиданный код ответа: {response.status_code} {response.url}")

        config = self._initial_state(response.text)
        if config is None:
            raise Error(f"Template with config not found on {response.url}")
        assert "redirectConfig" in config
        if check_auth and not self._is_authenticated(config):
            raise Error("Авторизация истекла требуется новая!")
            
        return config

    def get_redirect_config(self, url: str, check_auth: bool = True) -> dict[str, Any]:
        return self.parse_redirect_config(self.session.get(url), check_auth)

    def check_web_session(self) -> bool | None:
        """True — сайт видит нас вошедшими; False — анонимом; None — проверить не удалось."""
        for attempt in range(2):
            if attempt:
                time.sleep(self.web_session_retry_delay)
            try:
                response = self.session.get(WEB_SESSION_CHECK_URL, timeout=30)
            except requests.RequestException as ex:
                logger.debug("Проверка сессии сайта: %s", ex)
                continue
            # Код ответа не смотрим: аноним получает 403 с обычной страницей
            state = self._initial_state(response.text)
            if not isinstance(state, dict):
                continue
            user_type = state.get("userType")
            # False — только при явном анониме: иначе смена формата страницы
            # снова дала бы ложное «сессия истекла»
            if user_type == "anonymous":
                return False
            if isinstance(user_type, str) and user_type:
                return True
            if isinstance(state.get("account"), dict) and self._is_authenticated(state):
                return True
        return None

    def renew_token(self) -> bool:
        """Берёт с диска токен, обновлённый соседним процессом, или обновляет истёкший.

        True — токен клиента сменился и запрос можно повторить.
        """
        client = self.api_client
        token_before = client.access_token
        with FileLock(self.config_path / ".token.lock", timeout=120) as lock:
            # Пока ждали блокировку, токен мог обновить другой поток этого же процесса
            changed = client.access_token != token_before
            disk = utils.Config(self.config_path / CONFIG_FILENAME).get("token") or {}
            # Только более поздний: сразу после входа свежий токен в памяти,
            # а на диске ещё старый
            if (
                disk.get("access_token")
                and disk["access_token"] != client.access_token
                and (disk.get("access_expires_at") or 0) > (client.access_expires_at or 0)
            ):
                client.handle_access_token(disk)
                # Иначе save_token в конце процесса переписал бы файл
                self.config["token"] = dict(disk)
                changed = True
            # Одноразовый refresh-токен тратим только под блокировкой
            if lock.locked and client.is_access_expired and client.refresh_token:
                client.refresh_access_token()
                self.save_token()
                changed = True
            return changed

    # TODO: добавить еще методов или те удалить?

    def save_token(self) -> bool:
        if self.api_client.access_token != self.config.get("token", {}).get(
            "access_token"
        ):
            token = self.api_client.get_access_token()
            # Файл перечитываем: его могли изменить параллельные процессы
            # (Telegram-бот, другие операции), а снимок в памяти устарел
            utils.Config(self.config_path / CONFIG_FILENAME).save(token=token)
            self.config["token"] = token
            return True
        return False

    def save_cookies(self) -> None:
        """Сохраняет текущие куки сессии в файл."""
        if isinstance(self.session.cookies, MozillaCookieJar):
            self.session.cookies.save(ignore_discard=True, ignore_expires=True)
            logger.debug("Cookies saved to %s", self.cookies_file)
        else:
            logger.warning(
                f"Сессионные куки имеют неправильный тип: {type(self.session.cookies)}"
            )

    def get_cover_letter_ai(self, system_prompt: str) -> ai.ChatOpenAI:
        return self._init_ai_client(system_prompt, purpose="cover_letter")

    def get_vacancy_filter_ai(self, system_prompt: str) -> ai.ChatOpenAI:
        return self._init_ai_client(system_prompt, purpose="vacancy_filter")

    def get_captcha_ai(self) -> ai.ChatOpenAI:
        return self._init_ai_client(system_prompt="Что написано на картинке?", purpose="captcha")

    def _init_ai_client(self, system_prompt: str, purpose: str) -> ai.ChatOpenAI:

        config_sections = {
            "cover_letter": "openai_cover_letter",
            "vacancy_filter": "openai_vacancy_filter",
            "captcha": "openai_captcha",
        }
        
        if purpose not in config_sections:
            raise ValueError(
                f"Неизвестная цель AI: {purpose}. "
                f"Допустимые значения: {list(config_sections.keys())}"
            )
        
        config_section = config_sections[purpose]
        c = self.config.get(config_section, {})

        openrouter_config = self.config.get("openrouter") or {}
        if c.get("provider") == "openrouter" or (
            not c.get("api_key") and openrouter_config.get("api_key")
        ):
            # Из секции цели берём только то, что имеет смысл для роутера;
            # model/base_url/rate_limit там настроены под другого провайдера
            overrides = {
                k: c[k]
                for k in (
                    "models",
                    "vision_models",
                    "captcha_votes",
                    "temperature",
                    "max_completion_tokens",
                )
                if c.get(k) not in (None, "", [])
            }
            return self._init_openrouter_client(
                system_prompt, {**openrouter_config, **overrides}
            )

        api_key = c.get("api_key")
        base_url = c.get("base_url")
        # Локальным моделям (Ollama, llama.cpp) ключ не нужен
        if not api_key and not _is_local_url(base_url):
            raise ValueError(
                f"API-ключ не задан. Укажите 'api_key' в секции '{config_section}' конфигурации."
            )

        if not base_url:
            raise ValueError(
                f"Параметр 'base_url' обязателен для AI-конфигурации в секции '{config_section}'. "
                "Примеры: OpenAI='https://api.openai.com/v1/chat/completions', "
                "Ollama='http://localhost:11434/v1/chat/completions', "
                "OpenRouter='https://openrouter.ai/api/v1/chat/completions'"
            )

        model = c.get("model")
        if not model:
            logger.warning(
                "Параметр 'model' не задан в секции '%s'. "
                "Большинство AI-провайдеров (OpenAI, OpenRouter) требуют указания модели. "
                "Примеры: 'gpt-4o-mini', 'gpt-3.5-turbo', 'openai/gpt-4'",
                config_section,
            )
    
        openai_config = self.config.get("openai", {})

        return ai.ChatOpenAI(
            api_key=api_key,
            model=model,
            temperature=c.get("temperature", 0.0),
            max_completion_tokens=c.get("max_completion_tokens", 1000),
            system_prompt=system_prompt,
            base_url=base_url,
            rate_limit=c.get("rate_limit", 40),
            timeout=(
                self.openai_timeout
                or c.get("timeout")
                or openai_config.get("timeout")
                or DEFAULT_OPENAI_TIMEOUT
            ),
            connect_timeout=(
                self.openai_connect_timeout
                or c.get("connect_timeout")
                or openai_config.get("connect_timeout")
                or DEFAULT_OPENAI_CONNECT_TIMEOUT
            ),
            session=self.openai_session,
        )

    def _init_openrouter_client(
        self, system_prompt: str, c: dict
    ) -> ai.ChatOpenRouter:
        """Роутер по бесплатным моделям OpenRouter (секция `openrouter`)."""
        if not c.get("api_key"):
            raise ValueError("Не задан 'openrouter.api_key' в конфиге")

        options = {
            key: c[key]
            for key in (
                "models",
                "vision_models",
                "auto_discover",
                "max_wait",
                "rate_limit",
                "temperature",
                "max_completion_tokens",
                "captcha_votes",
            )
            if c.get(key) is not None
        }
        return ai.ChatOpenRouter(
            api_key=c["api_key"],
            system_prompt=system_prompt,
            connect_timeout=(
                self.openai_connect_timeout
                or c.get("connect_timeout")
                or DEFAULT_OPENAI_CONNECT_TIMEOUT
            ),
            timeout=self.openai_timeout or c.get("timeout") or 90.0,
            session=self.openai_session,
            **options,
        )

    # TODO: вынести в миксин какой
    def _cookie_value(self, name: str) -> str | None:
        """Значение cookie по имени из jar на базе {CookieJar} (нет get_dict)."""
        return next(
            (c.value for c in self.session.cookies if c.name == name),
            None,
        )

    def _extract_xsrf_token(self, content: str) -> str:
        # hh.ru отдает этот блок с HTML-заэкранированными кавычками
        # (внутри HTML-атрибута), поэтому сначала разэкранируем всю страницу
        content = html.unescape(content)
        tokens = re.findall(r',"xsrfToken":"([^"]+)"', content)
        if not tokens:
            raise ValueError("xsrf token not found")

        # На странице hh.ru может быть несколько xsrfToken. Первый из них —
        # случайное значение, которое ротируется при каждой загрузке и НЕ
        # соответствует cookie `_xsrf`, из-за чего POST на
        # /applicant/vacancy_response/popup возвращал 403 (CSRF mismatch).
        # Сервер сверяет токен именно с cookie `_xsrf`, поэтому отдаем
        # совпадающее значение, а не первое вхождение.
        cookie_xsrf = self._cookie_value("_xsrf")
        if cookie_xsrf and cookie_xsrf in tokens:
            return cookie_xsrf
        return tokens[0]

    def _get_xsrf_token(self, url: str | None = None) -> str:
        """Возвращает XSRF-токен, который выдается на сессию."""
        # Токен, который сервер реально валидирует, лежит в cookie `_xsrf`.
        # Если cookie уже есть — используем его и не делаем лишний GET.
        cookie_xsrf = self._cookie_value("_xsrf")
        if cookie_xsrf:
            return cookie_xsrf
        r = self.session.get(url or "https://hh.ru/")
        return self._extract_xsrf_token(r.text)

    # Не кэшируется: слияние кук при сохранении может сменить куку _xsrf, и
    # заголовок разошёлся бы с ней (403)
    @property
    def xsrf_token(self) -> str:
        return self._get_xsrf_token()

    @property
    def is_logged_in(self) -> bool:
        """Проверяет авторизован ли пользователь через сайт."""
        return self.session.get("https://hh.ru/settings").status_code == 200

    @cached_property
    def smtp(self) -> smtplib.SMTP | smtplib.SMTP_SSL:
        conf = self.config.get("smtp", {})
        host = conf.get("host")
        port = conf.get("port")
        user = conf.get("user")
        password = conf.get("password")
        use_ssl = conf.get("ssl", False)

        if not host or not port:
            raise ValueError("SMTP host or port not configured")

        client_cls = smtplib.SMTP_SSL if use_ssl else smtplib.SMTP
        server = client_cls(host, port)

        if not use_ssl and conf.get("starttls", True):
            server.starttls()

        if user and password:
            server.login(user, password)

        return server

    def run(self, argv: Sequence[str] | None = None) -> None | int:
        args = self._parser.parse_args(argv, namespace=BaseNamespace())
        self._assign_args(args)

        # Создаем путь до конфига
        self.config_path.mkdir(
            parents=True,
            exist_ok=True,
        )

        verbosity_level = max(
            logging.DEBUG,
            logging.WARNING - self.verbosity * 10,
        )

        setup_logger(logger, verbosity_level, self.log_file)

        logger.debug("Путь до профиля: %s", self.config_path)

        utils.setup_terminal()

        try:
            with self._graceful_sigint(args):
                if not self.operation_run:
                    self._parser.print_help(file=sys.stderr)
                    return 2
                return self._run_operation(args)
        finally:
            self._check_system_safe()

    @contextmanager
    def _graceful_sigint(self, args: BaseNamespace):
        """Мягкое прерывание по Ctrl+C (SIGINT).

        Первое нажатие останавливает операцию между шагами (через
        `_cancel_event`), второе — принудительно завершает процесс с кодом 130.
        Ручной обработчик нужен, чтобы KeyboardInterrupt не превращался в дамп
        стека внутри сетевого вызова проверки версии в `finally` (там ловится
        только `Exception`).
        """
        cancel_event = threading.Event()
        op_instance = (
            getattr(self.operation_run, "__self__", None)
            if self.operation_run
            else None
        )
        if op_instance is not None:
            op_instance._cancel_event = cancel_event
        args._cancel_event = cancel_event

        sigint_count = [0]

        def _handle_sigint(signum, frame):
            sigint_count[0] += 1
            if sigint_count[0] == 1:
                cancel_event.set()
                logger.warning(
                    "Выполнение прервано пользователем! Приступаю к Завершению работы. "
                    "Нажмите ещё раз для принудительного выхода."
                )
            else:
                sys.exit(130)

        previous_handler = signal.signal(signal.SIGINT, _handle_sigint)
        try:
            yield
        finally:
            signal.signal(signal.SIGINT, previous_handler)

    def _run_operation(self, args: BaseNamespace) -> None | int:
        """Запускает выбранную операцию и превращает исключения в сообщения."""
        try:
            return self.operation_run(self, args)
        except KeyboardInterrupt:
            logger.warning("Выполнение прервано пользователем!")
        except api.errors.CaptchaRequired as ex:
            logger.error(f"Требуется ввод капчи: {ex.captcha_url}")
        except api.errors.InternalServerError:
            logger.error(
                "Сервер HH.RU не смог обработать запрос из-за высокой"
                " нагрузки или по иной причине"
            )
        except api.errors.Forbidden:
            logger.error("Требуется авторизация")
        except (Error, ValueError) as ex:
            logger.error(ex)
        except sqlite3.Error as ex:
            logger.exception(ex)

            script_name = sys.argv[0].split(os.sep)[-1]

            logger.warning(
                f"Возможно база данных повреждена, попробуйте выполнить команду:\n\n"  # noqa: E501
                f"  {script_name} migrate-db"
            )
        except Exception as e:
            logger.exception(e)
        finally:
            # Токен мог автоматически обновиться
            try:
                if self.save_token():
                    logger.info("Токен был сохранен после обновления.")
            except Exception as ex:
                logger.error(f"Не удалось сохранить токен: {ex}")

            try:
                self.save_cookies()
            except Exception as ex:
                logger.error(f"Не удалось сохранить cookies: {ex}")
        return 1

    def _check_system_safe(self) -> None:
        """Проверка обновлений, никогда не ломающая выход из программы."""
        try:
            self._check_system()
        except KeyboardInterrupt:
            logger.warning("Выполнение прервано пользователем!")
        except Exception:
            pass

    def _assign_args(self, args: BaseNamespace) -> None:
        for name, value in vars(args).items():
            setattr(self, name, value)


def main(argv: Sequence[str] | None = None) -> None | int:
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    return HHApplicantTool().run(argv)
