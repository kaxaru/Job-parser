"""Сетевой примитив сбора: один GET -> bytes|None. Бэкенд выбирается config.HTTP_BACKEND.

- 'curl' (дефолт): отдельный процесс curl на запрос. Стабилен на Windows+VPN, где aiohttp падал
  с WinError 64; минус — спавн процесса + новый TLS на каждый запрос (потолок скорости сбора).
- 'httpx': ОДИН пулированный AsyncClient (keep-alive переиспользует TCP/TLS) — кратно быстрее на
  беспроксишном пути (hirify, HH без прокси). Проксированные запросы (ротация IP у HH) пул не
  умеет -> для них откат на curl автоматически. Экспериментальный флаг, A/B на своей сети.

Ретрай-цикл с бэкоффом и валидацию контента делают вызывающие, но САМ ЦИКЛ живёт здесь:
`fetch_bytes_retry`/`fetch_json_retry` — единственная его реализация. До 23.09.2026 он был
скопирован (`sources/{arbeitnow,getmatch,hirify,jobicy,talanto,web3career}`,
`devitjobs.py`, `ats.py`), и политику, поправленную в одном адаптере, остальные
продолжали работать по старой — то есть под троттлингом портал отдавал усечённый срез, а
санити-гейт сбора морозил кеш ВСЕХ порталов (аудит 22.09.2026, §3.1). Числа попыток и пауз
у порталов РАЗНЫЕ и остаются разными — они и есть параметр `RetryPolicy`.

`doh_url` — точечный обход сломанного системного резолвера (`curl --doh-url`). Сейчас нужен
только getmatch: 29.11.2026 локальный DNS перестал отвечать на getmatch.ru, тогда как через
DoH портал отдаёт 200.

Контракт у обоих бэкендов ОДИН: не-200, пустое тело или сбой -> None, редиректы следуются.
Разъезд здесь стоит дорого: под curl (боевой дефолт) 429/503 с телом возвращались как успех,
и адаптер принимал троттлинг за «данные кончились» — ни одного ретрая (аудит 08.08.2026).
"""
import asyncio
import json
import re
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from time import monotonic
from typing import Any, TypeVar

from hrwork.config import CURL_MAX_TIME, HTTP_BACKEND, log

T = TypeVar("T")

CURL = shutil.which("curl") or "curl"
# Код ответа curl печатает в stderr (`%{stderr}`), а НЕ хвостом к телу: тело остаётся
# байт-в-байт тем, что отдал сервер. Вариант `-w '%{http_code}'` (код в stdout) требовал бы
# срезать три байта с каждого ответа, и цена промаха там — порча HTML/JSON у всех девяти
# источников, а не пропущенный ретрай. Вариант `--fail` проще, но кода не даёт вовсе:
# не-200 из диапазона 2xx/3xx он пропускает, то есть паритета с httpx не даёт.
_STATUS_FMT = "%{stderr}%{http_code}"
_STATUS_RE = re.compile(rb"(\d{3})\s*\Z")
_status_warned = False
# Размер httpx-пула: с запасом над суммарной конкурентностью источников
# (CONCURRENCY×BATCH_MULT у HH, PAGE/ENRICH_CONCURRENCY у hirify) — пул не должен стать
# бутылочным горлышком поверх семафоров вызывающих.
HTTPX_POOL_SIZE = 40

# Эффективный бэкенд: httpx только если реально установлен, иначе тихий откат на curl.
_BACKEND = HTTP_BACKEND
if _BACKEND == "httpx":
    try:
        import httpx  # noqa: F401
        log.info("HTTP-бэкенд: httpx (пул keep-alive; проксированные запросы -> curl)")
    except ImportError:
        log.warning("HTTP_BACKEND=httpx, но httpx не установлен (pip install httpx) — откат на curl")
        _BACKEND = "curl"

_client = None          # ленивый пулированный httpx.AsyncClient
_client_loop = None     # event loop, к которому привязан клиент


