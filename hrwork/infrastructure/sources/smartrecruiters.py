"""Источник smartrecruiters.com — job-борды работодателей с пагинацией.

SmartRecruiters — четвёртый ATS в реестре, но не такой, как Greenhouse/Ashby/Lever: у
борда одной компании есть `totalFound`, `limit` и `offset`, то есть выдача листается
страницами. Поэтому обход реестра идёт через `ats.py::collect_boards_fetch`, а страницы
внутри борда — здесь.

Две фазы:
  1. список (`/v1/companies/{company}/postings?limit=100&offset=N`) — лёгкие карточки;
  2. деталь (`.../postings/{id}`) — только она содержит `jobAd.sections` с описанием.
Деталь нужна каждой вакансии, но её сбой не теряет карточку: в запись попадёт пустое
описание, а источник продолжит работу. Это graceful degradation на чужой ошибке, а не
молчаливая потеря списка.

Портал НЕ отдаёт структурную вилку: `salary=None`, как у Greenhouse. Грейд приходит
полем `experienceLevel` (лейбл вроде `Mid-Senior Level`), поэтому семантику решает
доменный `Experience.from_grades`, а `Experience.from_title` — только фолбэк.

Автоотклик неприменим: заявка уходит в форму на борде работодателя.
"""
import asyncio
from dataclasses import dataclass
from functools import partial
from time import monotonic
from typing import Any
from urllib.parse import quote

from hrwork.config import (
    ATS_MAX_TIME,
    SMARTRECRUITERS_BOARDS,
    SMARTRECRUITERS_DETAIL_BATCH,
    SMARTRECRUITERS_DETAIL_CONCURRENCY,
    SMARTRECRUITERS_DETAIL_MAX_TIME,
    SMARTRECRUITERS_ENRICH_MAX,
    SMARTRECRUITERS_ENRICH_SECONDS,
    SMARTRECRUITERS_MAX_PAGES,
    SMARTRECRUITERS_PAGE_SIZE,
    log,
)
from hrwork.domain.experience import Experience
from hrwork.domain.models import REMOTE_CITY
from hrwork.domain.parsing import build_vacancy
from hrwork.domain.schedule import Schedule
from hrwork.infrastructure.net.http import RETRY_STANDARD, fetch_json_retry
from hrwork.infrastructure.storage import VacancyRecord

from .ats import collect_boards_fetch, pretty_company
from .base import Source, it_only, normalize_each, register_source
from .hh import BROWSER_UA
from .text import SNIPPET_MAX, iso_to_iso, strip_html

SOURCE = "smartrecruiters"
SITE = "https://jobs.smartrecruiters.com"
API = "https://api.smartrecruiters.com/v1/companies"

#: Ключ, под которым деталь едет рядом с элементом списка до ACL. Внешняя схема остаётся
#: в `_normalize`; отдельное имя не даёт перепутать её с полем самого портала.
_DETAIL_KEY = "_detail"

#: Секции `jobAd.sections`, из которых собирается описание. `companyDescription` сюда НЕ
#: входит: это общий рассказ о работодателе, и в `requirement` он дал бы одинаковую подпись
#: у всех вакансий компании (та же проблема, что у Greenhouse с `content-intro`). Порядок
#: фиксирован, потому что JSON-объект порядок не гарантирует.
_DETAIL_SECTIONS: tuple[str, ...] = (
    "jobDescription",
    "qualifications",
    "additionalInformation",
)


@dataclass(frozen=True)
class Page:
    """Одна страница списка: карточки + заявленный порталом общий размер выдачи."""

    postings: tuple[dict[str, Any], ...]
    total: int


def _page_url(company: str, offset: int) -> str:
    return (f"{API}/{quote(company, safe='')}/postings"
            f"?limit={SMARTRECRUITERS_PAGE_SIZE}&offset={offset}")


def _detail_url(company: str, posting_id: str) -> str:
    return f"{API}/{quote(company, safe='')}/postings/{quote(posting_id, safe='')}"


def _page(payload: Any) -> Page:
    """Ответ списка -> `Page`. Не наша схема -> TypeError (ретрай не поможет)."""
    if not isinstance(payload, dict):
        raise TypeError("ответ списка SmartRecruiters не является объектом")
    content = payload.get("content")
    total = payload.get("totalFound")
    if not isinstance(content, list):
        raise TypeError("в ответе SmartRecruiters нет списка content")
    if isinstance(total, bool) or not isinstance(total, int) or total < 0:
        raise TypeError("в ответе SmartRecruiters нет неотрицательного totalFound")
    if not all(isinstance(item, dict) for item in content):
        raise TypeError("элемент content SmartRecruiters не является объектом")
    return Page(postings=tuple(content), total=total)


