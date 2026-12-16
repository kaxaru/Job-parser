"""Тесты локального сервера ленты (hh.py serve): маршрутизация, gzip-кэш, лимит тела POST.

Проверяем ПРИКЛАДНОЙ слой через Resp-архитектуру — без живого сокета. _Handler наследует
SimpleHTTPRequestHandler, чей __init__ сразу вычитывает запрос из сокета, поэтому instance
строим через __new__ и выставляем ТОЛЬКО те атрибуты, которые читают хендлеры
(path/command/headers/rfile/directory). headers — обычный dict: код зовёт лишь .get(...).
"""
import gzip
import io
import json

import pytest

from hrwork.config import SOURCES
from hrwork.presentation import server
from hrwork.presentation.server import Resp, _Handler

_LOCAL = {"Host": "127.0.0.1:8000"}    # заголовки легитимного запроса «от своей же страницы»


def _bare_handler(path="/", command="GET", headers=None, body=b"", directory=None):
    """_Handler без __init__ (иначе он полез бы слушать сокет). Ставим то, что нужно хендлеру.

    `Host` подставляется по умолчанию: без него гард `_host_ok` (защита от DNS-rebinding)
    отбил бы КАЖДЫЙ запрос, и тесты проверяли бы только гард. Свои заголовки — явным
    аргументом; тесты гардов ниже так и делают."""
    h = _Handler.__new__(_Handler)
    h.path = path
    h.command = command
    h.headers = {**_LOCAL, **(headers or {})}   # dict достаточно: код зовёт только .get(...)
    h.rfile = io.BytesIO(body)
    if directory is not None:
        h.directory = directory        # translate_path маппит URL -> файл относительно него
    return h


@pytest.fixture(autouse=True)
def _isolate_gzip_cache():
    # _GZIP_CACHE — модульный глобал; чистим вокруг каждого теста, чтобы кэш не протекал между ними.
    server._GZIP_CACHE.clear()
    yield
    server._GZIP_CACHE.clear()


# ───────────────────────────── маршрутизация ─────────────────────────────

@pytest.mark.parametrize("raw, expected", [
    ("/api/marks?id=1&x=2", "/api/marks"),   # query отрезается
    ("/api/marks/",          "/api/marks"),   # хвостовой слэш снимается
    ("/api/marks",           "/api/marks"),   # канон остаётся собой
    ("/search/?q=py",        "/search"),       # слэш + query вместе
    ("/",                    "/"),              # корень
    ("",                     "/"),              # пусто -> корень (rstrip опустошил бы путь)
])
def test_path_strips_query_and_trailing_slash(raw, expected):
    # Нормализация пути — то, по чему потом ищется маршрут; ломается она -> ломается роутинг.
    assert _bare_handler(path=raw)._path() == expected


@pytest.mark.parametrize("path, handler", [
    (server._API,          _Handler._marks_get),
    (server._API_FORMS,    _Handler._forms_get),
    (server._API_STATUSES, _Handler._statuses_get),
    (server._API_APPLIED,  _Handler._applied_get),
    (server._API_CHATS,    _Handler._chats_get),
    (server._API_HEALTH,   _Handler._health_get),
    (server._API_SEARCH,   _Handler._search),
    ("/search",            _Handler._search_page),
    ("/search.html",       _Handler._search_page),
])
def test_known_get_paths_map_to_expected_handlers(path, handler):
    # Тест-страж согласованности таблицы маршрутов: путь -> ровно тот метод, что задуман.
    assert server._GET_ROUTES[path] is handler


def test_do_get_dispatches_known_path_to_its_registered_handler(monkeypatch):
    # _GET_ROUTES держит ССЫЛКИ на функции, снятые на этапе определения класса, поэтому
    # подменять маршрут надо через setitem словаря, а не setattr метода класса.
    sentinel = Resp(299, b"routed")
    monkeypatch.setitem(server._GET_ROUTES, server._API, lambda self: sentinel)
    h = _bare_handler(path=server._API)
    captured = []
    h._write = captured.append          # единственный писатель в сокет -> перехватываем Resp
    h.do_GET()
    assert captured == [sentinel]


def test_unknown_get_path_falls_through_to_static():
    # Неизвестный GET не идёт в _write/_GET_ROUTES, а отдаётся статике из data/ (stdlib-стрим).
    h = _bare_handler(path="/definitely-not-a-route")
    called = []
    h._serve_static = lambda: called.append(True)
    h.do_GET()
    assert called == [True]


