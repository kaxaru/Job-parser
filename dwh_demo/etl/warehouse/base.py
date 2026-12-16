"""Порт «хранилище данных». Любой бэкенд (Postgres, ClickHouse, …) реализует
этот контракт и инжектится в Pipeline — конвейер не знает, куда грузит."""
from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from ..domain import Vacancy


@dataclass(frozen=True)
class FactSummary:
    """Наблюдаемая сводка факта: объём, контрольная сумма id и агрегаты.

    Одна и та же сводка считается по подготовленному срезу (`summarize`) и по каждому
    хранилищу (`Warehouse.summary`). Если срез в БД отличается от подготовленного или
    три движка загрузили разные снимки, сводки разойдутся — это и есть проверка
    «один запуск = один срез», которой не хватало числу строк.
    """

    rows: int
    ids_sha256: str
    with_salary_rub: int
    salary_min_rub_sum: int
    salary_max_rub_sum: int
    remote_count: int

    def as_dict(self) -> dict[str, int | str]:
        """JSON-представление: порядок ключей задаёт `sort_keys` при записи."""
        return {
            "rows": self.rows,
            "ids_sha256": self.ids_sha256,
            "with_salary_rub": self.with_salary_rub,
            "salary_min_rub_sum": self.salary_min_rub_sum,
            "salary_max_rub_sum": self.salary_max_rub_sum,
            "remote_count": self.remote_count,
        }


def ids_digest(ids: Iterable[str]) -> str:
    """Контрольная сумма набора id, независимая от порядка выдачи драйвера.

    Считается в Python, а не SQL: у трёх движков нет общей функции хеширования, а
    сортировка строки в SQL зависит от collation. id — идентичность записи, поэтому
    совпавшая сумма означает, что в факте лежит тот же НАБОР вакансий, а агрегаты ниже
    ловят расхождение содержимого (зарплаты, remote) при тех же id.
    """
    canonical = "\n".join(sorted(str(i) for i in ids))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def summarize(vacancies: Iterable[Vacancy]) -> FactSummary:
    """Сводка подготовленного среза — эталон для `Warehouse.summary`."""
    rows = 0
    ids: list[str] = []
    with_salary_rub = 0
    salary_min_rub_sum = 0
    salary_max_rub_sum = 0
    remote_count = 0
    for v in vacancies:
        rows += 1
        ids.append(v.id)
        if v.is_remote:
            remote_count += 1
        # Та же граница, что у витрин (`with_salary_rub`): обе рублёвые границы известны.
        # Сумма по половине вилки рядом с полной была бы числом без знаменателя.
        if v.salary_min_rub is not None and v.salary_max_rub is not None:
            with_salary_rub += 1
            salary_min_rub_sum += int(v.salary_min_rub)
            salary_max_rub_sum += int(v.salary_max_rub)
    return FactSummary(
        rows=rows,
        ids_sha256=ids_digest(ids),
        with_salary_rub=with_salary_rub,
        salary_min_rub_sum=salary_min_rub_sum,
        salary_max_rub_sum=salary_max_rub_sum,
        remote_count=remote_count,
    )


@runtime_checkable
class Warehouse(Protocol):
    name: str

    def init_schema(self) -> None:
        """Создать/обновить схему (идемпотентно)."""

    def load(self, vacancies: list[Vacancy]) -> int:
        """Полностью заменить факт переданными вакансиями (идемпотентно).

        ВОЗВРАЩАЕТ число строк, оказавшихся В ФАКТЕ ПОСЛЕ загрузки, — прочитанное ИЗ
        ХРАНИЛИЩА (`SELECT count(...)`), а не длину входа и не число отправленных строк.
        На этом числе держится главная проверка проекта: `Pipeline._verify` сверяет его
        с результатом `prepare` по каждому движку. Адаптер, возвращающий `len(vacancies)`,
        делает сверку вакуумной — она совпадёт, что бы ни случилось в базе (так и было
        в ClickHouse до 09.08.2026).

        Реализация обязана описать в докстринге политику восстановления: атомарна ли
        замена факта и безопасен ли повтор после обрыва."""

    def count(self) -> int:
        """Число вакансий в факте. Кроме верификации, служит базой санити-гейта
        `Pipeline._reject_degraded`: перезалив отменяется, если новый срез просел
        относительно этого числа больше чем вдвое."""

    def summary(self) -> FactSummary:
        """Сводка фактических строк: число, контрольная сумма id и агрегаты.

        Читается ИЗ ХРАНИЛИЩА, а не из отправленного батча. На ней стоит проверка
        одного снимка на запуск Airflow: каждая load-таска пишет свою сводку, а финальная
        таска сверяет её с подготовленным срезом и с двумя другими движками. Одного
        `count()` для этого мало — одинаковое число строк не доказывает, что строки те же."""
