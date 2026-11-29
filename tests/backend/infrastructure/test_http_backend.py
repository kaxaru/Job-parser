"""Контракт сетевого примитива `net/http.py`: что считается успехом и что уходит в argv.

Оба бэкенда обязаны отвечать ОДИНАКОВО (не-200 / пустое тело / сбой -> None, редиректы
следуются): адаптеры порталов строят на этом свои ретраи, и разъезд означает, что
на боевом (curl) пути троттлинг неотличим от «данные кончились».

Сеть здесь не трогается: curl подменён на фейк, httpx-клиент — на заглушку.
"""
import asyncio
from typing import Any

import pytest

from hrwork.config import log
from hrwork.infrastructure.net import http as H

URL = "https://portal.example/api/jobs?page=1"
BODY = b'{"items": [1, 2, 3]}'
# Пароль прокси — то, что НЕ должно попасть в список аргументов процесса.
PROXY = "socks5://hh_user:s3cr3t-pass@10.0.0.7:1080"


class _FakeCurl:
    """Подмена `asyncio.create_subprocess_exec`: запоминает argv/stdin, отдаёт готовый ответ.

    `status` — то, что curl печатает по `-w` в stderr; `stdout` — тело ответа.
    """

    def __init__(self, stdout: bytes = BODY, status: bytes = b"200", returncode: int = 0) -> None:
        self._stdout, self._status = stdout, status
        self.returncode = returncode
        self.calls = 0
        self.args: list[str] = []
        self.stdin_payload: bytes | None = None

    def __call__(self, *args: str, **kwargs: Any) -> Any:
        self.calls += 1
        self.args = list(args)
        return self._spawn()

    async def _spawn(self) -> "_FakeCurl":
        return self

    async def communicate(self, data: bytes | None = None) -> tuple[bytes, bytes]:
        self.stdin_payload = data
        return self._stdout, self._status


def _fetch(monkeypatch: pytest.MonkeyPatch, curl: _FakeCurl,
           url: str = URL, proxy: str | None = None,
           doh_url: str | None = None, cookie: str | None = None,
           raise_on_rate_limit: bool = False) -> bytes | None:
    monkeypatch.setattr(H, "_BACKEND", "curl")      # боевой дефолт, не зависим от .env прогона
    monkeypatch.setattr(asyncio, "create_subprocess_exec", curl)
    return asyncio.run(H.fetch_bytes(url, headers={"User-Agent": "UA"}, proxy=proxy,
                                     doh_url=doh_url, cookie=cookie,
                                     raise_on_rate_limit=raise_on_rate_limit))


# ── Код ответа: паритет с httpx (аудит 08.08.2026, п.10) ────────────────────────────────
# Было: curl звался без --fail и без разбора кода, поэтому тело 429/503 возвращалось КАК
# УСПЕХ. Адаптер видел «страница пуста» и не ретраил ни разу, тогда как под HTTP_BACKEND=httpx
# тот же ответ давал 4 попытки с бэкоффом.

def test_ok_response_returns_body_bytes(monkeypatch):
    assert _fetch(monkeypatch, _FakeCurl(stdout=BODY, status=b"200")) == BODY


@pytest.mark.parametrize("status", [b"301", b"400", b"404", b"429", b"500", b"503"])
def test_non_200_response_is_not_returned_as_data(monkeypatch, status):
    # тело ошибки портала не должно доехать до адаптера ни под каким кодом
    assert _fetch(monkeypatch, _FakeCurl(stdout=b'{"error": "too many requests"}',
                                         status=status)) is None


def test_empty_body_with_200_returns_none(monkeypatch):
    assert _fetch(monkeypatch, _FakeCurl(stdout=b"", status=b"200")) is None


def test_rate_limit_raises_with_retry_after_when_requested(monkeypatch):
    """hirify просит `raise_on_rate_limit`: 429 не должен превращаться в None и
    запускать четыре ретрая на каждую из 1900 страниц."""
    curl = _FakeCurl(stdout=b'{"retry_after": 51851}', status=b"429")
    with pytest.raises(H.RateLimited) as err:
        _fetch(monkeypatch, curl, raise_on_rate_limit=True)
    assert err.value.retry_after == 51851


def test_rate_limit_stays_none_without_flag(monkeypatch):
    assert _fetch(monkeypatch, _FakeCurl(stdout=b'{"retry_after": 10}',
                                         status=b"429")) is None