def _get_client() -> Any:
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    # Клиент привязан к loop; при новом asyncio.run() (другой loop) пересоздаём, иначе
    # получили бы «Event loop is closed». Старый клиент утечёт до выхода процесса — приемлемо.
    if _client is None or _client_loop is not loop:
        import httpx
        _client = httpx.AsyncClient(
            timeout=CURL_MAX_TIME, follow_redirects=True,
            limits=httpx.Limits(max_connections=HTTPX_POOL_SIZE,
                                max_keepalive_connections=HTTPX_POOL_SIZE))
        _client_loop = loop
    return _client


async def fetch_bytes(url: str, *, headers: dict[str, Any] | None = None, proxy: str | None = None,
                      max_time: int = CURL_MAX_TIME,
                      doh_url: str | None = None,
                      cookie: str | None = None,
                      raise_on_rate_limit: bool = False) -> bytes | None:
    """GET url -> сырые bytes (или None при сбое / не-200 / пустом ответе). headers/proxy —
    структурно (бэкенд сам переведёт). Проксированный запрос под httpx-флагом идёт через curl.

    `doh_url` заставляет curl резолвить имя через DoH и требует curl-бэкенда: у httpx такой
    ручки нет, поэтому запрос с DoH уходит в curl даже при HTTP_BACKEND=httpx.

    `cookie` — строка `name=value; …` (сессия hh.ru). Под curl она уходит в конфиг на stdin,
    а не в argv: куки — такой же секрет, как пароль прокси.

    `raise_on_rate_limit` превращает HTTP 429 в `RateLimited` (с `retry_after` из тела)
    вместо `None`: так источник не тратит сотни ретраев на заблокированный IP."""
    if _BACKEND == "httpx" and proxy is None and not doh_url:
        return await _httpx_fetch(url, headers, max_time, cookie, raise_on_rate_limit)
    return await _curl_fetch(url, headers, proxy, max_time, doh_url, cookie,
                             raise_on_rate_limit)


class RateLimited(Exception):
    """HTTP 429 с явным `Retry-After`/`retry_after` в теле.

    Отдельный тип, а не `None`: иначе вызывающий не отличит «портал ответил 429 и просит
    подождать 14 часов» от транзиентного сбоя и будет долбить его ретраями. Источники,
    которым это важно (hirify), просят поднять исключение флагом `raise_on_rate_limit`.
    """

    def __init__(self, retry_after: float | None = None) -> None:
        self.retry_after = retry_after
        super().__init__(f"429 rate limited; retry_after={retry_after}")


@dataclass(frozen=True)
class RetryPolicy:
    """Политика ретраев ТРАНСПОРТА: сколько попыток и паузы между ними (экспоненциально).

    Числа НЕ унифицированы намеренно: они — свойство портала (насколько охотно он отдаёт
    срез), а не стиль кода. `attempts` — всего попыток, включая первую."""

    attempts: int
    backoff_start: float
    backoff_max: float


#: Лёгкие публичные JSON-API (arbeitnow, jobicy, web3.career) и борды ATS: короткий
#: бэкофф 1 -> 2 -> 4 с — портал либо отвечает сразу, либо лежит.
RETRY_STANDARD = RetryPolicy(attempts=3, backoff_start=1.0, backoff_max=8.0)
#: Крупные агрегаторы (hirify, getmatch, talanto): четыре попытки и потолок паузы 10 с —
#: прогон длинный, и транзиентный сбой на одной из сотен страниц стоит дороже ожидания.
RETRY_PATIENT = RetryPolicy(attempts=4, backoff_start=1.0, backoff_max=10.0)

#: Хук пустой попытки: (номер попытки, сколько она шла). Нужен там, где длительность —
#: часть диагностики (devitjobs: по времени разводятся таймаут под нагрузкой и мгновенный
#: HTTP-отказ, а `fetch_bytes` причину не отдаёт).
EmptyAttemptHook = Callable[[int, float], None]


