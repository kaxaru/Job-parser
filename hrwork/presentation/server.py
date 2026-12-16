"""Локальный сервер ленты с автосохранением отметок: python hh.py serve.

Только stdlib (http.server), без новых зависимостей.

Архитектура: ответ — это ЗНАЧЕНИЕ (Resp); прикладные хендлеры (marks/search/страница)
возвращают Resp и не трогают сокет, а пишет его ОДИН метод _write. Маршрутизация —
таблица «путь -> метод-хендлер». Статику из data/ отдаём с gzip+ETag (сжатое кэшируется
по mtime, чтобы не пере-сжимать ~274 МБ feed-desc.js на каждый запрос); что не газипим —
стримит stdlib через super().do_GET().

  GET  /api/marks   -> текущий marks.json
  POST /api/marks   -> изменения отметок (тело — JSON {"set": {id: status}, "remove": [id]})
  GET  /api/search  -> PG full-text (tsvector), ранжированный JSON
Источник правды на диске (data/marks.json) переживает пересбор данных.
"""
import gzip
import json
import mimetypes
import os
import re
import time
from functools import partial
from html import escape
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from typing import Any, NamedTuple
from urllib.parse import parse_qs, urlparse, urlsplit

from hrwork.application import health, kanban, review, vacancy_history
from hrwork.application.apply import crm
from hrwork.application.apply.chat import chat_class
from hrwork.application.apply.forms.form_status import FormSweepStatus
from hrwork.application.apply.outcome import TransportStatus
from hrwork.application.apply.runtime.store import store
from hrwork.config import DATA_DIR, PORTAL_SITES, SERVE_PORT, SOURCES, log
from hrwork.infrastructure.storage import collected_at, read_json_or

_API = "/api/marks"
_API_SEARCH = "/api/search"
_API_APPLY = "/api/apply"
_API_FORMS = "/api/forms"          # вакансии-опросники (нужна ручная форма)
_API_STATUSES = "/api/statuses"    # статусы откликов с HH (currentApplicantState)
_API_APPLIED = "/api/applied"      # журнал откликов (крон+лента) с таймстампами
_API_CHATS = "/api/chats"          # переписка: что ответил работодатель и ждёт ли он ответа
_API_ACCOUNTS = "/api/accounts"    # аккаунты hh.ru: код, метка, состояние входа, число откликов (RFC-004)
_API_HEALTH = "/api/health"        # отчёт последнего сбора: статус, возраст кеша, источники
_API_HEALTH_HISTORY = "/api/health/history"
_API_HISTORY = "/api/history"
_API_KANBAN = "/api/kanban"
_API_REVIEW = "/api/review"
_API_REPLIES = "/api/replies"
_SRC_DIR = DATA_DIR.parent / "src"          # фронт-исходники (страница поиска)
# Маркер в src/search.html, который `_search_page` заменяет опциями порталов из config.SOURCES.
_SOURCE_OPTIONS_MARK = "<!-- SOURCE_OPTIONS -->"
_GZIP_EXT = {".html", ".js", ".css", ".json", ".svg", ".txt"}   # текст -> жмём
_MAX_BODY = 1 << 20                          # 1 МБ — потолок тела POST (marks.json мал)
_MAX_EMPLOYER = 200                          # потолок работодателя (см. _clean_line)
_MAX_OPERATION = 120                         # потолок operation_id: ключ дедупа, а не текст

# Управляющие символы: C0 + DEL + C1 и bidi-переопределения (U+202A..U+202E, U+2066..U+2069).
# Первые ломают построчный разбор журнала откликов, вторые переворачивают показ названия
# компании в ленте — и то, и другое приезжает из тела POST, то есть снаружи.
_CTRL_RX = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")

