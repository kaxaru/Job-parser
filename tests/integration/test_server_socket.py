"""Живой HTTP-сервер ленты на localhost-сокете — интеграционный контракт.

Unit-тесты `tests/backend/presentation/test_server.py` строят `_Handler.__new__` и не
поднимают сокет. Здесь проверяется то, что видит браузер: реальный `ThreadingHTTPServer`,
Host-гард, белый список статики, gzip и POST `/api/marks` по настоящему HTTP.
"""
import gzip
import http.client
import json
import threading
from functools import partial
from http.server import ThreadingHTTPServer

import pytest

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

        def set_marks(self, full):
            self.saved = full

    fake = FakeStore()
    monkeypatch.setattr(server, "store", fake)

    status, _headers, body = _request(live_server, "GET", "/api/marks")
    assert (status, json.loads(body)) == (200, {"1": "applied"})

    payload = json.dumps({"2": "viewed"}).encode("utf-8")
    status, _headers, body = _request(
        live_server, "POST", "/api/marks", body=payload,
        headers={"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"})
    assert (status, body, fake.saved) == (204, b"", {"2": "viewed"})


def test_cross_origin_post_is_rejected_before_mutation(live_server, monkeypatch):
    class FakeStore:
        def __init__(self):
            self.saved = None

        def marks(self):
            return {}

        def set_marks(self, full):
            self.saved = full

    fake = FakeStore()
    monkeypatch.setattr(server, "store", fake)
    payload = b'{"1": "applied"}'
    status, _headers, _body = _request(
        live_server, "POST", "/api/marks", body=payload,
        headers={"Content-Type": "application/json",
                 "Origin": "http://evil.example",
                 "Sec-Fetch-Site": "cross-site"})
    assert (status, fake.saved) == (403, None)