def test_curl_process_failure_returns_none(monkeypatch):
    # обрыв связи: curl вышел с 7 (couldn't connect) и кода ответа нет
    assert _fetch(monkeypatch, _FakeCurl(stdout=b"", status=b"000", returncode=7)) is None


def test_unreadable_status_returns_none_and_warns_once(monkeypatch):
    """Кода нет -> None по всем запросам, и сбор опустеет. Это обязано быть видно в логе,
    но ровно одной строкой: на прогоне сбора запросов ~20 тысяч."""
    monkeypatch.setattr(H, "_status_warned", False)
    curl = _FakeCurl(stdout=BODY, status=b"curl: unknown --write-out variable")
    seen: list[str] = []
    sink = log.add(lambda m: seen.append(m.record["message"]), level="WARNING")
    try:
        assert _fetch(monkeypatch, curl) is None
        assert _fetch(monkeypatch, curl) is None
    finally:
        log.remove(sink)
    assert len(seen) == 1
    assert "HTTP-код" in seen[0]


def test_redirects_are_followed_like_httpx(monkeypatch):
    """follow_redirects=True у httpx -> -L у curl: иначе один и тот же адрес отдаёт
    данные под одним бэкендом и None под другим."""
    curl = _FakeCurl()
    _fetch(monkeypatch, curl)
    assert "-L" in curl.args


@pytest.mark.parametrize("status,expected", [(200, BODY), (429, None), (503, None), (302, None)])
def test_httpx_backend_agrees_with_curl_on_status(monkeypatch, status, expected):
    """Вторая сторона паритета: контракт не должен уехать и со стороны httpx."""
    class _Resp:
        status_code = status
        content = BODY

    class _Client:
        async def get(self, url, headers=None, timeout=None):
            return _Resp()

    monkeypatch.setattr(H, "_get_client", _Client)
    assert asyncio.run(H._httpx_fetch(URL, None, 5)) == expected


# ── argv: разделитель и пароль прокси (аудит 08.08.2026, пп. 48 и 47) ───────────────────

def test_url_goes_after_option_separator(monkeypatch):
    """url приезжает из выдачи портала (getmatch.py::_normalize), а не только из констант:
    без `--` значение вида `-o C:\\...\\file` стало бы опцией curl, а не адресом."""
    evil = "-oC:\\Users\\user\\pwned.txt"
    curl = _FakeCurl()
    _fetch(monkeypatch, curl, url=evil)
    assert curl.args[-2:] == ["--", evil]


def test_proxy_password_never_reaches_process_arguments(monkeypatch):
    """argv читает любой процесс пользователя (`Get-CimInstance Win32_Process`), поэтому
    опция с паролем уходит в stdin curl (`--config -`), а не в командную строку."""
    curl = _FakeCurl()
    assert _fetch(monkeypatch, curl, proxy=PROXY) == BODY     # запрос через прокси всё ещё работает
    assert [a for a in curl.args if "s3cr3t-pass" in a] == []
    assert "--proxy" not in curl.args
    assert curl.args.count("--config") == 1
    assert curl.stdin_payload == b'proxy = "socks5://hh_user:s3cr3t-pass@10.0.0.7:1080"\n'


def test_direct_request_sends_nothing_to_stdin(monkeypatch):
    curl = _FakeCurl()
    _fetch(monkeypatch, curl)
    assert "--config" not in curl.args
    assert curl.stdin_payload is None


# ── DoH: обход сломанного системного резолвера (29.11.2026) ─────────────────────────────
DOH = "https://1.1.1.1/dns-query"


def test_doh_url_is_passed_to_curl_when_asked(monkeypatch):
    """getmatch.ru перестал резолвиться системным DNS, а через DoH API отдаёт 200.
    Без этой опции curl снова падает на `Could not resolve host`."""
    curl = _FakeCurl()
    assert _fetch(monkeypatch, curl, doh_url=DOH) == BODY
    assert curl.args[curl.args.index("--doh-url") + 1] == DOH


def test_no_doh_url_means_no_doh_flag(monkeypatch):
    curl = _FakeCurl()
    _fetch(monkeypatch, curl)
    assert "--doh-url" not in curl.args


def test_doh_request_uses_curl_even_when_httpx_backend_is_selected(monkeypatch):
    """У httpx нет ручки DoH: запрос с ним обязан уйти в curl, иначе getmatch снова
    останется без данных при HTTP_BACKEND=httpx."""
    monkeypatch.setattr(H, "_BACKEND", "httpx")
    curl = _FakeCurl()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", curl)
    assert asyncio.run(H.fetch_bytes(URL, doh_url=DOH)) == BODY
    assert curl.args[curl.args.index("--doh-url") + 1] == DOH