# ─────────────────────── Гарды: что отдаём и кого слушаем ───────────────────────
# Раздаём из data/ ТОЛЬКО артефакты ленты и дашборда — белым списком, а не по расширению.
# Раньше каталог отдавался целиком (`directory=DATA_DIR`), и вместе с feed.js наружу
# смотрели hh_state.json (живые куки HH), hh_token.json (OAuth), chat_messages.json
# и talanto_contacts.json (чужие ПДн): `GET /hh_state.json` = захват аккаунта (аудит 08.08.2026).
_ALLOWED_STATIC = frozenset({
    "feed.html", "feed.css", "feed.js", "feed-data.js", "feed-desc.js",
    "dashboard.html", "dashboard.css", "dashboard.js",
})
_ALLOWED_STATIC_RX = re.compile(r"^plotly-[\d.]+\.min\.js$")   # качается _ensure_plotly
# Короткие адреса страниц -> файл из белого списка. `/dashboard` добавлен 24.09.2026: владелец
# набрал его и получил 404 — дашборд отдавался только как `/dashboard.html`.
_PAGE_ALIASES = {"/": "/feed.html", "/dashboard": "/dashboard.html"}

# Петлевые имена. Сервер слушает 127.0.0.1, но браузер приходит с тем Host, который набрали:
# при DNS-rebinding это будет домен атакующего, и тогда его страница становится same-origin
# и МОЖЕТ читать ответы. Поэтому чужой Host отбиваем независимо от адреса сокета.
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

# Кэш сжатых файлов: путь -> (mtime, size, gz-байты). Инвалидируется по mtime/size.
_GZIP_CACHE: dict[str, tuple[float, int, bytes]] = {}
_GZIP_LOCK = Lock()


class Resp(NamedTuple):
    """Ответ как значение. Хендлеры его ВОЗВРАЩАЮТ, в сокет пишет один _write —
    это развязывает «что отвечаем» от «как пишем» и делает хендлеры тестируемыми."""
    status: int
    body: bytes = b""
    ctype: str | None = None
    headers: dict[str, Any] | None = None


def _json(code: int, obj: Any) -> Resp:
    return Resp(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                "application/json; charset=utf-8", {"Cache-Control": "no-store"})


def _etag(st: os.stat_result) -> str:
    return f'"{int(st.st_mtime)}-{st.st_size}"'


def _gzipped(fpath: Path, st: os.stat_result) -> bytes:
    """gz-байты файла из кэша; читаем и сжимаем лишь при промахе (сменился mtime/size)."""
    key = str(fpath)
    hit = _GZIP_CACHE.get(key)
    if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
        return hit[2]
    body = gzip.compress(fpath.read_bytes(), compresslevel=6)
    with _GZIP_LOCK:
        _GZIP_CACHE[key] = (st.st_mtime, st.st_size, body)
    return body


def _hostname(value: str) -> str:
    """Хост из `Host:`/`Origin:` без порта. Через urlsplit — он корректно снимает скобки
    у IPv6 (`[::1]:8000` -> `::1`), в отличие от rsplit по двоеточию."""
    v = value.strip()
    if "//" not in v:
        v = "//" + v
    try:
        return (urlsplit(v).hostname or "").lower()
    except ValueError:            # мусорный заголовок — считаем чужим
        return ""


def _clean_line(raw: Any, limit: int) -> str:
    """Однострочное поле из тела POST -> строка, пригодная для журнала откликов.

    Не-строка (число, объект, null) -> "": тело запроса — ЧУЖИЕ данные, деградируем молча,
    а не падаем. Управляющий символ заменяется ПРОБЕЛОМ, а не выкусывается: «ООО<LF>Ромашка»
    должно остаться «ООО Ромашка», а не склеиться в «ОООРомашка». Длина ограничена не из
    вкуса: целостность `applied_log.jsonl` держится на том, что запись остаётся ОДНОЙ
    КОРОТКОЙ строкой одного `write` (`followup.py::append_applied`)."""
    s = raw if isinstance(raw, str) else ""
    return " ".join(_CTRL_RX.sub(" ", s).split())[:limit]


def _source_options() -> str:
    """Опции `<select id="source">` страницы поиска из `config.SOURCES`.

    Единый список с лентой (чипы порталов) и с белым списком API (`search.py::SOURCES` =
    `tuple(config.SOURCES)`). Подпись — домен портала (`config.PORTAL_SITES`); портал без
    записи отдаёт свой код как есть.

    До 23.09.2026 список был ЗАХАРДКОЖЕН четырьмя порталами из девяти (аудит dwh_demo
    2026-08-09, F62): himalayas/web3/arbeitnow/jobicy фильтровались API, но не UI, то есть
    пользователь искал по четырём порталам, думая, что по всем."""
    out = ['<option value="">Все источники</option>']
    out += [f'<option value="{escape(s, quote=True)}">{escape(PORTAL_SITES.get(s, s))}</option>'
            for s in SOURCES]
    return "\n      ".join(out)


