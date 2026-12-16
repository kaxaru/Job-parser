"""Адаптер ClickHouse: широкий факт hh.vacancies (HTTP JSONEachRow); витрины
наполняются инкрементальными MV на вставке — без REFRESH."""
from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from pathlib import Path

from ..domain import Vacancy
from .base import FactSummary, ids_digest

BATCH = 2000
# таблицы, которые чистим перед полным перезаливом (факт + витрины)
_TRUNCATE = ("hh.vacancies", "hh.skill_demand", "hh.salary_by_exp", "hh.source_stats")
# Сводка факта: те же агрегаты, что у PG/MSSQL, но идиомами ClickHouse.
SUMMARY_SQL = """
SELECT count() AS rows,
       countIf(salary_min_rub IS NOT NULL AND salary_max_rub IS NOT NULL) AS with_salary_rub,
       ifNull(sumIf(salary_min_rub,
                    salary_min_rub IS NOT NULL AND salary_max_rub IS NOT NULL), 0)
           AS salary_min_rub_sum,
       ifNull(sumIf(salary_max_rub,
                    salary_min_rub IS NOT NULL AND salary_max_rub IS NOT NULL), 0)
           AS salary_max_rub_sum,
       countIf(is_remote = 1) AS remote_count
FROM hh.vacancies
FORMAT JSONEachRow
"""


class ClickHouseWarehouse:
    name = "clickhouse"

    def __init__(self, url: str, schema_sql: Path):
        self.url = url if url.endswith("/") else url + "/"
        self.schema_sql = Path(schema_sql)

    def _post(self, query: str, body: str | None = None) -> str:
        if body is None:                          # DDL/DML: SQL в теле
            url, data = self.url, query.encode("utf-8")
        else:                                     # INSERT ... FORMAT: SQL в query, строки в теле
            url = self.url + "?" + urllib.parse.urlencode({"query": query})
            data = body.encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        with urllib.request.urlopen(req, timeout=180) as r:
            payload: bytes = r.read()   # ответ HTTP — внешняя граница: urlopen отдаёт Any
            return payload.decode()

    def init_schema(self) -> None:
        # ClickHouse по HTTP исполняет по одному стейтменту — бьём файл по ';'.
        # Сначала срезаем '--'-комментарии: ';' внутри них иначе ломает разбиение.
        sql = re.sub(r"--[^\n]*", "", self.schema_sql.read_text(encoding="utf-8"))
        for stmt in sql.split(";"):
            if stmt.strip():
                self._post(stmt)

    def load(self, vacancies: list[Vacancy]) -> int:
        """Полный перезалив факта. Возвращает число строк В ФАКТЕ (`SELECT count()`).

        Раньше возвращалось число ОТПРАВЛЕННЫХ строк (`len(batch)`), то есть длина входа:
        главная проверка проекта «loaded: N одинаково у трёх движков» для ClickHouse не
        могла провалиться по построению. Число берём из хранилища — лишний HTTP-запрос
        дешевле, чем счётчик, который врёт.

        Политика восстановления: TRUNCATE и вставка батчей НЕ атомарны (в ClickHouse нет
        транзакции на несколько запросов), поэтому обрыв оставляет факт частично залитым —
        в отличие от PG/MSSQL. Повтор безопасен и восстанавливает всё: следующий прогон
        снова чистит и заливает срез целиком. Частичный результат виден сразу: отправлено
        != в факте -> исключение здесь, а не тихий успех.
        """
        for t in _TRUNCATE:
            self._post(f"TRUNCATE TABLE IF EXISTS {t}")
        batch, sent = [], 0
        for v in vacancies:
            batch.append(json.dumps({
                "id": v.id, "source": v.source, "name": v.name, "city": v.city, "employer": v.employer,
                "salary_min": v.salary_min, "salary_max": v.salary_max,
                # Рублёвая вилка — единственное, что можно усреднять: в исходных суммах
                # 30+ валют, и до 09.08.2026 витрины складывали их как одно число.
                # None (курса нет) сохраняем как NULL — вакансия выпадает из среза.
                "salary_min_rub": v.salary_min_rub, "salary_max_rub": v.salary_max_rub,
                "salary_currency": v.salary_currency,
                "salary_gross": None if v.salary_gross is None else int(v.salary_gross),
                "experience": v.experience, "schedule": v.schedule,
                "is_remote": int(v.is_remote), "remote_mentioned": int(v.remote_mentioned),
                "url": v.url,
                "skills": list(v.skills),
            }, ensure_ascii=False))
            if len(batch) >= BATCH:
                sent += self._flush(batch)
        sent += self._flush(batch)
        in_fact = self.count()
        if in_fact != sent:
            # часть батчей не доехала (или факт кто-то долил параллельно) — «успехом»
            # такой прогон считать нельзя: витрины CH наполняются MV прямо на вставке
            raise RuntimeError(f"clickhouse: отправлено {sent} строк, в факте {in_fact}")
        return in_fact

    def _flush(self, batch: list[str]) -> int:
        if not batch:
            return 0
        self._post("INSERT INTO hh.vacancies FORMAT JSONEachRow", "\n".join(batch))
        n = len(batch)
        batch.clear()
        return n

    def count(self) -> int:
        return int(self._post("SELECT count() FROM hh.vacancies").strip())

    def summary(self) -> FactSummary:
        """Сводка факта из БД: count + агрегаты + sha256 набора id."""
        # Чужой HTTP-ответ — внешняя граница: json.loads отдаёт Any, поля приводим здесь.
        row = json.loads(self._post(SUMMARY_SQL).strip())
        ids = [
            str(json.loads(line)["id"])
            for line in self._post("SELECT id FROM hh.vacancies FORMAT JSONEachRow").splitlines()
            if line.strip()
        ]
        return FactSummary(
            rows=int(row["rows"]),
            ids_sha256=ids_digest(ids),
            with_salary_rub=int(row["with_salary_rub"]),
            salary_min_rub_sum=int(row["salary_min_rub_sum"]),
            salary_max_rub_sum=int(row["salary_max_rub_sum"]),
            remote_count=int(row["remote_count"]),
        )
