"""Репозиторий вакансий (F3): прячет «JSON vs Postgres» и владеет сырым payload'ом.

Доменная `Vacancy` — чистая (зарплата/опыт/формат/свежесть). Всё, что нужно ДЛЯ ПОКАЗА
(описание, url) и для инкрементального enrich (маркер изменения, метка дозагрузки), живёт
в `VacancyRecord` — это забота слоя хранения, а не сущности. Потребители просят
`repo.load() -> list[VacancyRecord]`; парсинг сырого dict'а происходит РАЗ, внутри репозитория
(раньше каждый читатель звал parse_vacancy сам).

`JsonVacancyRepository` сериализует record <-> каноническая raw-схема (та же, что писали
источники), поэтому существующий vacancies_raw.json читается без пере-сбора. Замена на
`PgVacancyRepository` не трогает потребителей — они зависят от протокола, не от файла.
"""
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from hrwork.config import RAW_FILE
from hrwork.domain.employment import EMPLOYMENT_SIG, Employment
from hrwork.domain.models import Vacancy
from hrwork.domain.parsing import (
    DETECT_SIG,
    detect_text_from_parts,
    detect_text_of,
    parse_vacancy,
)

from .files import save_meta
from .jsonio import atomic_write_json, read_json_or


@dataclass
class VacancyRecord:
    """Собранная запись: доменная `Vacancy` + сырой payload портала + метаданные enrich.

    Domain остаётся чистым; описание/url/маркеры кеша — здесь, в слое хранения."""
    vacancy: Vacancy
    url: str = ""                    # ссылка на карточку (alternate_url)
    description_html: str = ""       # полное описание (HTML) — для модалки ленты
    requirement: str = ""            # текст сниппета/карточки (детект стека + фолбэк описания)
    # Полный текст, по которому адаптер посчитал техи/роль/формы. Persisted как `_dt`.
    # `requirement` — часто усечённая подпись, поэтому без точного текста повторная
    # детекция при смене `_dv`/`_ev` молча меняла бы стек/роль на части кеша (P2.8).
    detect_text: str = ""
    sig: str = ""                    # маркер изменения вакансии (инкрементальный enrich)
    enriched: bool = False           # получено ли полное описание (не tldr-заглушка)
    enriched_at: str | None = None   # когда реально дозагружено (для max-age кеша)
    # Ответ СТРУКТУРНОГО поля портала о форме оформления (у hh — `acceptLaborContract` +
    # `civilLawContracts`). Лежит ЗДЕСЬ, а не на `Vacancy`: сущности нужны сами формы
    # (`Vacancy.employment` — объединение поля и текста), а это их происхождение, то есть
    # payload портала. Хранить обязательно: из текста его не пересчитать, и без него
    # правка словаря форм молча теряла бы всё, что работодатель сказал галочкой, а не прозой.
    portal_employment: tuple[Employment, ...] = ()
    # Снятые точным дедупом публикации для ленты. Не отдельные кандидаты на отклик.
    copies: tuple["VacancyRecord", ...] = ()

    @property
    def id(self) -> str:
        return self.vacancy.id


@runtime_checkable
class VacancyRepository(Protocol):
    """Контракт хранилища вакансий — единственное, от чего зависят потребители."""

    def exists(self) -> bool: ...
    def load(self) -> list[VacancyRecord]: ...
    def save(self, records: list[VacancyRecord], *,
             pre_dedup_by_source: Mapping[str, int] | None = None) -> None: ...