def _collect_report() -> dict[str, Any]:
    """Отчёт последнего прогона сбора (`data/collect_run.json`, schema 1) или `{}`.

    Мягкое чтение: файла нет / битый / тип не тот -> `{}`. Отсутствие отчёта — нормальное
    состояние (первый запуск, `collect --force`, кеш от версии без отчёта), а не ошибка:
    и `/api/health`, и баннер ленты обязаны работать ровно как до его появления."""
    data: dict[str, Any] = read_json_or(DATA_DIR / "collect_run.json", {})
    return data


def _cache_age_hours(collected: float | None) -> float | None:
    """Возраст кеша в часах на момент ЗАПРОСА; метки сбора нет -> None.

    Считается на сервере, а не в браузере: `/api/health` читают curl/мониторинг, где
    `Date.now()`-цикла ленты нет. Метка — `cache_meta.json::collected_at` (последняя
    УДАЧНАЯ запись кеша), а не `finished_at` отчёта: прогон мог закончиться отказом
    записи, и тогда «здоровый» отчёт не должен прятать старый срез."""
    if collected is None:
        return None
    return round((time.time() - collected) / 3600, 1)


def _health_payload() -> dict[str, Any]:
    """Тело `GET /api/health`: только документированные поля отчёта.

    Белый список, а не эхо файла целиком: `collect_run.json` пишется нашим же прогоном,
    но отдавать наружу произвольный JSON (а туда когда-нибудь положат URL с токеном,
    путь профиля или тело ответа портала) — тот же класс утечки, что закрыли
    `_ALLOWED_STATIC` (аудит 08.08.2026). Значения источников тоже пересобираются по полям."""
    report = _collect_report()
    sources: dict[str, Any] = {}
    raw_sources = report.get("sources")
    if isinstance(raw_sources, dict):
        for name, rec in raw_sources.items():
            if not isinstance(name, str) or not isinstance(rec, dict):
                continue
            sources[name] = {
                "status": rec.get("status"),
                "fresh": rec.get("fresh"),
                "prior": rec.get("prior"),
                "carried": rec.get("carried"),
                "total": rec.get("total"),
                "enriched": rec.get("enriched"),
                "duration_s": rec.get("duration_s"),
                "error": rec.get("error"),
            }
    raw_degraded = report.get("degraded")
    degraded = ([s for s in raw_degraded if isinstance(s, str)]
                if isinstance(raw_degraded, list) else [])
    last_error = next((rec["error"] for rec in reversed(list(sources.values()))
                       if isinstance(rec.get("error"), str) and rec["error"]), None)
    status = report.get("status")
    collected = collected_at()
    return {
        "status": status if isinstance(status, str) else "unknown",
        "finished_at": report.get("finished_at"),
        "collected_at": collected,
        "cache_age_hours": _cache_age_hours(collected),
        "total": report.get("total"),
        "saved": report.get("saved"),
        "degraded": degraded,
        "sources": sources,
        "last_error": last_error,
    }