# ────────────── /api/health: отчёт последнего сбора (29.11.2026) ──────────────
# Отчёт `data/collect_run.json` (schema 1) — единственный способ увидеть, что сбор
# отработал НЕПОЛНО, не открывая logs/cron_collect.log. Хендлер обязан отвечать и без
# файла: кеш мог собраться версией без отчёта, и это не ошибка.
#
# Метка кеша и «сейчас» фиксированы: 1_770_878_400.0 = 2026-02-12 06:40 UTC, «сейчас» —
# на 5 ч позже, поэтому cache_age_hours считается В СЕРВЕРЕ литералом 5.0.

_COLLECTED = 1_770_878_400.0
_NOW = _COLLECTED + 5 * 3600
_HEALTH_REPORT = {
    "schema": 1,
    "started_at": "2026-11-29T10:00:00+00:00",
    "finished_at": "2026-11-29T10:03:00+00:00",
    "status": "degraded",
    "force": False,
    "saved": True,
    "total": 144360,
    "cache_before": {"collected_at": _COLLECTED, "count": 144000},
    "degraded": ["hh"],
    "sources": {
        "hh": {"status": "degraded", "fresh": 20976, "prior": 20976, "carried": 0,
               "total": 20976, "enriched": 20976, "duration_s": 123.4,
               "error": "Timeout 30s"},
    },
}


def _health(tmp_path, monkeypatch, report=None, collected=_COLLECTED):
    """`GET /api/health` -> (код, разобранный JSON). Отчёт — файлом на диске, как в жизни."""
    if report is not None:
        (tmp_path / "collect_run.json").write_text(json.dumps(report), encoding="utf-8")
    monkeypatch.setattr(server, "DATA_DIR", tmp_path)
    monkeypatch.setattr(server, "collected_at", lambda: collected)
    monkeypatch.setattr(server.time, "time", lambda: _NOW)
    r = _bare_handler(path=server._API_HEALTH)._health_get()
    return r.status, json.loads(r.body)


def test_health_without_report_answers_unknown_and_keeps_age_only(tmp_path, monkeypatch):
    """Отчёта нет -> 200 со `status: unknown`, но возраст кеша всё равно считается.

    Это состояние file://-сборки и кеша от версии без отчёта; отвечать 404 значило бы
    «сервер сломан», хотя живёт он нормально, просто отчёта никто не писал."""
    status, body = _health(tmp_path, monkeypatch)
    assert status == 200
    assert body == {
        "status": "unknown",
        "finished_at": None,
        "collected_at": _COLLECTED,
        "cache_age_hours": 5.0,
        "total": None,
        "saved": None,
        "degraded": [],
        "sources": {},
        "last_error": None,
    }


def test_health_reports_degraded_source_without_log(tmp_path, monkeypatch):
    """Деградировавший источник виден полем `sources`, а ошибка — и там, и в `last_error`.

    Ровно ради этого маршрут и заведён: `cron_collect.log` — не интерфейс, а источник
    потери (himalayas 1913 против 26148 в базе) нашли через сутки по остановившимся откликам."""
    status, body = _health(tmp_path, monkeypatch, report=_HEALTH_REPORT)
    assert status == 200
    assert body == {
        "status": "degraded",
        "finished_at": "2026-11-29T10:03:00+00:00",
        "collected_at": _COLLECTED,
        "cache_age_hours": 5.0,
        "total": 144360,
        "saved": True,
        "degraded": ["hh"],
        "sources": {"hh": {"status": "degraded", "fresh": 20976, "prior": 20976,
                           "carried": 0, "total": 20976, "enriched": 20976,
                           "duration_s": 123.4, "error": "Timeout 30s"}},
        "last_error": "Timeout 30s",
    }


def test_health_failed_run_is_a_value_inside_200(tmp_path, monkeypatch):
    """Сбой сбора -> HTTP 200 и `status: failed`. Код ответа говорит о транспорте, а не
    о здоровье данных: иначе мониторинг путал бы «сбор упал» с «сервер лёг»."""
    status, body = _health(tmp_path, monkeypatch,
                           report={**_HEALTH_REPORT, "status": "failed", "saved": False})
    assert status == 200
    assert (body["status"], body["saved"]) == ("failed", False)


def test_health_cache_age_absent_without_collected_mark(tmp_path, monkeypatch):
    # Метки кеша нет (кеш от версии без неё) -> null, а не 1970 год в часах.
    _, body = _health(tmp_path, monkeypatch, collected=None)
    assert (body["collected_at"], body["cache_age_hours"]) == (None, None)


