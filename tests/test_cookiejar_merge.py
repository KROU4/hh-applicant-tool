"""Слияние кук при сохранении и межпроцессная блокировка.

Несколько процессов (бот, отклики, автоответчик) читают `cookies.txt` на
старте и пишут свой jar в конце. Устаревший jar не должен затирать куки,
которые за это время записал другой процесс.
"""

from __future__ import annotations

from http.cookiejar import Cookie

import pytest

from hh_applicant_tool.utils import cookiejar as cookiejar_module
from hh_applicant_tool.utils.cookiejar import HHOnlyCookieJar
from hh_applicant_tool.utils.filelock import FileLock


def make_cookie(
    name: str,
    value: str,
    expires: int | None = 2_000_000_000,
    domain: str = ".hh.ru",
) -> Cookie:
    return Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain=domain,
        domain_specified=True,
        domain_initial_dot=domain.startswith("."),
        path="/",
        path_specified=True,
        secure=False,
        expires=expires,
        discard=expires is None,
        comment=None,
        comment_url=None,
        rest={},
        rfc2109=False,
    )


def write_file(path, *cookies: Cookie) -> None:
    jar = HHOnlyCookieJar(str(path))
    for c in cookies:
        jar.set_cookie(c)
    jar.save(ignore_discard=True, ignore_expires=True)


def load(path) -> HHOnlyCookieJar:
    jar = HHOnlyCookieJar(str(path))
    jar.load(ignore_discard=True, ignore_expires=True)
    return jar


def values(jar) -> dict[str, str]:
    return {c.name: c.value for c in jar}


def save(jar) -> None:
    jar.save(ignore_discard=True, ignore_expires=True)


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "cookies.txt"
    write_file(
        p,
        make_cookie("hhtoken", "T1"),
        make_cookie("a", "1"),
        make_cookie("b", "1"),
    )
    return p


def test_stale_jar_keeps_new_cookie_from_disk(path):
    stale, other = load(path), load(path)
    other.set_cookie(make_cookie("new", "x"))
    save(other)

    save(stale)

    assert values(load(path))["new"] == "x"
    # После сохранения устаревший jar видит чужую куку у себя
    assert values(stale)["new"] == "x"


def test_own_change_is_saved(path):
    jar, _other = load(path), load(path)
    jar.set_cookie(make_cookie("a", "2"))
    save(jar)
    assert values(load(path)) == {"hhtoken": "T1", "a": "2", "b": "1"}


def test_both_changed_disk_wins(path):
    stale, other = load(path), load(path)
    other.set_cookie(make_cookie("a", "other"))
    save(other)

    stale.set_cookie(make_cookie("a", "ours"))
    save(stale)

    assert values(load(path))["a"] == "other"
    assert values(stale)["a"] == "other"


def test_we_changed_disk_deleted_deletion_wins(path):
    stale, other = load(path), load(path)
    other.clear(".hh.ru", "/", "a")
    save(other)

    stale.set_cookie(make_cookie("a", "ours"))
    save(stale)

    assert "a" not in values(load(path))
    assert "a" not in values(stale)


def test_own_deletion_is_saved(path):
    jar = load(path)
    jar.clear(".hh.ru", "/", "a")
    save(jar)
    assert "a" not in values(load(path))


def test_disk_deletion_beats_untouched_cookie(path):
    stale, other = load(path), load(path)
    other.clear(".hh.ru", "/", "b")
    save(other)

    save(stale)

    assert "b" not in values(load(path))
    assert "b" not in values(stale)


@pytest.mark.parametrize(
    "ours, disk",
    [
        (2_100_000_000, 2_200_000_000),
        (2_200_000_000, 2_100_000_000),
        (None, 2_200_000_000),
    ],
)
def test_expires_only_difference_takes_later(path, ours, disk):
    # Оба срока позже исходного: сокращать срок слияние не умеет
    stale, other = load(path), load(path)
    other.set_cookie(make_cookie("a", "1", expires=disk))
    save(other)

    stale.set_cookie(make_cookie("a", "1", expires=ours))
    save(stale)

    expected = max(e for e in (ours, disk) if e is not None)
    saved = {c.name: c for c in load(path)}
    assert saved["a"].expires == expected
    assert {c.name: c for c in stale}["a"].expires == expected


def test_new_login_on_disk_takes_whole_disk_set(path):
    stale, other = load(path), load(path)
    # Другой процесс вошёл заново: новый hhtoken и свежие остальные куки
    other.set_cookie(make_cookie("hhtoken", "T2"))
    other.set_cookie(make_cookie("b", "fresh"))
    save(other)

    stale.set_cookie(make_cookie("a", "ours"))
    stale.set_cookie(make_cookie("c", "ours"))
    save(stale)

    expected = {"hhtoken": "T2", "a": "1", "b": "fresh"}
    assert values(load(path)) == expected
    assert values(stale) == expected


def test_unreadable_disk_file_writes_our_jar(path, caplog):
    jar = load(path)
    jar.set_cookie(make_cookie("a", "2"))
    path.write_text("это не файл кук\n", encoding="utf-8")

    save(jar)

    # Нетронутые куки не потерялись
    assert values(load(path)) == {"hhtoken": "T1", "a": "2", "b": "1"}
    assert any("куки" in r.getMessage() for r in caplog.records)


def test_save_leaves_no_temp_files(path):
    jar = load(path)
    jar.set_cookie(make_cookie("a", "2"))
    save(jar)
    leftovers = [p.name for p in path.parent.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_write_error_leaves_no_temp_files(path, monkeypatch):
    jar = load(path)
    jar.set_cookie(make_cookie("a", "2"))

    def broken_replace(src, dst):
        raise OSError("диск отвалился")

    monkeypatch.setattr(cookiejar_module.os, "replace", broken_replace)
    with pytest.raises(OSError, match="диск отвалился"):
        save(jar)
    monkeypatch.undo()

    leftovers = [p.name for p in path.parent.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []
    # Файл на диске не тронут
    assert values(load(path))["a"] == "1"


def test_jar_without_load_merges_with_disk(path):
    jar = HHOnlyCookieJar(str(path))
    jar.set_cookie(make_cookie("x", "1"))
    save(jar)
    assert values(load(path)) == {"hhtoken": "T1", "a": "1", "b": "1", "x": "1"}


def test_save_without_filename_raises():
    with pytest.raises(ValueError):
        HHOnlyCookieJar().save()


def test_file_lock_blocks_second_holder(tmp_path):
    lock_path = tmp_path / "cookies.txt.lock"
    first = FileLock(lock_path, timeout=1)
    second = FileLock(lock_path, timeout=0.1, poll=0.01)
    try:
        assert first.acquire()
        assert first.locked
        assert not second.acquire()
        assert not second.locked
        first.release()
        assert not first.locked
        assert second.acquire()
    finally:
        first.release()
        second.release()
    # Файл блокировки остаётся на диске
    assert lock_path.exists()


def test_file_lock_context_manager(tmp_path):
    lock_path = tmp_path / "x.lock"
    with FileLock(lock_path) as lock:
        assert lock.locked
        with FileLock(lock_path, timeout=0.05, poll=0.01) as other:
            assert not other.locked
    assert not lock.locked
    with FileLock(lock_path, timeout=0.05) as again:
        assert again.locked


def test_file_lock_unopenable_path_returns_false(tmp_path):
    lock = FileLock(tmp_path / "нет" / "такой" / "папки.lock", timeout=0.05)
    assert not lock.acquire()
    lock.release()