class JsonVacancyRepository:
    """JSON-файл (vacancies_raw.json). Сериализует record <-> каноническая raw-схема."""

    def __init__(self, path: Path = RAW_FILE):
        self._path = path

    def exists(self) -> bool:
        return self._path.exists()

    def load(self) -> list[VacancyRecord]:
        data = read_json_or(self._path, [])
        return [self._from_dict(d) for d in data]

    def save(self, records: list[VacancyRecord], *,
             pre_dedup_by_source: Mapping[str, int] | None = None) -> None:
        """`pre_dedup_by_source` — объёмы источников ДО кросс-портального дедупа, база
        санити-гейта следующего прогона (`files.py::PRE_DEDUP_META_KEY`). Дефолт None —
        «состав источников не менялся» (так зовёт `hh.py::enrich`): прошлую базу сохраняет
        сам `save_meta`. Параметр keyword-only и необязательный, чтобы вызов `save(records)`
        остался валидным."""
        # Атомарно (tmp + os.replace): крэш посреди записи не портит файл многочасового сбора.
        atomic_write_json(self._path, [self._to_dict(r) for r in records])
        save_meta(len(records), pre_dedup_by_source)

    # ── ACL: сырой dict <-> record (единственная точка, где живёт raw-схема) ──
    @staticmethod
    def _from_dict(d: dict[str, Any]) -> VacancyRecord:
        return VacancyRecord(
            vacancy=parse_vacancy(d),
            url=d.get("alternate_url", "") or "",
            description_html=d.get("description_html", "") or "",
            requirement=(d.get("snippet") or {}).get("requirement", "") or "",
            # Точный текст детекции — из `_dt` (или старый фолбэк по сниппету). Храним его
            # на record, чтобы save/load не терял текст даже у legacy-записи с непустым
            # `responsibility` (его `_to_dict` не пишет).
            detect_text=detect_text_of(d),
            sig=d.get("_sig", "") or "",
            enriched=bool(d.get("_enriched")),
            enriched_at=d.get("_enriched_at"),
            copies=tuple(JsonVacancyRepository._from_dict(c) for c in d["_copies"]) if d.get("_copies") else (),
            portal_employment=tuple(filter(None, (Employment.from_code(c)
                                                  for c in d.get("employment") or ()))),
        )

    @staticmethod
    def _to_dict(r: VacancyRecord) -> dict[str, Any]:
        v = r.vacancy
        s = v.salary
        raw: dict[str, Any] = {
            "id": v.id,
            "name": v.name,
            "area": {"id": v.city_id, "name": v.city},
            # зарплата уже net (Vacancy хранит net) -> gross=False; round-trip даёт те же net
            "salary": ({"from": s.frm, "to": s.to, "currency": s.currency, "gross": False}
                       if s else None),
            "experience": {"id": v.experience.hh_id if v.experience else ""},
            "schedule": {"id": v.schedule.hh_code},
            "snippet": {"requirement": r.requirement, "responsibility": ""},
            "description_html": r.description_html,
            "alternate_url": r.url,
            "employer": {"name": v.employer},
            "created_at": v.created_at,
            "published_at": v.published_at,
            "responses": v.responses,
            # Ответ структурного поля портала о форме оформления — ПЕРВОКЛАССНОЕ поле,
            # а не кеш: пересчитать его из текста нельзя (см. `VacancyRecord`).
            "employment": [e.code for e in r.portal_employment],
            "_source": v.source,
            "_countries": [c.name for c in v.countries],
            "_sig": r.sig,
            "_enriched": r.enriched,
            "_enriched_at": r.enriched_at,
            # Кеш детекции стека: при загрузке техи берутся отсюда, если _dv совпал с
            # текущей сигнатурой словаря (parsing.DETECT_SIG). Роль НЕ кешируем — она
            # считается по тайтлу и техам, это дёшево, а ROLE_PATTERNS правятся чаще.
            "_techs": v.techs,
            "_dv": DETECT_SIG,
            # Кеш форм оформления — своя сигнатура (`_ev`), см. `parsing.py::parse_vacancy`.
            "_emp": [e.code for e in v.employment],
            "_ev": EMPLOYMENT_SIG,
        }
        # Точный текст детекции пишем, только когда фолбэк `name + requirement` его НЕ
        # воспроизводит (у hh после enrich они совпадают — дублировать полный текст в JSON
        # незачем). `responsibility` сериализуется пустым, поэтому в сравнении его нет:
        # legacy-запись с непустым responsibility сохранит свой текст через `_dt`.
        if r.detect_text and r.detect_text != detect_text_from_parts(v.name, r.requirement):
            raw["_dt"] = r.detect_text
        if r.copies:
            raw["_copies"] = [JsonVacancyRepository._to_dict(c) for c in r.copies]
        return raw


def vacancy_repository() -> VacancyRepository:
    """Единая точка создания репозитория (DIP): потребители зовут её, а не конкретный класс —
    подмена бэкенда (Postgres) остаётся правкой ровно этой функции (аудит 2026-07-22:
    JsonVacancyRepository инстанцировался в 6 местах по трём слоям)."""
    return JsonVacancyRepository()
