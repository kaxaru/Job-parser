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

Детали дотягиваются инкрементально через общий `enrich.py::enrich_with_cache`: описания
из прошлого сбора переиспользуются по `_sig`, а бюджет и потолок времени тратятся на
новые/изменившиеся карточки ВСЕХ бордов сразу, а не на первые по порядку реестра. Так
хвост крупных бордов обогащается день за днём, а не остаётся навсегда за первым бордом.

Портал НЕ отдаёт структурную вилку: `salary=None`, как у Greenhouse. Грейд приходит
полем `experienceLevel` (лейбл вроде `Mid-Senior Level`), поэтому семантику решает
доменный `Experience.from_grades`, а `Experience.from_title` — только фолбэк.

Автоотклик неприменим: заявка уходит в форму на борде работодателя.
"""
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from hrwork.config import (
    ATS_MAX_TIME,
    SMARTRECRUITERS_BOARDS,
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
from hrwork.domain.parsing import build_vacancy, is_hard_non_it
from hrwork.domain.schedule import Schedule
from hrwork.infrastructure import storage
from hrwork.infrastructure.net.http import RETRY_STANDARD, fetch_json_retry
from hrwork.infrastructure.storage import VacancyRecord

from .ats import collect_boards_fetch, pretty_company
from .base import Source, it_only, register_source
from .enrich import EnrichPlan, enrich_with_cache
from .hh import BROWSER_UA
from .text import SNIPPET_MAX, iso_to_iso, strip_html

SOURCE = "smartrecruiters"
SITE = "https://jobs.smartrecruiters.com"
API = "https://api.smartrecruiters.com/v1/companies"

#: Служебный ключ: борд (компания), с которого пришла карточка. Карточки всех живых бордов
#: сводятся в один список для общего enrich, а URL и подпись работодателя нормализации
#: по-прежнему нужны — поэтому компания едет рядом с карточкой, а не отдельным списком.
_COMPANY_KEY = "_company"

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


def _title(it: dict[str, Any]) -> str:
    """Тайтл карточки строкой. `str()` — не косметика: `is_hard_non_it` судит по СЫРОМУ
    полю вне изоляции `normalize_each`, и дрейф схемы (объект вместо строки) ронял бы весь
    источник — то же правило, что `talanto.py::_title`."""
    t = it.get("name")
    return str(t) if t else ""


def _company(it: dict[str, Any]) -> str:
    """Борд карточки: слаг нужен URL и подписи работодателя после сведения бордов."""
    return str(it.get(_COMPANY_KEY) or "")


def _cache_key(it: dict[str, Any]) -> str:
    """Ключ записи в общем кеше описаний; один и тот же в `vid=` и в `EnrichPlan`."""
    return f"{SOURCE}_{it.get('id')}"


def _sig(it: dict[str, Any]) -> str:
    """Маркер изменения вакансии для инкрементального enrich — `releasedDate` в ISO-UTC.

    Деталь (`jobAd.sections`) к дате публикации не привязана, но отдельного маркера правки
    портал не отдаёт: описание без смены даты переживёт max-age кеша
    (`DESC_CACHE_MAX_AGE_DAYS`), а не будет запрашиваться каждый прогон."""
    return iso_to_iso(it.get("releasedDate")) or ""


def _normalize(it: dict[str, Any], *, company: str,
               detail: dict[str, Any] | None = None,
               cached_desc: str | None = None,
               enriched_at: str | None = None) -> VacancyRecord | None:
    """Элемент списка (+ деталь из карточки/кеша) -> VacancyRecord (ACL внешней схемы).

    `cached_desc` — описание прошлого сбора, сеть не трогаем; `detail` — свежий ответ
    `.../postings/{id}`. Оба `None` — карточка без описания (`enriched=False`), она
    остаётся кандидатом на дозагрузку. `enriched_at` переносится из кеша как есть: от
    реальной дозагрузки считается max-age, и переиспользование не должно его молоддить.
    """
    posting_id = it.get("id")
    name = " ".join(str(it.get("name") or "").split())
    if posting_id is None or not name:
        return None

    if cached_desc is not None:
        desc_html = cached_desc
        enriched = True
        at: str | None = enriched_at or storage.now_iso()  # legacy без метки -> часы заводим
    else:
        desc_html = _job_ad_html(detail or {})
        enriched = bool(desc_html)
        at = storage.now_iso() if enriched else None
    desc = strip_html(desc_html)
    department = _label(it.get("department")) or ""
    function = _label(it.get("function")) or ""
    industry = _label(it.get("industry")) or ""
    experience = (Experience.from_grades([_label(it.get("experienceLevel"))])
                  or Experience.from_title(name))
    released = iso_to_iso(it.get("releasedDate"))
    detect_text = f"{name} {department} {function} {industry} {desc}"
    vac = build_vacancy(
        vid=_cache_key(it),
        name=name,
        city=_city(it),
        city_id="",
        salary=None,                             # структурной вилки у портала нет
        experience=experience,
        schedule=_schedule(it),
        detect_text=detect_text,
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
        detect_text=detect_text,
        sig=_sig(it),
        enriched=enriched,
        enriched_at=at,
    )


def _normalize_cached(it: dict[str, Any], hit: dict[str, Any]) -> VacancyRecord | None:
    return _normalize(it, company=_company(it), cached_desc=hit["description_html"],
                      enriched_at=hit.get("at"))


def _normalize_fetched(it: dict[str, Any], full: Any) -> VacancyRecord | None:
    detail = full if isinstance(full, dict) else None
    return _normalize(it, company=_company(it), detail=detail)


def _normalize_plain(it: dict[str, Any]) -> VacancyRecord | None:
    return _normalize(it, company=_company(it))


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

        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        total = 0
        for company, postings in alive.items():
            total += len(postings)
            for it in postings:
                posting_id = it.get("id")
                if posting_id is None:
                    continue
                key = str(posting_id)
                if key in seen:
                    continue
                seen.add(key)
                items.append({**it, _COMPANY_KEY: company})

        # Бюджет и потолок времени — на ВСЕ борды сразу: раньше первые 300 карточек одного
        # борда съедали их целиком, а хвост остальных бордов не обогащался никогда. Кеш по
        # `_sig` делает прогон продолжением предыдущего: уже скачанные детали не
        # запрашиваются, бюджет уходит на следующие карточки.
        plan = EnrichPlan(
            source=SOURCE,
            budget=SMARTRECRUITERS_ENRICH_MAX,
            concurrency=SMARTRECRUITERS_DETAIL_CONCURRENCY,
            seconds=SMARTRECRUITERS_ENRICH_SECONDS,
            cache_key=_cache_key,
            sig=_sig,
            freshness=_sig,                     # свежие — раньше в бюджет
            # заведомо не-IT тайтл идёт мимо медленной детали, но НЕ мимо выдачи: карточка
            # остаётся, а `it_only` решает по роли (тот же отсев, что в talanto/hh).
            skip=lambda it: is_hard_non_it(_title(it)),
            missing=lambda detail: not _job_ad_html(detail or {}),
        )
        recs = await enrich_with_cache(
            items,
            plan=plan,
            fetch=lambda it: _fetch_detail(_company(it), str(it.get("id"))),
            normalize_cached=_normalize_cached,
            normalize_fetched=_normalize_fetched,
            normalize_plain=_normalize_plain,
        )

        out = it_only(recs)
        log.info("smartrecruiters: собрано {} (бордов {} из {}, карточек {}, дублей {}, "
                 "не-IT отсеяно {})", len(out), len(alive), len(SMARTRECRUITERS_BOARDS),
                 total, total - len(seen), len(recs) - len(out))
        return out