def test_health_with_corrupt_report_falls_back_to_unknown(tmp_path, monkeypatch):
    """Битый JSON (оборванная запись) не роняет маршрут: read_json_or отдаёт {}."""
    (tmp_path / "collect_run.json").write_text('{"status": "ok"', encoding="utf-8")
    monkeypatch.setattr(server, "DATA_DIR", tmp_path)
    monkeypatch.setattr(server, "collected_at", lambda: _COLLECTED)
    monkeypatch.setattr(server.time, "time", lambda: _NOW)
    r = _bare_handler(path=server._API_HEALTH)._health_get()
    assert (r.status, json.loads(r.body)["status"]) == (200, "unknown")


def test_health_does_not_expose_undocumented_fields(tmp_path, monkeypatch):
    """Наружу уходят только документированные поля.

    В отчёт когда-нибудь положат URL с токеном или путь профиля; маршрут — это ещё одна
    дверь в тот же `data/`, и она не должна раздавать файл целиком (класс дефекта
    `_ALLOWED_STATIC`, аудит 08.08.2026)."""
    report = {
        **_HEALTH_REPORT,
        "cookies": "SESSION=SECRET-COOKIE",
        "access_token": "SECRET-TOKEN",
        "sources": {"hh": {**_HEALTH_REPORT["sources"]["hh"],
                           "cookie_header": "SECRET-SOURCE-COOKIE"}},
    }
    r = _bare_handler(path=server._API_HEALTH)
    monkeypatch.setattr(server, "DATA_DIR", tmp_path)
    monkeypatch.setattr(server, "collected_at", lambda: _COLLECTED)
    monkeypatch.setattr(server.time, "time", lambda: _NOW)
    (tmp_path / "collect_run.json").write_text(json.dumps(report), encoding="utf-8")
    body = r._health_get().body.decode("utf-8")
    assert "SECRET" not in body
    assert ({"cookies", "access_token", "cookie_header"} & set(json.loads(body))) == set()


def test_unknown_post_path_returns_404():
    # POST по несуществующему пути -> явный Resp(404), без обращения к хендлерам.
    h = _bare_handler(path="/api/nope", command="POST")
    captured = []
    h._write = captured.append
    h.do_POST()
    assert captured[0].status == 404


@pytest.mark.parametrize("path, attr, marker", [
    (server._API,       "_marks_post", b"marks"),
    (server._API_APPLY, "_apply_post", b"apply"),
])
def test_known_post_paths_dispatch_to_their_handlers(path, attr, marker):
    # Каждый известный POST-путь уходит в СВОЙ хендлер (do_POST зовёт self._*_post() по имени).
    h = _bare_handler(path=path, command="POST")
    setattr(h, attr, lambda: Resp(299, marker))
    captured = []
    h._write = captured.append
    h.do_POST()
    assert captured[0] == Resp(299, marker)


# ───────────── гарды источника: CSRF и DNS-rebinding (аудит 08.08.2026) ─────────────
# POST здесь ДЕЙСТВУЕТ: /api/apply шлёт необратимый отклик работодателю, /api/marks
# меняет журнал отметок. До фикса источник запроса не проверялся, и любая открытая вкладка
# могла отправить и то, и другое simple-запросом без preflight.


def _post(path=server._API_APPLY, headers=None):
    """POST через do_POST с перехватом Resp. Хендлер подменён: до него дойти НЕ должно,
    если гард сработал, — а если дошло, отличим по статусу 299."""
    h = _bare_handler(path=path, command="POST", headers=headers)
    h._marks_post = h._apply_post = lambda: Resp(299, b"reached handler")
    captured = []
    h._write = captured.append
    h.do_POST()
    return captured[0]


@pytest.mark.parametrize("site", ["cross-site", "same-site"])
def test_post_from_another_site_is_rejected(site):
    # Sec-Fetch-Site шлют все современные браузеры; чужая страница -> 403 до хендлера.
    assert _post(headers={"Sec-Fetch-Site": site}).status == 403


@pytest.mark.parametrize("origin", [
    "https://evil.example",
    "http://evil.example:8000",
    "http://127.0.0.1.evil.example",     # петлевой адрес как ПРЕФИКС чужого домена
])
def test_post_with_foreign_origin_is_rejected(origin):
    assert _post(headers={"Origin": origin}).status == 403


@pytest.mark.parametrize("site", ["same-origin", "none"])
def test_post_from_own_page_passes(site):
    # `none` — прямая навигация пользователем, не чужая страница.
    r = _post(headers={"Sec-Fetch-Site": site, "Origin": "http://127.0.0.1:8000"})
    assert r == Resp(299, b"reached handler")


def test_post_without_browser_headers_passes():
    """Ни Origin, ни Sec-Fetch-Site -> не браузер (curl, скрипт). Такой доступ
    задокументирован как принятый риск: закрываем именно браузерный вектор."""
    assert _post().status == 299