# ── Cookie сессии: секрет не должен попасть в argv (29.11.2026) ─────────────────────────
COOKIE = "sid=secret-value; _hi=12345"


def test_cookie_is_passed_via_stdin_not_argv(monkeypatch):
    """HH-карточка без кук отдаёт DDoS-Guard, поэтому куки нужны. Но argv читает любой
    процесс пользователя, как и пароль прокси: Cookie уходит в конфиг curl на stdin."""
    curl = _FakeCurl()
    assert _fetch(monkeypatch, curl, cookie=COOKIE) == BODY
    assert all(COOKIE not in arg for arg in curl.args)
    assert curl.stdin_payload is not None
    assert COOKIE in curl.stdin_payload.decode()


def test_proxy_and_cookie_share_one_stdin_config(monkeypatch):
    """Один `--config -` на запрос: две секции в одном stdin, без второго процесса."""
    curl = _FakeCurl()
    assert _fetch(monkeypatch, curl, proxy=PROXY, cookie=COOKIE) == BODY
    assert curl.args.count("--config") == 1
    assert b"proxy = " in (curl.stdin_payload or b"")
    assert COOKIE.encode() in (curl.stdin_payload or b"")


@pytest.mark.parametrize("raw,expected", [
    ('socks5://u:pa"ss@h:1', b'proxy = "socks5://u:pa\\"ss@h:1"\n'),
    ("socks5://u:pa\\ss@h:1", b'proxy = "socks5://u:pa\\\\ss@h:1"\n'),
])
def test_proxy_config_escapes_curl_syntax(raw, expected):
    # внутри кавычек curl-конфига значимы обратный слеш и кавычка — иначе прокси
    # молча не применится, и запросы уйдут с домашнего IP
    assert H._proxy_config(raw) == expected


# ── Ретрай-цикл: единственная реализация на весь сбор (аудит 22.09.2026, §3.1) ──────────
# До правки цикл был скопирован по адаптерам, и политику, поправленную в одном, остальные
# продолжали работать по старой. Здесь закреплён САМ цикл: сколько попыток, какие паузы,
# что считается сбоем и что — успехом.

POLICY = H.RetryPolicy(attempts=3, backoff_start=2.0, backoff_max=8.0)
DOC = b'{"items": [1, 2, 3]}'


def _retry_env(monkeypatch: pytest.MonkeyPatch, bodies: list[bytes | None]) -> tuple[list[str], list[float]]:
    """Транспорт отвечает телами по очереди (последнее залипает); паузы записываются."""
    calls: list[str] = []
    sleeps: list[float] = []

    async def fake_fetch(url: str, **_kw: Any) -> bytes | None:
        calls.append(url)
        return bodies[min(len(calls) - 1, len(bodies) - 1)]

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(H, "fetch_bytes", fake_fetch)
    monkeypatch.setattr(H.asyncio, "sleep", fake_sleep)
    return calls, sleeps


def test_doh_url_reaches_the_transport_through_json_retry(monkeypatch):
    """Реторты не должны терять doh_url: иначе getmatch-путь под ретраем снова пойдёт
    через сломанный системный DNS."""
    seen: list[dict[str, Any]] = []

    async def fake_fetch(_url: str, **kw: Any) -> bytes | None:
        seen.append(kw)
        return DOC

    monkeypatch.setattr(H, "fetch_bytes", fake_fetch)
    assert asyncio.run(H.fetch_json_retry(URL, policy=POLICY, doh_url=DOH)) == {
        "items": [1, 2, 3]}
    assert seen[0]["doh_url"] == DOH


def test_failed_attempt_is_retried_and_data_of_a_later_attempt_is_taken(monkeypatch):
    calls, sleeps = _retry_env(monkeypatch, [None, None, DOC])
    assert asyncio.run(H.fetch_json_retry(URL, policy=POLICY)) == {"items": [1, 2, 3]}
    assert len(calls) == 3
    # после ПОСЛЕДНЕЙ попытки паузы нет: ждать после того, как попытки кончились, нечего
    assert sleeps == [2.0, 4.0]


def test_attempts_and_pauses_come_from_the_policy(monkeypatch):
    calls, sleeps = _retry_env(monkeypatch, [None])
    assert asyncio.run(H.fetch_json_retry(URL, policy=H.RetryPolicy(
        attempts=4, backoff_start=2.0, backoff_max=8.0))) is None
    assert len(calls) == 4
    assert sleeps == [2.0, 4.0, 8.0]


