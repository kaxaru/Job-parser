"""Живой HTTP-сервер ленты на localhost-сокете — интеграционный контракт.

Unit-тесты `tests/backend/presentation/test_server.py` строят `_Handler.__new__` и не
поднимают сокет. Здесь проверяется то, что видит браузер: реальный `ThreadingHTTPServer`,
Host-гард, белый список статики, gzip и POST `/api/marks` по настоящему HTTP.
"""
import gzip
import http.client
import json
import threading
from dataclasses import replace
from functools import partial
from http.server import ThreadingHTTPServer

import pytest

from hrwork.application import kanban, vacancy_history
from hrwork.application.apply import taken
from hrwork.domain.parsing import build_vacancy
from hrwork.domain.schedule import Schedule
from hrwork.infrastructure.storage import files, followup, run_status
from hrwork.presentation import server

pytestmark = pytest.mark.integration


@pytest.fixture
def live_server(tmp_path):
    (tmp_path / "feed.html").write_text("<h1>feed</h1>", encoding="utf-8")
    (tmp_path / "hh_state.json").write_text("SECRET-COOKIES", encoding="utf-8")
    handler = partial(server._Handler, directory=str(tmp_path))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02},
                              daemon=True)
    thread.start()
    try:
        yield int(httpd.server_address[1])
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _request(port: int, method: str, path: str, *,
             body: bytes | None = None,
             headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        sent = {"Host": "127.0.0.1", **(headers or {})}
        if body is not None:
            sent["Content-Length"] = str(len(body))
        for key, value in sent.items():
            conn.putheader(key, value)
        conn.endheaders(body)
        resp = conn.getresponse()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
    finally:
        conn.close()


def test_root_serves_allowed_feed_over_a_real_socket(live_server):
    status, headers, body = _request(live_server, "GET", "/")
    assert (status, body) == (200, b"<h1>feed</h1>")
    assert headers["content-type"].startswith("text/html")


def test_history_distinguishes_real_descriptions_from_enrichment(live_server, monkeypatch, tmp_path):
    monkeypatch.setattr(taken, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(run_status, "COLLECT_RUN_FILE", tmp_path / "collect_run.json")
    monkeypatch.setattr(files, "META_FILE", tmp_path / "cache_meta.json")
    run_status.save_collect_run(
        {"status": "ok", "saved": True, "finished_at": "2026-12-16T08:00:00+03:00",
         "sources": {"hh": {"total": 4, "enriched": 4, "secret": "private"}}},
        description={"total": 4, "described": 1, "by_source": {"hh": {"total": 4, "described": 1}}},
    )
    status, headers, body = _request(live_server, "GET", "/api/health/history")
    result = json.loads(body)
    assert (status, headers["cache-control"], result["description"]["ratio"]) == (200, "no-store", 0.25)
    assert b"private" not in body
    assert _request(live_server, "GET", "/collect_history.json")[0] == 404


def test_review_queue_is_profile_scoped_and_not_static(live_server, monkeypatch, tmp_path):
    monkeypatch.setattr(taken, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(followup, "FORM_CACHE_FILE", tmp_path / "forms_cache.json")
    folder = tmp_path / "accounts" / "other"
    folder.mkdir(parents=True)
    (folder / "account.json").write_text('{"label":"Second"}', encoding="utf-8")
    (folder / "apply_attempts.json").write_text(
        '{"123":{"ts":"2026-12-16T12:00:00+03:00","secret":"private"}}', encoding="utf-8")
    (tmp_path / "applied_log.jsonl").write_text('{"id":"123"}\n', encoding="utf-8")
    status, headers, body = _request(live_server, "GET", "/api/review")
    assert (status, headers["cache-control"]) == (200, "no-store")
    assert [(i["account"], i["id"], i["reason"]) for i in json.loads(body)["items"]] == [
        ("other", "123", "unconfirmed")]
    assert b"private" not in body
    assert _request(live_server, "GET", "/accounts/other/apply_attempts.json")[0] == 404


@pytest.mark.parametrize("query", ["", "?id=", "?id=%20", "?id=1&id=2", "?id=" + "a" * 1025])
def test_history_needs_one_vacancy_id(live_server, query):
    status, _, body = _request(live_server, "GET", "/api/history" + query)
    assert (status, json.loads(body)) == (400, {"error": "expected one vacancy id"})


def test_history_returns_observations_even_after_vacancy_left_the_feed(live_server, tmp_path, monkeypatch):
    monkeypatch.setattr(vacancy_history, "HISTORY_FILE", tmp_path / "vacancy_history.json")
    vacancy = build_vacancy(
        vid="arbeitnow_a+b", name="Python Developer", city="", city_id="", salary=None,
        experience=None, schedule=Schedule.REMOTE, detect_text="Python", employer="Acme",
        created_at=None, published_at=None, responses=None, source="arbeitnow",
    )
    vacancy_history.record_run([vacancy], at="2026-12-15T12:00:00+00:00",
                               absent_evidence_sources=["arbeitnow"])
    vacancy_history.record_run([replace(vacancy, id="arbeitnow_other")], at="2026-12-16T12:00:00+00:00",
                               absent_evidence_sources=["arbeitnow"])
    status, headers, body = _request(live_server, "GET", "/api/history?id=arbeitnow_a%2Bb")
    result = json.loads(body)
    assert (status, headers["cache-control"], result["id"], result["last_seen"]) == (
        200, "no-store", "arbeitnow_a+b", "2026-12-15T12:00:00+00:00")
    assert result["events"] == [{"at": "2026-12-16T12:00:00+00:00", "kind": "gone"}]
    assert _request(live_server, "GET", "/vacancy_history.json")[0] == 404


def test_kanban_rejects_stale_edits_and_keeps_contacts_out_of_static_files(live_server, tmp_path, monkeypatch):
    monkeypatch.setattr(kanban, "KANBAN_FILE", tmp_path / "kanban.json")

    def post(payload):
        status, _, body = _request(live_server, "POST", "/api/kanban", body=json.dumps(payload).encode())
        return status, json.loads(body)

    status, saved = post({"action": "add", "vacancy": {
        "id": "123", "name": "Backend", "employer": "Acme",
        "url": "https://hh.ru/vacancy/123", "source": "hh"}})
    assert (status, saved["card"]["stage"]) == (200, "saved")
    edit = {"action": "update", "id": "123", "rev": saved["card"]["rev"]}
    assert post({**edit, "patch": {"stage": "interview", "contacts": "private@example.org"}})[0] == 200
    assert post({**edit, "patch": {"stage": "rejected"}})[0] == 409
    status, headers, body = _request(live_server, "GET", "/api/kanban")
    assert (status, headers["cache-control"]) == (200, "no-store")
    assert [(c["id"], c["stage"], c["contacts"]) for c in json.loads(body)["cards"]] == [
        ("123", "interview", "private@example.org")]
    assert _request(live_server, "GET", "/kanban.json")[0] == 404


def test_disallowed_file_is_404_even_when_it_exists(live_server):
    """В data/ могут лежать куки; белый список обязан резать их на уровне сокета."""
    status, _headers, body = _request(live_server, "GET", "/hh_state.json")
    assert status == 404
    assert b"SECRET-COOKIES" not in body


def test_foreign_host_is_rejected_before_any_handler(live_server):
    status, _headers, _body = _request(
        live_server, "GET", "/", headers={"Host": "evil.example"})
    assert status == 421


def test_static_text_is_gzipped_for_browser(live_server):
    status, headers, body = _request(
        live_server, "GET", "/feed.html", headers={"Accept-Encoding": "gzip"})
    assert (status, headers["content-encoding"]) == (200, "gzip")
    assert gzip.decompress(body) == b"<h1>feed</h1>"


def test_marks_get_and_post_roundtrip_through_real_http(live_server, monkeypatch):
    class FakeStore:
        def __init__(self):
            self.saved = None

        def marks(self):
            return {"1": "applied"}

        def apply_marks(self, updates, removed):
            self.saved = (updates, removed)

    fake = FakeStore()
    monkeypatch.setattr(server, "store", fake)

    status, _headers, body = _request(live_server, "GET", "/api/marks")
    assert (status, json.loads(body)) == (200, {"1": "applied"})

    payload = json.dumps({"set": {"2": "rejected"}, "remove": ["1"]}).encode("utf-8")
    status, _headers, body = _request(
        live_server, "POST", "/api/marks", body=payload,
        headers={"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"})
    assert (status, body, fake.saved) == (
        204, b"", ({"2": "rejected"}, ["1"]))


def test_cross_origin_post_is_rejected_before_mutation(live_server, monkeypatch):
    class FakeStore:
        def __init__(self):
            self.saved = None

        def marks(self):
            return {}

        def apply_marks(self, updates, removed):
            self.saved = (updates, removed)

    fake = FakeStore()
    monkeypatch.setattr(server, "store", fake)
    payload = b'{"set": {"1": "applied"}}'
    status, _headers, _body = _request(
        live_server, "POST", "/api/marks", body=payload,
        headers={"Content-Type": "application/json",
                 "Origin": "http://evil.example",
                 "Sec-Fetch-Site": "cross-site"})
    assert (status, fake.saved) == (403, None)


def test_two_tabs_patches_merge_through_real_http(live_server, monkeypatch, tmp_path):
    """R2-P1.7 на живом сокете и настоящем хранилище: у каждой вкладки своя старая карта,
    но на сервер уходит только её изменение — отказы обеих и метка крона переживают reload."""
    from hrwork.application.apply.runtime.store import ApplicationStore
    from hrwork.infrastructure.storage import marks

    monkeypatch.setattr(marks, "MARKS_FILE", tmp_path / "marks.json")
    monkeypatch.setattr(server, "store", ApplicationStore())
    headers = {"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"}

    ApplicationStore().merge_marks({"90": "applied"})   # крон отметил отклик после загрузки вкладок
    status, _headers, body = _request(
        live_server, "POST", "/api/marks",
        body=b'{"set": {"1": "rejected"}}', headers=headers)         # вкладка A
    assert (status, body) == (204, b"")
    status, _headers, body = _request(
        live_server, "POST", "/api/marks",
        body=b'{"set": {"2": "rejected"}}', headers=headers)         # вкладка B
    assert (status, body) == (204, b"")

    status, _headers, body = _request(live_server, "GET", "/api/marks")
    assert (status, json.loads(body)) == (200, {
        "90": "applied", "1": "rejected", "2": "rejected"})
