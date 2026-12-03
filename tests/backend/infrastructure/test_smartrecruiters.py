"""ACL источника smartrecruiters.com: список, пагинация и детали описания.

Сеть не трогается: `_fetch_page`/`_fetch_detail` подменяются на границе HTTP, а проверяются
собственные контракты адаптера — страницы идут по `totalFound`, сбой страницы не отдаёт
частичный список, сбой детали не теряет карточку.
"""
import asyncio

import pytest

from hrwork.domain.experience import Experience
from hrwork.domain.schedule import Schedule
from hrwork.infrastructure import storage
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
    r = smartrecruiters._normalize(_posting(), company="smartrecruiters", detail=_detail())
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
    r = smartrecruiters._normalize(_posting(), company="smartrecruiters", detail=_detail())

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
    async def fake_boards(boards, fetch, *, source):
        return {"acme": [_posting()]}

    async def fake_detail(company, posting_id):
        return None

    monkeypatch.setattr(smartrecruiters, "collect_boards_fetch", fake_boards)
    monkeypatch.setattr(smartrecruiters, "_fetch_detail", fake_detail)
    monkeypatch.setattr(storage, "load_desc_cache", lambda: {})

    out = asyncio.run(smartrecruiters.SmartRecruitersSource().collect())

    assert [r.vacancy.id for r in out] == ["smartrecruiters_744000158320111"]
    assert out[0].description_html == ""
    assert out[0].enriched is False


def test_detail_enrichment_respects_budget(monkeypatch):
    calls = []

    async def fake_boards(boards, fetch, *, source):
        return {"acme": [_posting(id=str(i)) for i in range(5)]}

    async def fake_detail(company, posting_id):
        calls.append(posting_id)
        return _detail()

    monkeypatch.setattr(smartrecruiters, "collect_boards_fetch", fake_boards)
    monkeypatch.setattr(smartrecruiters, "_fetch_detail", fake_detail)
    monkeypatch.setattr(storage, "load_desc_cache", lambda: {})
    monkeypatch.setattr(smartrecruiters, "SMARTRECRUITERS_ENRICH_MAX", 2)

    out = asyncio.run(smartrecruiters.SmartRecruitersSource().collect())

    assert calls == ["0", "1"]
    assert len(out) == 5
    assert [r.enriched for r in out] == [True, True, False, False, False]


def test_budget_is_shared_across_boards_by_freshness(monkeypatch):
    """Бюджет — на ВСЕ борды, а не первому по реестру: свежая карточка второго борда
    получает деталь раньше старой карточки первого (баг P2.12 — ServiceNow съедал лимит)."""
    calls = []

    async def fake_boards(boards, fetch, *, source):
        return {
            "first": [_posting(id="old", releasedDate="2026-01-01T00:00:00Z")],
            "second": [_posting(id="new", releasedDate="2026-10-01T00:00:00Z")],
        }

    async def fake_detail(company, posting_id):
        calls.append(posting_id)
        return _detail()

    monkeypatch.setattr(smartrecruiters, "collect_boards_fetch", fake_boards)
    monkeypatch.setattr(smartrecruiters, "_fetch_detail", fake_detail)
    monkeypatch.setattr(storage, "load_desc_cache", lambda: {})
    monkeypatch.setattr(smartrecruiters, "SMARTRECRUITERS_ENRICH_MAX", 1)

    out = asyncio.run(smartrecruiters.SmartRecruitersSource().collect())

    assert calls == ["new"]
    assert [(r.vacancy.id, r.enriched) for r in out] == [
        ("smartrecruiters_new", True), ("smartrecruiters_old", False)]


def test_hard_non_it_card_is_not_fetched(monkeypatch):
    """Заведомо не-IT тайтл не тратит деталь (она дорогая), но карточка не теряется из
    собранного списка — её отсеивает `it_only`, как и раньше."""
    calls = []

    async def fake_boards(boards, fetch, *, source):
        return {"acme": [_posting(id="1"), _posting(id="2", name="Бухгалтер")]}

    async def fake_detail(company, posting_id):
        calls.append(posting_id)
        return _detail()

    monkeypatch.setattr(smartrecruiters, "collect_boards_fetch", fake_boards)
    monkeypatch.setattr(smartrecruiters, "_fetch_detail", fake_detail)
    monkeypatch.setattr(storage, "load_desc_cache", lambda: {})

    out = asyncio.run(smartrecruiters.SmartRecruitersSource().collect())

    assert calls == ["1"]
    assert [r.vacancy.id for r in out] == ["smartrecruiters_1"]


