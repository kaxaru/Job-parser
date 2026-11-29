"""ACL источника smartrecruiters.com: список, пагинация и детали описания.

Сеть не трогается: `_fetch_page`/`_fetch_detail` подменяются на границе HTTP, а проверяются
собственные контракты адаптера — страницы идут по `totalFound`, сбой страницы не отдаёт
частичный список, сбой детали не теряет карточку.
"""
import asyncio

import pytest

from hrwork.domain.experience import Experience
from hrwork.domain.schedule import Schedule
from hrwork.infrastructure.sources import smartrecruiters

pytestmark = pytest.mark.usefixtures("apply_defaults")


def _posting(**kw):
    base = {
        "id": "744000158320111",
        "name": "Senior Python Engineer",
        "company": {"identifier": "smartrecruiters", "name": "SmartRecruiters Inc"},
        "releasedDate": "2026-10-28T15:14:43.941Z",
        "location": {
            "city": "Poland", "region": "Remote", "country": "pl",
            "remote": True, "hybrid": False, "fullLocation": "Poland, Remote, Poland",
        },
        "department": {"id": "5408693", "label": "Engineering"},
        "function": {"id": "it", "label": "Information Technology"},
        "industry": {"id": "computer_software", "label": "Computer Software"},
        "experienceLevel": {"id": "mid_senior_level", "label": "Mid-Senior Level"},
    }
    return {**base, **kw}


def _detail(**kw):
    base = {
        "jobAd": {"sections": {
            "companyDescription": {
                "title": "Company Description",
                "text": "<p>Company blurb that must not become the card snippet.</p>",
            },
            "jobDescription": {"title": "Job Description", "text": "<p>Python and FastAPI.</p>"},
            "qualifications": {"title": "Qualifications", "text": "<ul><li>PostgreSQL</li></ul>"},
            "additionalInformation": {"title": "Additional Information", "text": "<p>Remote.</p>"},
        }},
    }
    return {**base, **kw}


def test_smartrecruiters_maps_list_and_detail_to_domain():
    it = {**_posting(), smartrecruiters._DETAIL_KEY: _detail()}
    r = smartrecruiters._normalize(it, company="smartrecruiters")
    v = r.vacancy

    assert v.id == "smartrecruiters_744000158320111"
    assert v.name == "Senior Python Engineer"
    assert v.employer == "SmartRecruiters Inc"
    assert v.city == "Poland, Remote, Poland"
    assert v.source == "smartrecruiters"
    assert (v.schedule, v.experience) == (Schedule.REMOTE, Experience.BETWEEN_1_3)
    assert v.salary is None
    assert r.url == "https://jobs.smartrecruiters.com/smartrecruiters/744000158320111"
    assert v.techs == ["Python", "FastAPI", "PostgreSQL"]


def test_smartrecruiters_description_skips_company_blurb():
    it = {**_posting(), smartrecruiters._DETAIL_KEY: _detail()}
    r = smartrecruiters._normalize(it, company="smartrecruiters")

    assert "Company blurb" not in r.description_html
    assert "Python and FastAPI" in r.description_html
    assert "PostgreSQL" in r.requirement


def test_smartrecruiters_card_without_detail_stays_valid():
    it = _posting()
    r = smartrecruiters._normalize(it, company="smartrecruiters")

    assert r.description_html == ""
    assert r.enriched is False
    assert r.vacancy.schedule is Schedule.REMOTE


def test_smartrecruiters_released_date_is_iso_utc():
    r = smartrecruiters._normalize(_posting(), company="smartrecruiters")
    assert r.vacancy.created_at == "2026-10-28T15:14:43.941000+00:00"
    assert r.sig == "2026-10-28T15:14:43.941000+00:00"


def test_collect_board_walks_every_page(monkeypatch):
    calls = []
    first = tuple({"id": str(i)} for i in range(100))
    second = ({"id": "100"},)

    async def fake_page(company, offset):
        calls.append((company, offset))
        return {
            0: smartrecruiters.Page(postings=first, total=101),
            100: smartrecruiters.Page(postings=second, total=101),
        }[offset]

    monkeypatch.setattr(smartrecruiters, "_fetch_page", fake_page)

    out = asyncio.run(smartrecruiters._collect_board("acme"))

    assert calls == [("acme", 0), ("acme", 100)]
    assert [it["id"] for it in out] == [str(i) for i in range(101)]


def test_failed_page_drops_the_whole_board_instead_of_partial(monkeypatch):
    async def fake_page(company, offset):
        if offset == 0:
            return smartrecruiters.Page(
                postings=tuple({"id": str(i)} for i in range(100)), total=150)
        return None

    monkeypatch.setattr(smartrecruiters, "_fetch_page", fake_page)

    assert asyncio.run(smartrecruiters._collect_board("acme")) is None


def test_detail_failure_keeps_the_card(monkeypatch):
    async def fake_detail(company, posting_id):
        return None

    monkeypatch.setattr(smartrecruiters, "_fetch_detail", fake_detail)

    out = asyncio.run(smartrecruiters._attach_details("acme", [_posting()]))

    assert smartrecruiters._DETAIL_KEY not in out[0]
    assert out[0]["id"] == "744000158320111"


def test_detail_enrichment_respects_budget(monkeypatch):
    calls = []

    async def fake_detail(company, posting_id):
        calls.append(posting_id)
        return _detail()

    monkeypatch.setattr(smartrecruiters, "_fetch_detail", fake_detail)
    postings = [_posting(id=str(i)) for i in range(5)]

    out = asyncio.run(smartrecruiters._attach_details("acme", postings, limit=2))

    assert calls == ["0", "1"]
    assert len(out) == 5
    assert smartrecruiters._DETAIL_KEY in out[0]
    assert smartrecruiters._DETAIL_KEY not in out[2]


def test_collect_normalizes_alive_boards(monkeypatch):
    captured = {}

    async def fake_boards(boards, fetch, *, source):
        captured.update({"boards": boards, "source": source})
        return {"smartrecruiters": [_posting()]}

    async def fake_details(company, postings, *, limit=None):
        return [{**it, smartrecruiters._DETAIL_KEY: _detail()} for it in postings]

    monkeypatch.setattr(smartrecruiters, "collect_boards_fetch", fake_boards)
    monkeypatch.setattr(smartrecruiters, "_attach_details", fake_details)

    out = asyncio.run(smartrecruiters.SmartRecruitersSource().collect())

    assert [r.vacancy.id for r in out] == ["smartrecruiters_744000158320111"]
    assert captured["source"] == "smartrecruiters"
    assert captured["boards"] == smartrecruiters.SMARTRECRUITERS_BOARDS