@pytest.mark.parametrize("host", ["evil.example", "evil.example:8000", "10.0.0.5:8000"])
def test_request_with_foreign_host_is_rejected(host):
    """DNS-rebinding: сокет слушает 127.0.0.1, но браузер приходит с доменом атакующего,
    и после ребиндинга его страница становится same-origin — то есть может ЧИТАТЬ ответы.
    Отбиваем и POST, и GET."""
    assert _post(headers={"Host": host}).status == 421
    h = _bare_handler(path=server._API_CHATS, headers={"Host": host})
    captured = []
    h._write = captured.append
    h.do_GET()
    assert captured[0].status == 421


@pytest.mark.parametrize("host", ["127.0.0.1:8000", "localhost:8000", "[::1]:8000", "localhost"])
def test_loopback_hosts_pass(host):
    """Петлевой Host пропускается СКВОЗЬ гард — до прикладного хендлера (сентинел 299).

    IPv6 в Host идёт в скобках — urlsplit их снимает, rsplit по ':' сломался бы.
    Проверяем наблюдаемый ответ, а не приватный `_host_ok()`: негативная сторона
    (`test_request_with_foreign_host_is_rejected`) уже ходит через do_POST, и позитивная
    обязана идти тем же путём — иначе перестановка гардов в do_POST осталась бы
    незамеченной (аудит 09.08.2026)."""
    assert _post(headers={"Host": host}) == Resp(299, b"reached handler")


# ───────────── раздача data/: белый список (аудит 08.08.2026, п.2) ─────────────

def _get(path, directory=None, headers=None):
    """GET через do_GET с перехватом Resp — наблюдаемый ответ вместо приватного предиката."""
    h = _bare_handler(path=path, directory=directory, headers=headers)
    captured = []
    h._write = captured.append
    h.do_GET()
    return captured[0]


@pytest.mark.parametrize("name", [
    "hh_state.json",          # живые куки сессии HH -> захват аккаунта
    "hh_token.json",          # OAuth-токен
    "chat_messages.json",     # переписка с рекрутёрами
    "talanto_contacts.json",  # телефоны и telegram рекрутёров: чужие ПДн
    "marks.json",
    "vacancies_raw.json",
    "reports/01_cities.csv",  # подкаталог
    "browser_profile/Default/Cookies",
])
def test_sensitive_files_answer_404_and_are_never_served(name):
    """Секреты из data/ наружу не уходят, и ответ — 404 (а не 403): он не должен
    подтверждать, что файл существует.

    Через `do_GET`, а не через приватный `_static_allowed()`: гард стоит В ЦЕПОЧКЕ
    `_serve_static` перед gzip-веткой, и проверка предиката напрямую оставила бы восемь
    «секретных» случаев зелёными при любой перестановке в цепочке (аудит 09.08.2026)."""
    assert _get(f"/{name}") == Resp(404, b"not found")


@pytest.mark.parametrize("name", [
    "feed.html", "feed.css", "feed.js", "feed-data.js", "feed-desc.js",
    "dashboard.html", "dashboard.css", "dashboard.js", "plotly-2.35.2.min.js",
])
def test_feed_and_dashboard_assets_are_served(name, tmp_path):
    """Всё, что подключают templates/feed.html.j2 и templates/dashboard.html.j2, доходит
    до клиента: 200 и СОДЕРЖИМОЕ файла (gzip-ветка, `Accept-Encoding: gzip`).

    Позитивная сторона белого списка тоже проверяется сквозняком: до 09.08.2026 её
    закрывал только `_static_allowed() is True`, то есть раздача не была проверена ни разу."""
    (tmp_path / name).write_text(f"/* {name} */", encoding="utf-8")
    r = _get(f"/{name}", directory=str(tmp_path), headers={"Accept-Encoding": "gzip"})
    assert r.status == 200
    assert gzip.decompress(r.body) == f"/* {name} */".encode()


@pytest.mark.parametrize(("path", "page"), [
    ("/", "feed.html"),
    ("/dashboard", "dashboard.html"),
    ("/dashboard/", "dashboard.html"),
    ("/dashboard?tab=1", "dashboard.html"),
])
def test_short_page_address_serves_the_page(path, page, tmp_path):
    """Короткие адреса страниц. Владелец набрал `/dashboard` и получил 404 (24.09.2026):
    дашборд отдавался только как `/dashboard.html`."""
    (tmp_path / page).write_text(f"<!-- {page} -->", encoding="utf-8")
    r = _get(path, directory=str(tmp_path), headers={"Accept-Encoding": "gzip"})
    assert (r.status, gzip.decompress(r.body)) == (200, f"<!-- {page} -->".encode())