class _Handler(SimpleHTTPRequestHandler):
    # ───────────────────────── маршрутизация ─────────────────────────
    def do_GET(self) -> None:
        if not self._host_ok():
            return self._write(Resp(421, b"misdirected request"))
        route = _GET_ROUTES.get(self._path())
        if route:
            return self._write(route(self))          # точный маршрут -> Resp
        return self._serve_static()                  # всё прочее -> статика из data/

    def do_POST(self) -> None:
        # POST здесь ДЕЙСТВУЕТ: /api/apply шлёт необратимый отклик работодателю,
        # /api/marks меняет отметки. До 08.08.2026 источник запроса
        # не проверялся, и любая открытая вкладка могла отправить и то, и другое —
        # simple request без preflight (аудит 08.08, п.1 и п.4).
        if not self._host_ok():
            return self._write(Resp(421, b"misdirected request"))
        if not self._same_origin():
            log.warning("POST {} отбит: чужой источник (Origin={!r}, Sec-Fetch-Site={!r})",
                        self._path(), self.headers.get("Origin"),
                        self.headers.get("Sec-Fetch-Site"))
            return self._write(Resp(403, b"cross-origin POST rejected"))
        path = self._path()
        if path == _API:
            return self._write(self._marks_post())
        if path == _API_APPLY:
            return self._write(self._apply_post())
        if path in (_API_REVIEW, _API_KANBAN):
            payload = self._read_object()
            if isinstance(payload, Resp):
                return self._write(payload)
            update = review.resolve_review if path == _API_REVIEW else kanban.update
            return self._write(_json(*update(payload)))
        return self._write(Resp(404))

    def _path(self) -> str:
        return self.path.split("?", 1)[0].rstrip("/") or "/"

    # ───────────────────────── гарды источника ─────────────────────────
    def _host_ok(self) -> bool:
        """`Host` — только петлевое имя. Отсекает DNS-rebinding: сокет слушает 127.0.0.1,
        но браузер придёт с доменом атакующего, и после ребиндинга его страница станет
        same-origin — то есть сможет ЧИТАТЬ ответы, а не только слать запросы."""
        return _hostname(self.headers.get("Host") or "") in _LOCAL_HOSTS

    def _same_origin(self) -> bool:
        """Запрос инициирован страницей этого же сервера, а не сторонним сайтом.

        `Sec-Fetch-Site` шлют все современные браузеры; `none` — прямая навигация
        пользователем, `cross-site`/`same-site` — чужая страница. Отсутствие И этого
        заголовка, И `Origin` означает не-браузерный клиент (curl, скрипт): такой доступ
        документирован как принятый риск (`security.md`, «любой процесс на машине»),
        закрываем именно браузерный вектор."""
        site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if site and site not in ("same-origin", "none"):
            return False
        origin = self.headers.get("Origin") or ""
        if origin:
            return _hostname(origin) in _LOCAL_HOSTS
        return True

    # ─────────────────── прикладные хендлеры (-> Resp) ───────────────────
    def _marks_get(self) -> Resp:
        return _json(200, store.marks())

    def _forms_get(self) -> Resp:
        """Форм-очередь с диска + признак протухшести (свип не нашёл полей/страница умерла) —
        фронт накладывает бейджи «форма»/«не актуальна» и живой счётчик БЕЗ пересборки ленты."""
        cache = store.form_cache()
        out = {}
        for vid, rec in store.forms().items():
            s = FormSweepStatus.from_code((cache.get(vid) or {}).get("status"))
            out[vid] = {**(rec if isinstance(rec, dict) else {}),
                        "dead": bool(s and s.is_dead)}
        return _json(200, out)

    def _statuses_get(self) -> Resp:
        """Статусы откликов с HH по ВСЕМ аккаунтам — фронт освежает CRM-бейджи без пересборки."""
        return _json(200, crm.statuses())

    def _accounts_get(self) -> Resp:
        """Аккаунты hh.ru (RFC-004): код, метка, состояние входа, число откликов — для баннера,
        фильтра по профилю и метки на карточке. Всегда есть хотя бы основной."""
        return _json(200, crm.accounts())

    def _chats_get(self) -> Resp:
        """Свёртка переписки ПО АККАУНТАМ: {vacancyId: {account: {kind, sender, needs_reply, …}}}.
        Индекс шаблонов строим по ВСЕМУ корпусу всех аккаунтов — иначе рассылку от имени живого
        рекрутера не отличить от личного письма. Не плоско (RFC-004): у вакансии с откликом от
        обоих чат и ДАТА разные, и фронт берёт чат профиля из фильтра (`model.js::effectiveChat`) —
        иначе под фильтром acc2 светились бы чат и дата основного. Лента берёт без пересборки."""
        chats = crm.chat_messages()                          # {vid: {account: {messages, write?}}}
        corpus = {f"{vid}:{acc}": d for vid, per in chats.items() for acc, d in per.items()}
        templates = chat_class.build_template_index(corpus)
        out: dict[str, dict[str, Any]] = {}
        for vid, per in chats.items():
            for acc, d in per.items():
                a = chat_class.analyze(d.get("messages") or [], templates, d.get("write"))
                # kind=none (последнее слово за нами) отсекаем, НО чат с контактом отдаём всегда:
                # телефон/телеграм рекрутёра не протухает после ответа (инцидент 2026-07-22).
                if a.get("kind") != "none" or a.get("contact"):
                    out.setdefault(vid, {})[acc] = a
        return _json(200, out)

    def _applied_get(self) -> Resp:
        """Журнал откликов ВСЕХ аккаунтов (id/name/url/ts/via/status/account) — календарь «мои
        отклики» и метка профиля на карточке (RFC-004)."""
        return _json(200, crm.applied())

    def _health_get(self) -> Resp:
        """`GET /api/health` — состояние последнего сбора БЕЗ разбора лога.

        HTTP всегда 200: сбой сбора — это значение (`status`: `degraded`/`failed`, плюс
        `sources` с причинами), а не ошибка транспорта. Иначе мониторинг, считающий код
        ответа, путал бы «отчёт не сформирован» с «сервер не отвечает». Недоступность
        самого сервера клиент увидит отказом соединения."""
        return _json(200, _health_payload())

    def _health_history_get(self) -> Resp:
        return _json(200, health.health_history())

    def _history_get(self) -> Resp:
        ids = parse_qs(urlsplit(self.path).query, keep_blank_values=True).get("id", [])
        if len(ids) != 1 or not ids[0].strip() or len(ids[0]) > 1024:
            return _json(400, {"error": "expected one vacancy id"})
        return _json(200, vacancy_history.history(ids[0]))

    def _kanban_get(self) -> Resp:
        return _json(200, kanban.board())

    def _replies_get(self) -> Resp:
        """Не /api/chats: после нашего ответа переписка там может исчезнуть.
        Для сравнения резюме достаточно факта входящего, текст и контакты не отдаём."""
        replies: dict[str, dict[str, bool]] = {}
        for vid, per in crm.chat_messages().items():
            for code, chat in per.items():
                if any(isinstance(m, dict) and not m.get("mine") and not m.get("bot")
                       and str(m.get("text") or "").strip() for m in chat.get("messages") or []):
                    replies.setdefault(vid, {})[code] = True
        return _json(200, replies)

    def _review_get(self) -> Resp:
        return _json(200, review.review_queue())

    def _read_object(self, *, plain_errors: bool = False) -> dict[str, Any] | Resp:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return Resp(400, b"bad content-length")
        if n < 0:   # read(-1) ждал бы закрытия соединения вместо ответа
            return Resp(400, b"bad content-length")
        if n > _MAX_BODY:
            return Resp(413, b"payload too large")
        try:
            body = json.loads(self.rfile.read(n) if n else b"{}")
        except (ValueError, RecursionError):
            error = "bad json"
        else:
            if isinstance(body, dict):
                return body
            error = "expected object"
        return Resp(400, error.encode()) if plain_errors else _json(400, {"error": error})

    def _marks_post(self) -> Resp:
        marks = self._read_object(plain_errors=True)
        if isinstance(marks, Resp):
            return marks
        updates = marks.get("set", {})
        removed = marks.get("remove", [])
        if (set(marks) - {"set", "remove"}
                or not isinstance(updates, dict)
                or not isinstance(removed, list)
                or not all(isinstance(vid, str) for vid in removed)
                or set(updates) & set(removed)):   # одна метка не может быть set и remove сразу
            return Resp(400, b"bad marks patch")
        if not updates and not removed:
            return Resp(204)          # пустой патч не переписывает marks.json зря
        store.apply_marks(updates, removed)
        return Resp(204)

    def _apply_post(self) -> Resp:
        """POST /api/apply {id, url, cover, name, employer, operation_id} -> отклик через Playwright.
        Тело: JSON. Ответ: {status, letter, operation_id}, где `status` — код `ApplyOutcome`
        (applied|already|form|skip|unconfirmed|captcha) от воркера ИЛИ `TransportStatus`
        (queued|busy|no-session|taken|error|pending|running|unknown).
        Оба типа живут в `apply/outcome.py`, подписи для ленты — `outcome.APPLY_LABELS`
        (инжектятся в `feed-data.js`). `operation_id` — стабильный ключ попытки: повтор с ним
        возвращает состояние той же операции (P1.8), а не создаёт второй отклик.
        Отклик реальный и небыстрый (браузер + DDoS-Guard) — клиент ждёт."""
        body = self._read_object()
        if isinstance(body, Resp):
            return body
        vid = str(body.get("id") or "").strip()
        if not vid:
            return _json(400, {"error": "no id"})
        # Стабильный ключ операции для дедупа повторов (P1.8). Старый клиент его не шлёт —
        # тогда ключом становится id вакансии: повтор после таймаута не создаст второй клик.
        operation_id = _clean_line(body.get("operation_id"), _MAX_OPERATION) or vid
        from hrwork.application.apply import taken
        if (owner := taken.taken_by_others().get(vid)) is not None:
            # RFC-004: на вакансию уже откликнулся другой аккаунт (или она в его очереди) —
            # до браузера и до очереди ожидания, чтобы клик не лёг туда «до лучших времён».
            return _json(200, {"status": TransportStatus.TAKEN.code, "operation_id": operation_id,
                               "owner": owner, "letter": False})
        try:
            # тёплый воркер: один браузер переиспользуется между кликами, закрывается
            # по простою (не поднимаем Playwright заново на каждый отклик).
            from hrwork.application.apply.worker import get_apply_worker
            url, cover, name = body.get("url", ""), body.get("cover", ""), body.get("name", "")
            # Работодатель фиксируется В МОМЕНТ КЛИКА и уезжает в журнал: к дренажу очереди
            # вакансия уходит из выдачи, и карточка-призрак ленты (`model.js::syntheticCard`)
            # без него не ищется ни по компании, ни воронкой (инцидент 01.08.2026).
            # Поле НЕОБЯЗАТЕЛЬНОЕ: клиент, который его не шлёт, работает как раньше.
            # Компромисс: `name`/`url` уезжают в тот же журнал без `_clean_line` — это
            # поведение существующих полей, менять его в правке про employer не стали.
            employer = _clean_line(body.get("employer"), _MAX_EMPLOYER)
            res = get_apply_worker().submit(vid, url, cover, name, employer,
                                            operation_id=operation_id)
            if res.get("status") == TransportStatus.BUSY.code:
                # браузер занят кроном -> кладём в очередь ожидания, крон дожмёт (26+)
                pos = store.enqueue(vid, url, name, cover, employer)
                return _json(200, {"status": TransportStatus.QUEUED.code, "operation_id": operation_id,
                                   "position": pos, "letter": False})
            # operation_id возвращаем ВСЕГДА: по нему клиент повторяет запрос после таймаута
            # и получает состояние операции (pending/running/результат), а не второй отклик.
            return _json(200, {**res, "operation_id": res.get("operation_id", operation_id)})
        except Exception as e:
            log.exception("apply failed")
            return _json(500, {"status": TransportStatus.ERROR.code,
                               "operation_id": operation_id,
                               "error": f"{type(e).__name__}: {e}"})

    def _search(self) -> Resp:
        """/api/search?q=&city=&sal=&fresh=&limit=&offset= -> ранжированный JSON (PG tsvector).
        БД недоступна -> 503 (лента продолжает работать)."""
        qs = parse_qs(urlparse(self.path).query)

        def one(k: str, d: Any = None) -> Any:
            return (qs.get(k) or [d])[0]

        from hrwork.infrastructure import search as search_mod
        try:
            res = search_mod.search(q=one("q"), city=one("city"), sal_min=one("sal", 0),
                                    fresh=one("fresh"), source=one("source"),
                                    limit=one("limit", 20), offset=one("offset", 0))
            return _json(200, res)
        except search_mod.SearchUnavailable as e:
            return _json(503, {"error": str(e),
                               "hint": "подними hh-postgres и прогони "
                                       "dwh_demo/search_demo/load.py"})
        except Exception as e:
            log.exception("search failed")            # трейс в лог сервера (observability)
            return _json(500, {"error": f"{type(e).__name__}: {e}"})

    def _search_page(self) -> Resp:
        fpath = _SRC_DIR / "search.html"
        if not fpath.is_file():
            return Resp(404)
        # Опции портала рендерятся из config.SOURCES, а не перечислены в файле руками
        # (аудит dwh_demo F62): список источников один на ленту, UI и API.
        page = fpath.read_text(encoding="utf-8").replace(_SOURCE_OPTIONS_MARK, _source_options())
        return Resp(200, page.encode("utf-8"), "text/html; charset=utf-8")

    # ──────────── статика data/: gzip+ETag, иначе стрим через super() ────────────
    def _serve_static(self) -> None:
        alias = _PAGE_ALIASES.get(self._path())    # _path(): без query и хвостового «/»
        if alias:
            self.path = alias
        if not self._static_allowed():
            # 404, а не 403: не подтверждаем существование файла в data/
            return self._write(Resp(404, b"not found"))
        gz = self._gzip_resp()
        if gz is not None:
            return self._write(gz)
        return super().do_GET()                       # не-текст / без gzip -> стрим stdlib

    def _static_allowed(self) -> bool:
        """Только артефакты ленты и дашборда (`_ALLOWED_STATIC`), и только из КОРНЯ data/.

        Белый список, а не чёрный: в data/ лежат куки сессии, OAuth-токен, переписка
        и контакты рекрутёров, и любое новое состояние по умолчанию должно быть закрыто,
        а не ждать, пока кто-то вспомнит дописать запрет."""
        rel = self._path().lstrip("/")
        if "/" in rel:                     # подкаталоги (reports/, browser_profile/) — мимо
            return False
        return rel in _ALLOWED_STATIC or bool(_ALLOWED_STATIC_RX.match(rel))

    def _gzip_resp(self) -> "Resp | None":
        if "gzip" not in self.headers.get("Accept-Encoding", ""):
            return None
        fpath = Path(self.translate_path(self.path))  # безопасный путь (без traversal)
        if fpath.suffix.lower() not in _GZIP_EXT or not fpath.is_file():
            return None
        st = fpath.stat()
        etag = _etag(st)
        if self.headers.get("If-None-Match") == etag:  # у клиента уже актуальная версия
            return Resp(304, headers={"ETag": etag, "Cache-Control": "no-cache"})
        ctype = mimetypes.guess_type(str(fpath))[0] or "application/octet-stream"
        return Resp(200, _gzipped(fpath, st), f"{ctype}; charset=utf-8",
                    {"Content-Encoding": "gzip", "ETag": etag, "Cache-Control": "no-cache"})

    # ─────────────────── единственный писатель в сокет ───────────────────
    def _write(self, r: Resp) -> None:
        self.send_response(r.status)
        if r.ctype:
            self.send_header("Content-Type", r.ctype)
        self.send_header("Content-Length", str(len(r.body)))
        for k, v in (r.headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if r.body and self.command != "HEAD":
            self.wfile.write(r.body)

    def log_request(self, code: Any = "-", size: Any = "-") -> None:
        # Шумный per-request access-лог глушим; через loguru логируем ТОЛЬКО проблемы
        # (4xx/5xx), нормальные 2xx молчат. Сюда проходит каждый send_response.
        if isinstance(code, int) and code >= 400:
            log.warning("{} {} -> {}", self.command, self.path, code)

    def log_message(self, *_: Any) -> None:  # дубль log_error/send_error -> глушим (см. log_request)
        pass


# Точные GET-маршруты: путь -> метод-хендлер (возвращает Resp). Определяем ПОСЛЕ класса,
# чтобы ссылаться на методы напрямую — без lambda и без обращений к приватам из модуля.
_GET_ROUTES = {
    _API:           _Handler._marks_get,
    _API_FORMS:     _Handler._forms_get,
    _API_STATUSES:  _Handler._statuses_get,
    _API_APPLIED:   _Handler._applied_get,
    _API_CHATS:     _Handler._chats_get,
    _API_ACCOUNTS:  _Handler._accounts_get,
    _API_HEALTH:    _Handler._health_get,
    _API_HEALTH_HISTORY: _Handler._health_history_get,
    _API_HISTORY:   _Handler._history_get,
    _API_KANBAN:    _Handler._kanban_get,
    _API_REVIEW:    _Handler._review_get,
    _API_REPLIES:   _Handler._replies_get,
    _API_SEARCH:    _Handler._search,
    "/search":      _Handler._search_page,
    "/search.html": _Handler._search_page,
}


def run_server(port: int = SERVE_PORT) -> None:
    handler = partial(_Handler, directory=str(DATA_DIR))
    httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
    log.success("Лента: http://127.0.0.1:{}/   (Ctrl+C — стоп)", port)
    log.info("Поиск (PG full-text): http://127.0.0.1:{}/search   (нужен hh-postgres + search_demo)", port)
    log.info("Отметки автосохраняются в {}", DATA_DIR / "marks.json")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log.info("Остановка сервера…")
    finally:
        httpd.shutdown()
        httpd.server_close()