def test_time_budget_stops_the_detail_phase_without_losing_cards(monkeypatch):
    calls = []

    async def fake_boards(boards, fetch, *, source):
        return {"acme": [_posting(id=str(i)) for i in range(3)]}

    async def fake_detail(company, posting_id):
        calls.append(posting_id)
        return _detail()

    monkeypatch.setattr(smartrecruiters, "collect_boards_fetch", fake_boards)
    monkeypatch.setattr(smartrecruiters, "_fetch_detail", fake_detail)
    monkeypatch.setattr(storage, "load_desc_cache", lambda: {})
    monkeypatch.setattr(smartrecruiters, "SMARTRECRUITERS_ENRICH_SECONDS", 0)

    out = asyncio.run(smartrecruiters.SmartRecruitersSource().collect())

    assert calls == []                       # потолок не пускает запросы вовсе
    assert len(out) == 3                     # карточки остаются в выдаче
    assert [r.enriched for r in out] == [False, False, False]


def test_second_run_continues_instead_of_re_requesting_enriched_cards(monkeypatch):
    """Два прогона с бюджетом 2: день 1 обогащает первые две карточки, день 2 — следующие
    две. Раньше `_attach_details` каждый прогон заново тянул один и тот же хвост, и
    остальные карточки не обогащались никогда."""
    calls: list[str] = []

    async def fake_boards(boards, fetch, *, source):
        return {"acme": [_posting(id=str(i)) for i in range(4)]}

    async def fake_detail(company, posting_id):
        calls.append(posting_id)
        return _detail(jobAd={"sections": {
            "jobDescription": {"text": f"<p>full {posting_id}</p>"}}})

    monkeypatch.setattr(smartrecruiters, "collect_boards_fetch", fake_boards)
    monkeypatch.setattr(smartrecruiters, "_fetch_detail", fake_detail)
    monkeypatch.setattr(smartrecruiters, "SMARTRECRUITERS_ENRICH_MAX", 2)
    monkeypatch.setattr(storage, "load_desc_cache", lambda: {})

    day1 = asyncio.run(smartrecruiters.SmartRecruitersSource().collect())

    assert calls == ["0", "1"]
    assert [r.enriched for r in day1] == [True, True, False, False]

    # День 2 читает день 1 из общего кеша описаний — ровно так его видит repository.
    cache = {r.vacancy.id: {"sig": r.sig, "description_html": r.description_html,
                            "requirement": r.requirement, "at": r.enriched_at}
             for r in day1 if r.enriched}
    calls.clear()
    monkeypatch.setattr(storage, "load_desc_cache", lambda: dict(cache))

    day2 = asyncio.run(smartrecruiters.SmartRecruitersSource().collect())

    assert calls == ["2", "3"]                       # скачанные вчера не перезапрашиваются
    by_id = {r.vacancy.id: r for r in day2}
    assert by_id["smartrecruiters_0"].description_html == "<p>full 0</p>"   # из кеша
    assert by_id["smartrecruiters_1"].description_html == "<p>full 1</p>"
    assert by_id["smartrecruiters_2"].description_html == "<p>full 2</p>"   # дозагружено
    assert [r.enriched for r in day2] == [True, True, True, True]


def test_collect_normalizes_alive_boards(monkeypatch):
    captured = {}

    async def fake_boards(boards, fetch, *, source):
        captured.update({"boards": boards, "source": source})
        return {"smartrecruiters": [_posting()]}

    async def fake_detail(company, posting_id):
        return _detail()

    monkeypatch.setattr(smartrecruiters, "collect_boards_fetch", fake_boards)
    monkeypatch.setattr(smartrecruiters, "_fetch_detail", fake_detail)
    monkeypatch.setattr(storage, "load_desc_cache", lambda: {})

    out = asyncio.run(smartrecruiters.SmartRecruitersSource().collect())

    assert [r.vacancy.id for r in out] == ["smartrecruiters_744000158320111"]
    assert out[0].enriched is True
    assert captured["source"] == "smartrecruiters"
    assert captured["boards"] == smartrecruiters.SMARTRECRUITERS_BOARDS