def _detail(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise TypeError("деталь SmartRecruiters не является объектом")
    return payload


async def _fetch_page(company: str, offset: int) -> Page | None:
    """Одна страница списка; None — транспорт/схема/битый JSON после ретраев."""
    headers = {"User-Agent": BROWSER_UA, "Accept": "application/json"}
    try:
        page = await fetch_json_retry(
            _page_url(company, offset), headers=headers, policy=RETRY_STANDARD,
            parse=_page, max_time=ATS_MAX_TIME,
            log_context=f"{SOURCE} board={company} offset={offset}",
        )
    except (AttributeError, TypeError) as e:
        log.debug("{} board={} offset={}: {}", SOURCE, company, offset, e)
        return None
    return page if isinstance(page, Page) else None


async def _fetch_detail(company: str, posting_id: str) -> dict[str, Any] | None:
    """Деталь карточки; None — её не отдали, карточка останется без описания."""
    headers = {"User-Agent": BROWSER_UA, "Accept": "application/json"}
    try:
        detail = await fetch_json_retry(
            _detail_url(company, posting_id), headers=headers, policy=RETRY_STANDARD,
            parse=_detail, max_time=SMARTRECRUITERS_DETAIL_MAX_TIME,
            log_context=f"{SOURCE} board={company} posting={posting_id}",
        )
    except (AttributeError, TypeError) as e:
        log.debug("{} board={} posting={}: {}", SOURCE, company, posting_id, e)
        return None
    return detail if isinstance(detail, dict) else None


async def _collect_board(company: str) -> list[dict[str, Any]] | None:
    """Весь борд одной компании. None — борд неполный/не отдался, а НЕ «сколько успели».

    Неполный список нельзя возвращать частично: санити-гейт увидит просадку источника и
    всё равно не перезапишет кеш, но лучше сказать это явно на уровне борда. Один сбойный
    лист вакансий не обнуляет остальные компании: `collect_boards_fetch` считает его
    мёртвым, а не роняет источник.
    """
    first = await _fetch_page(company, 0)
    if first is None:
        return None
    if first.total and not first.postings:
        log.warning("{}: борд {} заявил {} вакансий, но первая страница пуста",
                    SOURCE, company, first.total)
        return None

    page_size = SMARTRECRUITERS_PAGE_SIZE
    if first.total > SMARTRECRUITERS_MAX_PAGES * page_size:
        log.warning("{}: борд {} заявил {} вакансий — больше лимита {} страниц",
                    SOURCE, company, first.total, SMARTRECRUITERS_MAX_PAGES)
        return None

    postings = list(first.postings)
    total = first.total
    pages = 1
    while len(postings) < total:
        if pages >= SMARTRECRUITERS_MAX_PAGES:
            log.warning("{}: борд {} упёрся в {} страниц (собрано {} из {})",
                        SOURCE, company, SMARTRECRUITERS_MAX_PAGES, len(postings), total)
            return None
        page = await _fetch_page(company, len(postings))
        if page is None:
            log.warning("{}: борд {} не отдал страницу offset={} (собрано {} из {})",
                        SOURCE, company, len(postings), len(postings), total)
            return None
        if not page.postings:
            log.warning("{}: борд {} отдал пустую страницу offset={} (собрано {} из {})",
                        SOURCE, company, len(postings), len(postings), total)
            return None
        postings.extend(page.postings)
        total = page.total
        pages += 1
    return postings


def _label(value: Any) -> str | None:
    """`{id,label}` портала -> подпись; отсутствие/пусто -> None."""
    if not isinstance(value, dict):
        return None
    label = " ".join(str(value.get("label") or "").split())
    return label or None


def _obj(value: Any) -> dict[str, Any]:
    """Внешний JSON-объект или пустой объект; список/строка не должны ронять карточку."""
    return value if isinstance(value, dict) else {}


def _city(it: dict[str, Any]) -> str:
    """`location.fullLocation` -> город; пусто -> `city`, затем доменный Remote."""
    location = _obj(it.get("location"))
    full = " ".join(str(location.get("fullLocation") or "").split())
    if full:
        return full
    city = " ".join(str(location.get("city") or "").split())
    return city or REMOTE_CITY


def _schedule(it: dict[str, Any]) -> Schedule:
    location = _obj(it.get("location"))
    return Schedule.from_smartrecruiters(remote=bool(location.get("remote")),
                                         hybrid=bool(location.get("hybrid")))


def _job_ad_html(detail: dict[str, Any]) -> str:
    """`jobAd.sections` -> HTML описания в фиксированном порядке."""
    job_ad = _obj(detail.get("jobAd"))
    sections = _obj(job_ad.get("sections"))
    parts: list[str] = []
    for key in _DETAIL_SECTIONS:
        section = sections.get(key)
        if isinstance(section, dict):
            text = str(section.get("text") or "")
            if text:
                parts.append(text)
    return "".join(parts)


def _employer(it: dict[str, Any], company: str) -> str:
    value = _obj(it.get("company"))
    name = str(value.get("name") or "").strip()
    return name or pretty_company(company)


def _normalize(it: dict[str, Any], *, company: str) -> VacancyRecord | None:
    """Элемент списка (+ деталь) -> VacancyRecord (ACL внешней схемы)."""
    posting_id = it.get("id")
    name = " ".join(str(it.get("name") or "").split())
    if posting_id is None or not name:
        return None

    detail = it.get(_DETAIL_KEY) or {}
    if not isinstance(detail, dict):
        detail = {}
    desc_html = _job_ad_html(detail)
    desc = strip_html(desc_html)
    department = _label(it.get("department")) or ""
    function = _label(it.get("function")) or ""
    industry = _label(it.get("industry")) or ""
    experience = (Experience.from_grades([_label(it.get("experienceLevel"))])
                  or Experience.from_title(name))
    released = iso_to_iso(it.get("releasedDate"))
    vac = build_vacancy(
        vid=f"{SOURCE}_{posting_id}",
        name=name,
        city=_city(it),
        city_id="",
        salary=None,                             # структурной вилки у портала нет
        experience=experience,
        schedule=_schedule(it),
        detect_text=f"{name} {department} {function} {industry} {desc}",
        employer=_employer(it, company),
        created_at=released,
        published_at=released,
        responses=None,
        source=SOURCE,
    )
    return VacancyRecord(
        vacancy=vac,
        url=f"{SITE}/{quote(company, safe='')}/{quote(str(posting_id), safe='')}",
        description_html=desc_html,
        requirement=desc[:SNIPPET_MAX],
        sig=released or "",
        enriched=bool(desc_html),
        enriched_at=None,
    )


async def _attach_details(company: str, postings: list[dict[str, Any]], *,
                          limit: int | None = None) -> list[dict[str, Any]]:
    """Добавить `_DETAIL_KEY` к первым `limit` карточкам; остальные — без описания.

    Потолок не молчаливый: сколько карточек осталось без деталей, видно в WARNING. Это
    тот же контракт, что `HIRIFY_ENRICH_MAX`/`TALANTO_ENRICH_MAX`: полный enrich тысяч
    карточек дороже, чем польза от описания каждой, а `enriched=False` честно говорит,
    что описания нет.
    """
    if not postings:
        return []
    budget = SMARTRECRUITERS_ENRICH_MAX if limit is None else max(limit, 0)
    to_fetch = postings[:budget]
    skipped = len(postings) - len(to_fetch)
    if skipped:
        log.warning("{}: описание не запрашивалось для {} из {} карточек борда {} "
                    "(лимит {})", SOURCE, skipped, len(postings), company, budget)
    if not to_fetch:
        return list(postings)
    sem = asyncio.Semaphore(SMARTRECRUITERS_DETAIL_CONCURRENCY)

    async def _one(it: dict[str, Any]) -> dict[str, Any]:
        posting_id = it.get("id")
        if posting_id is None:
            return it
        async with sem:
            detail = await _fetch_detail(company, str(posting_id))
        return {**it, _DETAIL_KEY: detail} if detail is not None else it

    out: list[dict[str, Any]] = []
    processed = 0
    started = monotonic()
    batch_size = max(SMARTRECRUITERS_DETAIL_BATCH, 1)
    while processed < len(to_fetch):
        if monotonic() - started >= SMARTRECRUITERS_ENRICH_SECONDS:
            log.warning("{}: фаза описаний борда {} остановлена по времени ({} с), "
                        "осталось {} карточек без деталей", SOURCE, company,
                        SMARTRECRUITERS_ENRICH_SECONDS, len(to_fetch) - processed)
            break
        batch = to_fetch[processed:processed + batch_size]
        out.extend(await asyncio.gather(*(_one(it) for it in batch)))
        processed += len(batch)
    missing = sum(1 for it in out if _DETAIL_KEY not in it)
    if missing:
        log.warning("{}: детали не отдались для {} из {} карточек борда {} — "
                    "описание будет пустым", SOURCE, missing, len(out), company)
    if processed < len(to_fetch):
        log.warning("{}: описание не запрашивалось ещё для {} карточек борда {}",
                    SOURCE, len(to_fetch) - processed, company)
    return out + to_fetch[processed:] + postings[budget:]


@register_source(SOURCE)
class SmartRecruitersSource(Source):
    """Сбор SmartRecruiters: список страницами, затем детали описаний."""

    name = SOURCE

    def __init__(self, **_: Any) -> None:
        pass                                     # ключа и прокси не нужно — публичный API

    async def collect(self) -> list[VacancyRecord]:
        alive = await collect_boards_fetch(SMARTRECRUITERS_BOARDS, _collect_board,
                                           source=SOURCE)
        if not alive:
            return []

        recs: list[VacancyRecord] = []
        seen: set[str] = set()
        total = 0
        budget = SMARTRECRUITERS_ENRICH_MAX
        for company, postings in alive.items():
            total += len(postings)
            fresh: list[dict[str, Any]] = []
            for it in postings:
                posting_id = it.get("id")
                if posting_id is None:
                    continue
                key = str(posting_id)
                if key in seen:
                    continue
                seen.add(key)
                fresh.append(it)
            detailed = await _attach_details(company, fresh, limit=budget)
            budget -= min(len(fresh), budget)
            recs += normalize_each(detailed, partial(_normalize, company=company),
                                   source=SOURCE)

        out = it_only(recs)
        log.info("smartrecruiters: собрано {} (бордов {} из {}, карточек {}, дублей {}, "
                 "не-IT отсеяно {})", len(out), len(alive), len(SMARTRECRUITERS_BOARDS),
                 total, total - len(seen), len(recs) - len(out))
        return out