# ─────────── страница поиска: опции портала из config.SOURCES (аудит dwh_demo F62) ───────────

@pytest.mark.parametrize("src", SOURCES)
def test_search_page_options_cover_every_configured_source(src):
    """`<select id="source">` знает ВСЕ источники из `config.SOURCES`, а не четыре руками.

    До 23.09.2026 список был захардкожен (hh/hirify/talanto/getmatch): himalayas/web3/
    arbeitnow/jobicy фильтровались API, но не UI — вакансии в выдаче есть, отобрать
    нельзя. Риск: пользователь ищет по четырём порталам, думая, что по всем.

    Параметризация по источнику, а не цикл внутри теста: упавший портал назван в отчёте,
    и видно, сломан один вход или все."""
    body = _bare_handler()._search_page().body.decode("utf-8")
    assert server._SOURCE_OPTIONS_MARK not in body        # маркер заменён, а не оставлен как есть
    assert f'<option value="{src}">' in body              # каждый портал отфильтровывается


def test_search_page_options_place_the_all_sources_default_first():
    # «Все источники» — первая опция выбора источника, с пустым значением (дефолт формы).
    # Отдельный тест: от него не зависит ни один конкретный портал, и в параметризации он
    # повторялся бы 16 раз.
    body = _bare_handler()._search_page().body.decode("utf-8")
    assert (body.index('<option value="">Все источники</option>')
            < body.index('<option value="hh">'))


def test_search_page_options_label_the_portal_by_its_site_domain():
    # Подпись берётся из config.PORTAL_SITES, а не из кода источника: hh -> hh.ru.
    body = _bare_handler()._search_page().body.decode("utf-8")
    assert '<option value="hh">hh.ru</option>' in body


def test_search_page_keeps_the_source_options_marker():
    # Маркер в самом файле обязан остаться: иначе серверная замена молча no-op, и select пуст.
    html = (server._SRC_DIR / "search.html").read_text(encoding="utf-8")
    assert server._SOURCE_OPTIONS_MARK in html


# ─────────────────────────── лимит тела POST ───────────────────────────

@pytest.mark.parametrize("path", ["/api/marks", "/api/apply", "/api/review", "/api/kanban"])
@pytest.mark.parametrize(("length", "expected"), [
    (str(server._MAX_BODY + 1), 413),
    ("not-a-number", 400),
    ("-1", 400),
])
def test_invalid_content_length_is_rejected_before_reading_body(path, length, expected):
    h = _bare_handler(path=path, command="POST", headers={"Content-Length": length})
    captured = []
    h._write = captured.append
    h.do_POST()
    assert captured[0].status == expected


def test_at_limit_marks_body_is_accepted():
    # Граница off-by-one: гейт это `>`, а не `>=` -> ровно _MAX_BODY должен проходить (204).
    # rfile отдаёт короткое тело b"{}" вместо целого мегабайта: проверяем, что гейт ПУСКАЕТ
    # запрос ровно на лимите, а не сам разбор — b"{}" стоит за любое валидное тело <= 1 МБ.
    h = _bare_handler(command="POST",
                      headers={"Content-Length": str(server._MAX_BODY)}, body=b"{}")
    assert h._marks_post().status == 204


@pytest.mark.parametrize("path", ["/api/review", "/api/kanban"])
@pytest.mark.parametrize("raw, message", [
    (b"[]", "expected object"),
    (b"\xff", "bad json"),
    (b"{", "bad json"),
])
def test_invalid_request_cannot_change_local_state(path, raw, message):
    h = _bare_handler(path=path, command="POST",
                      headers={"Content-Length": str(len(raw))}, body=raw)
    captured = []
    h._write = captured.append
    h.do_POST()
    assert (captured[0].status, json.loads(captured[0].body)) == (400, {"error": message})


@pytest.mark.parametrize("path", ["/api/review", "/api/kanban"])
def test_another_site_cannot_change_local_state(path):
    assert _post(path=path, headers={"Sec-Fetch-Site": "cross-site"}).status == 403


def test_non_object_marks_body_rejected_with_400():
    # Патч отметок — объект; массив/скаляр отвергается (не затираем marks.json мусором).
    h = _bare_handler(command="POST", headers={"Content-Length": "7"}, body=b"[1,2,3]")
    assert h._marks_post() == Resp(400, b"expected object")


def test_empty_marks_patch_is_a_noop_without_rewriting_the_file(monkeypatch):
    # Пустой патч — не «стереть всё» (старый контракт полной карты): marks.json не трогаем.
    seen = []
    monkeypatch.setattr(server.store, "apply_marks",
                        lambda updates, removed: seen.append((updates, removed)))
    h = _bare_handler(command="POST", headers={"Content-Length": "2"}, body=b"{}")
    assert h._marks_post() == Resp(204)
    assert seen == []


