"""Источник lever.co — job-борды работодателей (третий ATS, механика как у greenhouse).

Lever — не доска объявлений и не агрегатор: у каждой компании свой борд по слагу, охват
задаёт наш реестр `config.LEVER_BOARDS`. API публичный, без ключа; борд отдаётся ОДНИМ
запросом целиком, пагинации нет. Поэтому адаптер использует общую механику `ats.py`, а
не заводит свой обход.

Схема отличается от Greenhouse/Ashby в двух местах, и оба важны:
  * верхний уровень ответа — ГОЛЫЙ массив, а не объект с `jobs`; для этого в `ats.py`
    есть `bare_list`, а не локальная копия проверки;
  * формат работы приходит машинной меткой `workplaceType` (`remote`/`hybrid`/
    `on-site`/`unspecified`), а период вилки — `salaryRange.interval`
    (`per-year-salary`/`per-hour-wage`). Обе таблицы живут в домене
    (`Schedule.from_lever`, `SalaryPeriod.from_lever`), адаптер только достаёт поля.

Чего API НЕ отдаёт:
  * имени работодателя в карточке нет — берём слаг борда (`pretty_company`), как у Ashby;
  * `createdAt` — unix-МИЛЛИСЕКУНДЫ, поэтому переводится через `text.unix_ms_to_iso`,
    а не общим `parse_dt`, который считает число секундами;
  * зарплата есть не у всех: `salaryRange` часто `null`, и это честный `None`, а не ноль.

Автоотклик неприменим: заявка уходит в форму на борде работодателя.
"""
from functools import partial
from typing import Any
from urllib.parse import quote

from hrwork.config import LEVER_BOARDS, LEVER_MAX_TIME, log
from hrwork.domain.experience import Experience
from hrwork.domain.models import REMOTE_CITY
from hrwork.domain.parsing import build_vacancy
from hrwork.domain.salary import Salary, SalaryPeriod
from hrwork.domain.schedule import Schedule
from hrwork.infrastructure.storage import VacancyRecord

from .ats import bare_list, collect_boards, pretty_company
from .base import Source, it_only, normalize_each, register_source
from .text import SNIPPET_MAX, strip_html, unix_ms_to_iso

SOURCE = "lever"
API = "https://api.lever.co/v0/postings"


def board_url(org: str) -> str:
    """URL борда одной компании. `mode=json` обязателен: без него ответ может быть HTML."""
    return f"{API}/{quote(org, safe='')}?mode=json"


def _city(it: dict[str, Any]) -> str:
    """Локация борда: `categories.location`, иначе первая из `allLocations`.

    Lever не размечает remote отдельным городом: «Remote - Americas» остаётся строкой
    географии, как у Greenhouse/Ashby. Пусто -> доменная `REMOTE_CITY`.
    """
    categories = it.get("categories")
    if not isinstance(categories, dict):
        categories = {}
    raw = str(categories.get("location") or "").strip()
    if not raw:
        locations = categories.get("allLocations") or []
        raw = str(locations[0]) if isinstance(locations, list) and locations else ""
    city = " ".join(raw.split())
    return city or REMOTE_CITY


def _salary(it: dict[str, Any]) -> Salary | None:
    """`salaryRange` -> месячная вилка через домен; неизвестный период -> None.

    Верхний/нижний край приходят числами, период — машинной меткой. Если период незнаком
    (например, недельный), `Salary.monthly` получает `None` и вилку НЕ берёт: ошибка
    периода в 12 раз хуже пустого поля.
    """
    rng = it.get("salaryRange")
    if not isinstance(rng, dict):
        return None
    return Salary.monthly(
        rng.get("min"), rng.get("max"), rng.get("currency"),
        SalaryPeriod.from_lever(rng.get("interval")),
    )


def _experience(it: dict[str, Any], name: str) -> Experience | None:
    """Структурного грейда нет; `commitment` даёт только стажировку, дальше — тайтл.

    `Experience.from_grades` получает значение `categories.commitment` (`Internship` ->
    без опыта, `Full-time` -> None), а `from_title` — единственный сигнал для Senior/
    Staff/Lead. Тот же порядок, что у WWR/Djinni: домен решает, адаптер только передаёт.
    """
    categories = it.get("categories")
    if not isinstance(categories, dict):
        categories = {}
    return (Experience.from_grades([categories.get("commitment")])
            or Experience.from_title(name))


def _normalize(it: dict[str, Any], *, org: str) -> VacancyRecord | None:
    """Карточка Lever -> VacancyRecord (ACL: внешняя схема живёт только здесь)."""
    posting_id = it.get("id")
    name = " ".join(str(it.get("text") or "").split())
    if posting_id is None or not name:
        return None

    categories = it.get("categories")
    if not isinstance(categories, dict):
        categories = {}
    desc_html = str(it.get("description") or "")
    desc = str(it.get("descriptionPlain") or "") or strip_html(desc_html)
    team = " ".join(str(categories.get(key) or "") for key in ("department", "team"))
    created = unix_ms_to_iso(it.get("createdAt"))
    detect_text = f"{name} {team} {desc}"
    vac = build_vacancy(
        vid=f"{SOURCE}_{posting_id}",
        name=name,
        city=_city(it),
        city_id="",
        salary=_salary(it),
        experience=_experience(it, name),
        schedule=Schedule.from_lever(it.get("workplaceType")),
        detect_text=detect_text,
        employer=pretty_company(org),             # имени компании в схеме нет
        created_at=created,
        published_at=created,
        responses=None,
        source=SOURCE,
    )
    return VacancyRecord(
        vacancy=vac,
        url=str(it.get("hostedUrl") or it.get("applyUrl") or ""),
        description_html=desc_html or desc,
        requirement=desc[:SNIPPET_MAX],
        detect_text=detect_text,
        sig=created or "",
        enriched=bool(desc_html or desc),
        enriched_at=None,
    )


@register_source(SOURCE)
class LeverSource(Source):
    """Сбор Lever: обход реестра бордов, одна фаза (описание приходит в списке)."""

    name = SOURCE

    def __init__(self, **_: Any) -> None:
        pass                                     # ключа и прокси не нужно — публичный API

    async def collect(self) -> list[VacancyRecord]:
        alive = await collect_boards(LEVER_BOARDS, board_url, bare_list, source=SOURCE,
                                     max_time=LEVER_MAX_TIME)
        if not alive:
            return []

        recs: list[VacancyRecord] = []
        seen: set[str] = set()
        total = 0
        for org, postings in alive.items():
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
            recs += normalize_each(fresh, partial(_normalize, org=org), source=SOURCE)

        out = it_only(recs)
        log.info("lever: собрано {} (бордов {} из {}, карточек {}, дублей {}, "
                 "не-IT отсеяно {})", len(out), len(alive), len(LEVER_BOARDS),
                 total, total - len(seen), len(recs) - len(out))
        return out
