"""ACL источника lever.co: маппинг борда в домен и обход реестра.

Сеть не трогается: проверяются форма ответа (голый массив), машинные метки Lever
(`workplaceType`, `salaryRange.interval`), миллисекундный `createdAt` и то, что
имя работодателя восстанавливается из слага борда.
"""
import asyncio

import pytest

from hrwork.domain.experience import Experience
from hrwork.domain.schedule import Schedule
from hrwork.infrastructure.sources import lever

pytestmark = pytest.mark.usefixtures("apply_defaults")


def _posting(**kw):
    base = {
        "id": "a1b2c3d4-lever",
        "text": "Senior Python Engineer",
        "categories": {
            "location": "Remote - Europe",
            "commitment": "Full-time",
            "team": "Platform",
            "department": "Engineering",
            "allLocations": ["Remote - Europe"],
        },
        "workplaceType": "remote",
        "createdAt": 1786469891368,
        "hostedUrl": "https://jobs.lever.co/zoox/a1b2c3d4-lever",
        "description": "<p>Python, FastAPI and PostgreSQL.</p>",
        "descriptionPlain": "Python, FastAPI and PostgreSQL.",
        "salaryRange": {
            "min": 120_000, "max": 180_000, "currency": "USD",
            "interval": "per-year-salary",
        },
    }
    return {**base, **kw}


def test_lever_maps_card_to_domain():
    r = lever._normalize(_posting(), org="zoox")
    v = r.vacancy

    assert v.id == "lever_a1b2c3d4-lever"
    assert v.name == "Senior Python Engineer"
    assert v.employer == "Zoox"
    assert v.city == "Remote - Europe"
    assert v.source == "lever"
    assert r.url == "https://jobs.lever.co/zoox/a1b2c3d4-lever"
    assert (v.schedule, v.experience) == (Schedule.REMOTE, Experience.BETWEEN_3_6)
    assert v.techs == ["Python", "FastAPI", "PostgreSQL"]


def test_lever_salary_interval_is_monthly_and_period_is_explicit():
    """120k-180k USD per-year -> 10k-15k в месяц; gross не выдумываем для зарубежной вилки."""
    s = lever._normalize(_posting(), org="zoox").vacancy.salary
    assert (s.frm, s.to, s.currency, s.gross) == (10_000, 15_000, "USD", False)


def test_lever_unknown_interval_drops_the_range():
    posting = _posting(salaryRange={
        "min": 100, "max": 200, "currency": "USD", "interval": "per-week-salary"})
    assert lever._normalize(posting, org="zoox").vacancy.salary is None


def test_lever_created_at_is_milliseconds_not_seconds():
    r = lever._normalize(_posting(), org="zoox")
    assert r.vacancy.created_at == "2026-08-11T17:38:11.368000+00:00"
    assert r.sig == "2026-08-11T17:38:11.368000+00:00"


def test_lever_card_without_id_is_skipped():
    assert lever._normalize(_posting(id=None), org="zoox") is None


def test_lever_collect_normalizes_alive_boards(monkeypatch):
    captured = {}

    async def fake_collect(boards, url_for, extract, *, source, max_time):
        captured.update({"boards": boards, "source": source, "max_time": max_time})
        return {"zoox": [_posting()]}

    monkeypatch.setattr(lever, "collect_boards", fake_collect)

    out = asyncio.run(lever.LeverSource().collect())

    assert [r.vacancy.id for r in out] == ["lever_a1b2c3d4-lever"]
    assert captured["source"] == "lever"
    assert captured["boards"] == lever.LEVER_BOARDS
    # P1.10: jobgether — 3916 карточек / ~47 МБ; на 120 с он не ответил, пропали
    # 1354 свежие вакансии. У Lever свой, более длинный потолок.
    assert captured["max_time"] == 180