def test_marks_post_passes_changes_and_explicit_removals_to_the_store(monkeypatch):
    # R2-P1.7: тело — только изменения этой вкладки. Снятие приходит отдельным списком,
    # а не отсутствием ключа в полной карте: иначе не отличить «снял» от «ещё не видел».
    seen = []
    monkeypatch.setattr(server.store, "apply_marks",
                        lambda updates, removed: seen.append((updates, removed)))
    body = json.dumps({"set": {"2": "rejected"}, "remove": ["1"]}).encode("utf-8")
    h = _bare_handler(command="POST", headers={"Content-Length": str(len(body))}, body=body)
    assert h._marks_post() == Resp(204)
    assert seen == [({"2": "rejected"}, ["1"])]


@pytest.mark.parametrize("body", [
    b'{"set": []}',                 # set обязан быть объектом
    b'{"remove": "1"}',             # remove обязан быть списком
    b'{"remove": [1]}',             # id — строки
    b'{"set": {"1": "applied"}, "remove": ["1"]}',   # set и remove одной метки конфликтуют
    b'{"1": "applied"}',            # старый формат полной карты не принимаем молча
])
def test_malformed_marks_patch_rejected_with_400(body):
    h = _bare_handler(command="POST", headers={"Content-Length": str(len(body))}, body=body)
    assert h._marks_post() == Resp(400, b"bad marks patch")


def test_non_object_apply_body_rejected_with_400():
    # /api/apply ждёт объект; массив не должен доезжать до воркера как AttributeError -> 500.
    h = _bare_handler(command="POST", headers={"Content-Length": "7"}, body=b"[1,2,3]")
    assert h._apply_post().status == 400


def test_bad_json_marks_body_rejected_with_400():
    # Битый JSON тела -> 400 bad json, а не 500 из необёрнутого json.loads.
    h = _bare_handler(command="POST", headers={"Content-Length": "1"}, body=b"{")
    assert h._marks_post() == Resp(400, b"bad json")


# ─────────────────────────── gzip-кэш ───────────────────────────

def test_gzipped_caches_compressed_bytes(tmp_path):
    # Первый вызов сжимает и кладёт в кэш; повторный при том же mtime/size отдаёт ТОТ ЖЕ объект
    # (идентичность доказывает попадание в кэш — повторное сжатие вернуло бы новый bytes).
    f = tmp_path / "feed.js"
    f.write_text("console.log(1);" * 100, encoding="utf-8")
    st = f.stat()
    first = server._gzipped(f, st)
    assert gzip.decompress(first) == f.read_bytes()
    assert str(f) in server._GZIP_CACHE
    assert server._gzipped(f, st) is first          # кэш-хит -> без пере-сжатия


def test_gzipped_reinvalidates_when_file_changes(tmp_path):
    # Смена содержимого (иной size) инвалидирует кэш -> отдаётся заново сжатый, другой объект.
    f = tmp_path / "feed.js"
    f.write_text("a" * 50, encoding="utf-8")
    first = server._gzipped(f, f.stat())
    f.write_text("bb" * 500, encoding="utf-8")       # размер изменился -> ключ кэша не совпадёт
    second = server._gzipped(f, f.stat())
    assert second is not first
    assert gzip.decompress(second) == f.read_bytes()


def test_gzip_resp_compresses_and_sets_gzip_headers(tmp_path):
    # Клиент умеет gzip + текстовый суффикс + файл есть -> Resp(200) со сжатым телом и заголовками.
    f = tmp_path / "feed.js"
    f.write_text("x" * 200, encoding="utf-8")
    h = _bare_handler(path="/feed.js", headers={"Accept-Encoding": "gzip"},
                      directory=str(tmp_path))
    r = h._gzip_resp()
    assert r.status == 200
    assert r.headers["Content-Encoding"] == "gzip"
    assert gzip.decompress(r.body) == f.read_bytes()
    assert len(server._GZIP_CACHE) == 1              # прошли через кэширующий _gzipped


def test_gzip_declined_without_accept_encoding_returns_none(tmp_path):
    # Клиент не заявил gzip -> None (наверх пойдёт стрим stdlib, а не сжатый ответ).
    h = _bare_handler(path="/feed.js", headers={}, directory=str(tmp_path))
    assert h._gzip_resp() is None


@pytest.mark.parametrize("suffix", [".png", ".ico", ".woff2"])
def test_gzip_skipped_for_non_text_suffix(suffix, tmp_path):
    # Бинарь (уже сжат) не газипим: короткое замыкание по суффиксу -> None (файл даже не нужен).
    h = _bare_handler(path=f"/asset{suffix}", headers={"Accept-Encoding": "gzip"},
                      directory=str(tmp_path))
    assert h._gzip_resp() is None