def test_backoff_is_capped_at_the_policy_ceiling(monkeypatch):
    """Потолок важен и по делу: без него паузы уходят в минуты и прогон не заканчивается."""
    _, sleeps = _retry_env(monkeypatch, [None])
    assert asyncio.run(H.fetch_json_retry(URL, policy=H.RetryPolicy(
        attempts=5, backoff_start=2.0, backoff_max=8.0))) is None
    assert sleeps == [2.0, 4.0, 8.0, 8.0]


def test_malformed_json_is_retried_like_a_transport_failure(monkeypatch):
    """Тело под троттлингом — это сбой ДОСТАВКИ, а не «выдача кончилась»: под curl 429/503
    с телом уже один раз доехали до адаптера как данные (аудит 08.08.2026)."""
    calls, sleeps = _retry_env(monkeypatch, [b"<html>maintenance</html>", DOC])
    assert asyncio.run(H.fetch_json_retry(URL, policy=POLICY)) == {"items": [1, 2, 3]}
    assert len(calls) == 2
    assert sleeps == [2.0]


def test_empty_json_list_is_success_not_a_failure(monkeypatch):
    """Пустая выдача портала — УСПЕХ цикла: отличать троттлинг от конца списка обязан
    вызывающий (`base.py::get_page_with_empty_retry`), а не повторы транспорта."""
    calls, sleeps = _retry_env(monkeypatch, [b'{"items": []}', DOC])
    assert asyncio.run(H.fetch_json_retry(URL, policy=POLICY,
                                          parse=lambda p: p.get("items") or [])) == []
    assert (len(calls), sleeps) == (1, [])


def test_parse_returning_none_counts_as_a_failure_and_is_retried(monkeypatch):
    """web3.career отдаёт `[заголовок, справка, [вакансии]]`: пока форма не та, попытки
    продолжаются — иначе троттлинг записался бы как «по тегу ничего нет»."""
    calls, _ = _retry_env(monkeypatch, [DOC])
    assert asyncio.run(H.fetch_json_retry(URL, policy=POLICY, parse=lambda p: None)) is None
    assert len(calls) == 3


def test_schema_error_from_parse_stops_retrying_at_once(monkeypatch):
    """Ответ пришёл, но схема не наша — ретрай не поможет, поэтому исключение уходит наружу
    (так его ловит `ats.py::fetch_board` и считает борд мёртвым ровно один раз)."""
    calls, sleeps = _retry_env(monkeypatch, [DOC])

    def _bad_schema(_payload: Any) -> Any:
        raise AttributeError("нет поля jobs")

    with pytest.raises(AttributeError):
        asyncio.run(H.fetch_json_retry(URL, policy=POLICY, parse=_bad_schema))
    assert (len(calls), sleeps) == (1, [])


def test_bytes_retry_hands_over_any_non_empty_body_without_parsing_it(monkeypatch):
    """`fetch_bytes_retry` нужен тем, кто разбирает тело сам: devitjobs считает битый JSON
    ошибкой схемы, а не поводом ретраить (иначе 4 попытки по 30 с на HTML вместо данных)."""
    calls, sleeps = _retry_env(monkeypatch, [b"<html>maintenance</html>", DOC])
    assert asyncio.run(H.fetch_bytes_retry(URL, policy=POLICY)) == b"<html>maintenance</html>"
    assert (len(calls), sleeps) == (1, [])


def test_empty_attempt_hook_reports_the_number_and_the_duration(monkeypatch):
    """Ради этого хука devitjobs различает таймаут под нагрузкой (около лимита) и мгновенный
    HTTP-отказ: `fetch_bytes` причину сбоя не отдаёт."""
    _, sleeps = _retry_env(monkeypatch, [None])
    durations = [0.0, 90.0] * 2          # started -> elapsed для каждой попытки
    monkeypatch.setattr(H, "monotonic", lambda: durations.pop(0))
    seen: list[tuple[int, float]] = []
    assert asyncio.run(H.fetch_bytes_retry(URL, policy=H.RetryPolicy(
        attempts=2, backoff_start=30.0, backoff_max=120.0),
        on_empty=lambda n, e: seen.append((n, e)))) is None
    assert seen == [(1, 90.0), (2, 90.0)]
    assert sleeps == [30.0]
