from __future__ import annotations

import logging
import os
import re
import threading
import time
from http.cookiejar import Cookie, MozillaCookieJar

from .filelock import FileLock

logger = logging.getLogger(__package__)

CookieKey = tuple[str, str, str]

# Кука входа: её значение меняется только при новом входе по коду
LOGIN_COOKIE = "hhtoken"
REPLACE_ATTEMPTS = 3
REPLACE_PAUSE = 0.1

_MISSING = object()


def _by_key(jar) -> dict[CookieKey, Cookie]:
    return {(c.domain, c.path, c.name): c for c in jar}


def _state_of(cookies: dict[CookieKey, Cookie]):
    return {k: (c.value, c.expires) for k, c in cookies.items()}


def _later(a: Cookie, b: Cookie) -> Cookie:
    # None (сессионная кука) меньше любого срока
    return b if (b.expires or -1) > (a.expires or -1) else a


class HHOnlyCookieJar(MozillaCookieJar):
    """Хранилище, которое сохраняет куки только с хх.

    Файл делят несколько процессов. При сохранении на свежий файл
    накладываются только изменения этого jar с момента его загрузки,
    поэтому долгий процесс не затирает куки, записанные другим.
    """

    # Состояние кук на момент загрузки; None — jar не загружался
    _snapshot: dict[CookieKey, tuple[str | None, int | None]] | None = None

    def set_cookie(self, cookie: Cookie):
        # Регулярное выражение для проверки доменов hh.ru, hh.kz, hh.uz и т.д.
        pattern = r"^(?!israel\.)(?:.*?\.)?hh\.(ru|kz|uz|by|net|com)\.?$"

        if re.search(pattern, cookie.domain):
            super().set_cookie(cookie)

    def _state(self) -> dict[CookieKey, tuple[str | None, int | None]]:
        with self._cookies_lock:
            return _state_of(_by_key(self))

    def load(self, filename=None, ignore_discard=False, ignore_expires=False):
        super().load(filename, ignore_discard, ignore_expires)
        self._snapshot = self._state()

    def save(self, filename=None, ignore_discard=False, ignore_expires=False):
        filename = filename or self.filename
        if not filename:
            # Как у базового класса
            return super().save(filename, ignore_discard, ignore_expires)

        with FileLock(f"{filename}.lock", timeout=10) as lock:
            if not lock.locked:
                logger.warning(
                    "Не дождались блокировки %s.lock, сохраняем куки без неё",
                    filename,
                )
            with self._cookies_lock:
                ours = _by_key(self)
            result = self._merge(filename, ours)

            merged = HHOnlyCookieJar()
            for cookie in result.values():
                merged.set_cookie(cookie)
            self._write_atomic(merged, filename, ignore_discard, ignore_expires)

        with self._cookies_lock:
            for key, cookie in result.items():
                old = ours.get(key)
                if old is None or (old.value, old.expires) != (
                    cookie.value,
                    cookie.expires,
                ):
                    self.set_cookie(cookie)
            for domain, path, name in ours.keys() - result.keys():
                try:
                    self.clear(domain, path, name)
                except KeyError:
                    pass
            # Снимок — то, что теперь на диске, а не текущий jar: изменения
            # других потоков после слияния должны доехать при следующем save
            self._snapshot = _state_of(result)

    def _merge(
        self, filename: str, ours: dict[CookieKey, Cookie]
    ) -> dict[CookieKey, Cookie]:
        disk_jar = HHOnlyCookieJar()
        if os.path.exists(filename):
            try:
                MozillaCookieJar.load(
                    disk_jar, filename, ignore_discard=True, ignore_expires=True
                )
            except OSError as ex:  # LoadError — подкласс OSError
                # Пустым диск не считаем: из результата выпали бы все куки,
                # которые мы не трогали, и сессия была бы потеряна
                logger.warning(
                    "Не удалось прочитать куки из %s, сохраняем свои без слияния: %s",
                    filename,
                    ex,
                )
                return dict(ours)
        disk = _by_key(disk_jar)

        snapshot = self._snapshot
        base = {k: v[0] for k, v in (snapshot or {}).items()}

        if snapshot is not None and any(
            c.name == LOGIN_COOKIE and base.get(k, _MISSING) != c.value
            for k, c in disk.items()
        ):
            # Другой процесс вошёл заново: его набор кук целостный
            return disk

        result: dict[CookieKey, Cookie] = {}
        for key in ours.keys() | disk.keys() | base.keys():
            b = base.get(key, _MISSING)
            o_cookie, d_cookie = ours.get(key), disk.get(key)
            o = o_cookie.value if o_cookie else _MISSING
            d = d_cookie.value if d_cookie else _MISSING
            if o == b:
                chosen = d_cookie
            elif d == b or o == d:
                chosen = o_cookie
            else:
                # Меняли оба: записавший раньше уже закончил работу со своими
                # данными (вход, решённая капча), долгий процесс их не затирает
                chosen = d_cookie
            if chosen is None:
                continue
            if o_cookie and d_cookie and o_cookie.value == d_cookie.value:
                # hh продлевает срок кук почти каждым ответом
                chosen = _later(o_cookie, d_cookie)
            result[key] = chosen
        return result

    @staticmethod
    def _write_atomic(
        jar: MozillaCookieJar,
        filename: str,
        ignore_discard: bool,
        ignore_expires: bool,
    ) -> None:
        tmp = f"{filename}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            MozillaCookieJar.save(jar, tmp, ignore_discard, ignore_expires)
            for attempt in range(REPLACE_ATTEMPTS + 1):
                try:
                    os.replace(tmp, filename)
                    break
                except PermissionError:
                    # Windows: файл сейчас открыт другим процессом
                    if attempt == REPLACE_ATTEMPTS:
                        raise
                    time.sleep(REPLACE_PAUSE)
        finally:
            try:
                os.remove(tmp)
            except FileNotFoundError:
                pass
