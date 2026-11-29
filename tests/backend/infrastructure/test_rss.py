"""Общий разбор RSS: конверт `<rss><item>` и RFC 822 дата.

Оба нужны двум источникам (weworkremotely, djinni), поэтому живут в одном месте.
Проверяются ровно те свойства, на которых эти адаптеры держатся: namespace-теги
отдаются по локальному имени, а не-RSS тело (HTML/редирект) — это `None`, а не пустая
выдача.
"""
import pytest

from hrwork.infrastructure.sources.rss import item_sig, item_slug, item_url, parse_items
from hrwork.infrastructure.sources.text import rfc822_to_iso


def test_parse_items_reads_rss_fields_and_strips_namespace():
    raw = b"""<?xml version="1.0"?>
    <rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">
      <channel><item>
        <title>Acme: Python Engineer</title>
        <link>https://example.test/jobs/1</link>
        <media:content>logo</media:content>
        <category>Back-End Programming</category>
      </item></channel>
    </rss>"""
    assert parse_items(raw) == [{
        "title": "Acme: Python Engineer",
        "link": "https://example.test/jobs/1",
        "content": "logo",
        "category": "Back-End Programming",
    }]


def test_parse_items_reads_default_namespaced_rss():
    raw = b"""<?xml version="1.0"?>
    <rss version="2.0" xmlns="http://purl.org/rss/1.0/">
      <channel><item><title>Acme: Python Engineer</title></item></channel>
    </rss>"""
    assert parse_items(raw) == [{"title": "Acme: Python Engineer"}]


def test_parse_items_returns_none_for_non_rss_body():
    assert parse_items(b"<html><body>Just a moment...</body></html>") is None


def test_parse_items_returns_none_for_broken_xml():
    assert parse_items(b"<rss><channel><item>") is None


@pytest.mark.parametrize("guid, link, expected", [
    ("https://weworkremotely.com/remote-jobs/acme-python", "", "acme-python"),
    ("https://djinni.co/jobs/860283-devops/", "", "860283-devops"),
    ("", "https://example.test/jobs/42", "42"),
    ("https://djinni.co/jobs/860283-devops/?utm_source=rss", "", "860283-devops"),
    ("https://example.test/jobs/42#apply", "", "42"),
    ("", "", ""),
])
def test_item_slug_uses_the_last_url_segment(guid, link, expected):
    assert item_slug({"guid": guid, "link": link}) == expected


def test_item_sig_prefers_publication_date():
    assert item_sig({"pubDate": "Sun, 29 Nov 2026 14:20:51 +0000",
                     "guid": "https://example.test/jobs/42"}) == \
        "Sun, 29 Nov 2026 14:20:51 +0000"


def test_item_url_falls_back_to_guid():
    assert item_url({"link": "", "guid": "https://example.test/jobs/42"}) == \
        "https://example.test/jobs/42"


@pytest.mark.parametrize("raw, expected", [
    ("Sun, 29 Nov 2026 14:20:51 +0000", "2026-11-29T14:20:51+00:00"),
    ("Sun, 29 Nov 2026 16:25:35 +0200", "2026-11-29T14:25:35+00:00"),
    ("Sun, 29 Nov 2026 14:20:51", "2026-11-29T14:20:51+00:00"),   # наивная метка -> UTC
    ("не дата", None),
    ("", None),
])
def test_rfc822_to_iso(raw, expected):
    assert rfc822_to_iso(raw) == expected