async def _retry(attempt: Callable[[], Awaitable[T | None]], policy: RetryPolicy,
                 on_empty: EmptyAttemptHook | None = None) -> T | None:
    """Один ретрай-цикл на весь сбор: `None` от попытки -> пауза с удвоением -> ещё попытка.

    Пауза после ПОСЛЕДНЕЙ попытки не делается: ждать после того, как попытки кончились,
    нечего. Восемь из девяти прежних копий цикла спали там вхолостую (у девятой, devitjobs,
    этой паузы не было намеренно) — здесь это поведение одно на всех.
    """
    delay = policy.backoff_start
    for n in range(1, policy.attempts + 1):
        started = monotonic()
        out = await attempt()
        if out is not None:
            return out
        if on_empty is not None:
            on_empty(n, monotonic() - started)
        if n < policy.attempts:
            await asyncio.sleep(delay)
            delay = min(delay * 2, policy.backoff_max)
    return None


async def fetch_bytes_retry(url: str, *, headers: dict[str, Any] | None = None,
                            proxy: str | None = None, max_time: int = CURL_MAX_TIME,
                            policy: RetryPolicy, doh_url: str | None = None,
                            cookie: str | None = None,
                            raise_on_rate_limit: bool = False,
                            on_empty: EmptyAttemptHook | None = None) -> bytes | None:
    """GET url с ретраями транспорта -> сырые bytes либо None после всех попыток.

    Для тех, кто разбирает тело сам и по своим правилам (devitjobs.py: битый JSON — это НЕ
    повод ретраить, он логируется как своя ошибка схемы).
    """
    async def _try() -> bytes | None:
        return await fetch_bytes(url, headers=headers, proxy=proxy, max_time=max_time,
                                 doh_url=doh_url, cookie=cookie,
                                 raise_on_rate_limit=raise_on_rate_limit)

    return await _retry(_try, policy, on_empty)


async def fetch_json_retry(url: str, *, headers: dict[str, Any] | None = None,
                           proxy: str | None = None, max_time: int = CURL_MAX_TIME,
                           policy: RetryPolicy, doh_url: str | None = None,
                           cookie: str | None = None,
                           raise_on_rate_limit: bool = False,
                           parse: Callable[[Any], Any] | None = None,
                           log_context: str = "") -> Any | None:
    """GET url с ретраями транспорта -> разобранный JSON (либо None после всех попыток).

    Ретраятся и сбой транспорта, и битый JSON: и то и другое — сбой доставки, а не «выдача
    кончилась». Пустой ОТВЕТ портала (`[]`/`{}` в теле) сюда не относится — это успех, и
    отличать «троттлинг» от «конца выдачи» должен вызывающий (`base.py::get_page_with_empty_retry`).

    `parse` вытаскивает карточки из конверта портала (`payload["data"]`/`["jobs"]`/`["results"]`)
    или превращает ответ в список (web3.career отдаёт `[заголовок, справка, [вакансии]]`).
    Вернувший `None` `parse` считается сбоем и ретраится; ИСКЛЮЧЕНИЕ из `parse` наружу — это
    «ответ пришёл, но схема не наша»: ретрай не поможет, и решение ловит вызывающий (ats.py).

    `log_context` (например «arbeitnow page=3») различает в debug-строке, ЧТО не разобралось:
    на ~20k запросов прогона одна общая строка была бы бесполезной.
    """
    async def _try() -> Any | None:
        out = await fetch_bytes(url, headers=headers, proxy=proxy, max_time=max_time,
                                doh_url=doh_url, cookie=cookie,
                                raise_on_rate_limit=raise_on_rate_limit)
        if not out:
            return None
        try:
            payload = json.loads(out.decode("utf-8", "replace"))
        except json.JSONDecodeError as e:
            log.debug("{}: битый JSON ({})", log_context or url, e)
            return None
        return parse(payload) if parse is not None else payload

    return await _retry(_try, policy)


def _http_status(err: bytes) -> int | None:
    """Код ответа из write-out curl (хвост stderr). None — curl кода не дал."""
    m = _STATUS_RE.search(err)
    return int(m.group(1)) if m else None