def test_gzip_returns_304_when_client_etag_matches(tmp_path):
    # У клиента актуальная версия (If-None-Match == ETag) -> 304 с пустым телом, без пере-отдачи.
    f = tmp_path / "feed.js"
    f.write_text("y" * 50, encoding="utf-8")
    etag = server._etag(f.stat())
    h = _bare_handler(path="/feed.js", directory=str(tmp_path),
                      headers={"Accept-Encoding": "gzip", "If-None-Match": etag})
    r = h._gzip_resp()
    assert r.status == 304
    assert r.body == b""
    assert r.headers["ETag"] == etag


def test_gzip_missing_file_returns_none(tmp_path):
    # Текстовый суффикс, но файла нет -> None (упадёт в stdlib-404, а не пустой gzip-200).
    h = _bare_handler(path="/missing.js", headers={"Accept-Encoding": "gzip"},
                      directory=str(tmp_path))
    assert h._gzip_resp() is None


# ────── работодатель в теле POST /api/apply (инцидент 01.08.2026) ──────
# Работодатель фиксируется В МОМЕНТ КЛИКА: к дренажу очереди вакансия уходит из выдачи,
# и карточка-призрак ленты не находится ни поиском по компании, ни воронкой автоотказов.
# Поле необязательное — клиент, который его не шлёт, получает прежнее поведение.


class _WorkerSpy:
    """Заглушка тёплого воркера откликов: запоминает аргументы submit, браузер не поднимает."""

    def __init__(self, status):
        self.calls = []
        self._status = status

    def submit(self, vid, url, cover, name="", employer="", operation_id=""):
        self.calls.append((vid, url, cover, name, employer, operation_id))
        return {"status": self._status, "letter": False, "operation_id": operation_id}


def _apply(monkeypatch, body, status="applied"):
    """POST /api/apply с телом `body` -> (Resp, шпион воркера, аргументы store.enqueue)."""
    from hrwork.application.apply import worker as apply_worker
    worker = _WorkerSpy(status)
    enqueued = []

    def _enqueue(*args):
        enqueued.append(args)
        return 3                                  # позиция в очереди ожидания

    monkeypatch.setattr(apply_worker, "get_apply_worker", lambda: worker)
    monkeypatch.setattr(server.store, "enqueue", _enqueue)
    raw = json.dumps(body).encode("utf-8")
    h = _bare_handler(command="POST", headers={"Content-Length": str(len(raw))}, body=raw)
    return h._apply_post(), worker, enqueued


def test_apply_sends_the_employer_to_the_apply_worker(monkeypatch):
    _resp, worker, _q = _apply(monkeypatch, {"id": "77", "url": "https://hh.ru/vacancy/77",
                                             "cover": "письмо", "name": "Python Developer",
                                             "employer": "Acme"})
    assert worker.calls == [("77", "https://hh.ru/vacancy/77", "письмо",
                             "Python Developer", "Acme", "77")]


def test_apply_passes_the_client_operation_id_to_the_worker(monkeypatch):
    # P1.8: ключ операции приходит от клиента и переживает retry после таймаута.
    resp, worker, _q = _apply(monkeypatch, {"id": "77", "url": "u", "cover": "c",
                                            "name": "n", "operation_id": "op-42"})
    assert worker.calls == [("77", "u", "c", "n", "", "op-42")]
    assert json.loads(resp.body)["operation_id"] == "op-42"


def test_apply_without_operation_id_uses_the_vacancy_id_as_a_stable_key(monkeypatch):
    # Старая лента ключа не шлёт: id вакансии тоже запрещает второй клик после таймаута.
    _resp, worker, _q = _apply(monkeypatch, {"id": "77", "url": "u", "cover": "c", "name": "n"})
    assert worker.calls[0][5] == "77"


@pytest.mark.parametrize("status", ["unknown", "pending", "running"])
def test_incomplete_operation_status_is_not_turned_into_a_cron_queue(status, monkeypatch):
    # Исход не получен/клик уже начат: ставить вакансию в очередь крона значило бы
    # открыть второй путь к тому же отклику (P1.8).
    resp, _worker, enqueued = _apply(monkeypatch, {"id": "77", "url": "u", "cover": "c",
                                                   "name": "n", "operation_id": "op-42"},
                                     status=status)
    assert enqueued == []
    assert json.loads(resp.body) == {"status": status, "operation_id": "op-42",
                                     "letter": False}