def _warn_no_status(err: bytes) -> None:
    """Кода нет -> None по ВСЕМ запросам, и сбор молча опустеет. Молчать тут нельзя, но и
    строка на каждый из ~20k запросов прогона — не лог, поэтому предупреждаем один раз."""
    global _status_warned
    if _status_warned:
        return
    _status_warned = True
    log.warning("curl не вернул HTTP-код (-w '{}'), stderr={!r} — сбор вернёт пусто",
                _STATUS_FMT, err[:120])


def _proxy_config(proxy: str) -> bytes:
    """Строка curl-конфига с прокси: уходит в stdin (`--config -`), а не в argv.

    В `socks5://user:pass@host:port` лежит пароль, а argv любого процесса читает любой
    процесс пользователя (`Get-CimInstance Win32_Process`); `mask_proxy()` закрывает
    только лог. Альтернатива `ALL_PROXY` отвергнута: окружение процесса тоже читается
    и вдобавок НАСЛЕДУЕТСЯ потомками, а stdin живёт ровно один запрос.
    Экранирование — по правилам curl-конфига: внутри кавычек значимы `\\` и `"`.
    """
    escaped = proxy.replace("\\", "\\\\").replace('"', '\\"')
    return f'proxy = "{escaped}"\n'.encode()


def _curl_config(proxy: str | None, cookie: str | None) -> bytes | None:
    """Конфиг curl на stdin: прокси и/или куки. None — оба пусты.

    Cookie — сессия hh.ru, поэтому она не должна попасть в argv (та же причина, что у
    пароля прокси). `header = "Cookie: …"` — синтаксис curl-конфига, а не argv-флага.
    """
    parts: list[bytes] = []
    if proxy:
        parts.append(_proxy_config(proxy))
    if cookie:
        escaped = cookie.replace("\\", "\\\\").replace('"', '\\"')
        parts.append(f'header = "Cookie: {escaped}"\n'.encode())
    return b"".join(parts) or None


async def _curl_fetch(url: str, headers: dict[str, Any] | None, proxy: str | None,
                      max_time: int, doh_url: str | None = None,
                      cookie: str | None = None,
                      raise_on_rate_limit: bool = False) -> bytes | None:
    args = [CURL, "-s", "--compressed", "-L", "--max-time", str(max_time), "-w", _STATUS_FMT]
    if doh_url:
        args += ["--doh-url", doh_url]
    for k, v in (headers or {}).items():
        args += (["-A", v] if k.lower() == "user-agent" else ["-H", f"{k}: {v}"])
    cfg = _curl_config(proxy, cookie)
    if cfg is not None:
        args += ["--config", "-"]
    # `--` обязателен: url приходит и из выдачи портала (getmatch.py::_normalize), а
    # значение вида `-o C:\...\file` без разделителя стало бы опцией curl, а не адресом.
    args += ["--", url]
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE if cfg is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await proc.communicate(cfg)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    status = _http_status(err)
    if status is None:
        _warn_no_status(err)
        return None
    if status == 429 and raise_on_rate_limit:
        raise RateLimited(_retry_after(out))
    return out if status == 200 and out else None


def _retry_after(body: bytes | None) -> float | None:
    """`retry_after` из JSON-тела 429 (curl не отдаёт заголовки в write-out)."""
    if not body:
        return None
    try:
        payload = json.loads(body.decode('utf-8', 'replace'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    raw = payload.get('retry_after')
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw)


async def _httpx_fetch(url: str, headers: dict[str, Any] | None,
                       max_time: int, cookie: str | None = None,
                       raise_on_rate_limit: bool = False) -> bytes | None:
    merged = dict(headers or {})
    if cookie:
        merged["Cookie"] = cookie
    try:
        r = await _get_client().get(url, headers=merged, timeout=max_time)
    except Exception:
        return None
    if r.status_code == 429 and raise_on_rate_limit:
        raise RateLimited(_retry_after(r.content))
    if r.status_code != 200 or not r.content:
        return None
    body: bytes = r.content
    return body