# RFC-004 R12: вакансию уже взял другой аккаунт — ответ `taken` до браузера и до очереди ожидания.
def test_apply_refuses_a_vacancy_taken_by_another_account(monkeypatch):
    from hrwork.application.apply import taken
    monkeypatch.setattr(taken, "taken_by_others", lambda: {"77": "acc2"})
    resp, worker, enqueued = _apply(monkeypatch, {"id": "77", "url": "u", "cover": "c", "name": "n"},
                                    status="busy")
    assert json.loads(resp.body) == {"status": "taken", "operation_id": "77",
                                     "owner": "acc2", "letter": False}
    assert worker.calls == []
    assert enqueued == []


def test_apply_without_employer_sends_empty_string(monkeypatch):
    # Обратная совместимость: старая лента шлёт тело без ключа employer.
    _resp, worker, _q = _apply(monkeypatch, {"id": "77", "url": "u", "cover": "c", "name": "n"})
    assert worker.calls == [("77", "u", "c", "n", "", "77")]


def test_busy_apply_queues_the_employer_for_the_cron(monkeypatch):
    # Браузер занят кроном -> вакансия уходит в очередь ожидания, и работодатель обязан
    # уехать туда же: к моменту дренажа спросить его будет уже не у кого.
    resp, _worker, enqueued = _apply(monkeypatch, {"id": "77", "url": "u", "cover": "c",
                                                   "name": "n", "employer": "Acme"},
                                     status="busy")
    assert enqueued == [("77", "u", "n", "c", "Acme")]
    assert json.loads(resp.body) == {"status": "queued", "operation_id": "77",
                                     "position": 3, "letter": False}


@pytest.mark.parametrize("raw, expected", [
    ("\u041e\u041e\u041e\x07\u0420\u043e\u043c\u0430\u0448\u043a\u0430\n", "ООО Ромашка"),   # C0-символ ломает построчный разбор журнала
    ("\u202eAcme", "Acme"),                    # bidi-переворот показа названия в ленте
    ("  Acme  ", "Acme"),
    ("Ц" * 250, "Ц" * 200),                      # потолок: запись журнала остаётся короткой строкой
    ({"name": "Acme"}, ""),                      # чужие данные: не-строка -> пусто, без падения
    (None, ""),
])
def test_employer_from_request_body_is_sanitized(raw, expected, monkeypatch):
    _resp, worker, _q = _apply(monkeypatch, {"id": "77", "employer": raw})
    assert worker.calls[0][4] == expected


def test_replies_include_earlier_hr_message_but_not_bots_empty_or_our_own(monkeypatch):
    monkeypatch.setattr(server.crm, "chat_messages", lambda: {
        "123": {
            "main": {"messages": [{"text": "Наш отклик", "mine": True},
                                  {"text": "Принято", "bot": True}]},
            "acc2": {"messages": [{"text": "Контакт HR"}, {"text": "Спасибо", "mine": True}]},
        },
        "789": {"main": {"messages": [{"text": "  "}]}},
    })
    result = _get("/api/replies")
    assert (result.status, json.loads(result.body)) == (200, {"123": {"acc2": True}})


def test_chats_endpoint_keeps_contact_after_our_reply(monkeypatch):
    # инцидент 2026-07-22: последнее слово за нами -> kind=none -> чат выпадал из /api/chats
    # ЦЕЛИКОМ, и телефон рекрутёра исчезал из фильтра «С контактами». Контакт не протухает.
    import json as _json_mod

    from hrwork.presentation import server as srv
    # /api/chats — ПО АККАУНТАМ (RFC-004): {vid: {account: info}}
    monkeypatch.setattr(srv.crm, "chat_messages", lambda: {
        "1": {"main": {"messages": [
            {"text": "Звоните: +7 912 345-67-89", "mine": False, "ts": "t1"},
            {"text": "Спасибо, наберу", "mine": True, "ts": "t2"}]}},
        "2": {"main": {"messages": [
            {"text": "Добрый день!", "mine": False, "ts": "t1"},
            {"text": "Здравствуйте!", "mine": True, "ts": "t2"}]}},   # без контакта -> режется
    })
    h = _bare_handler(path=srv._API_CHATS)
    resp = h._chats_get()
    data = _json_mod.loads(resp.body)
    # Два раздельных утверждения с ТОЧНЫМ значением вместо цепочки `a and b`: подстрока
    # проходила и тогда, когда в contact уезжал весь текст сообщения («Звоните: …»),
    # а при падении цепочки не было видно, чата нет или контакт не тот (аудит 09.08.2026).
    assert set(data) == {"1"}                  # kind=none без контакта по-прежнему отсечён
    assert data["1"]["main"]["contact"] == "+7 912 345-67-89"
