"""Подписи карточек дашбордов — контракт с человеком, который видит только график.

Аудит 09.08.2026 нашёл на дашбордах тот же класс дефекта, что «Автобан %» у родителя:
подпись обещает одно, метрика считает другое. Два случая:
  * «Удалённые вакансии» — а витрина считает `is_remote` = remote + flexible (гибрид тоже);
  * «Медиана зарплатной вилки по источникам» — а столбики стоят в РАЗНЫХ валютах
    (в кеше 45 кодов), то есть сравниваются единицы измерения, а не деньги.
Здесь зафиксированы ИМЕНА карточек литералами: молчаливый откат подписи к «Удалённым»
или пропажа пометки о валюте делают тест красным.

Дашборд строится на фейковом фасаде — HTTP и Metabase не нужны (это закрывает пробел
docs/testing.md «bi/dashboards/* не тестируются»).
"""
import inspect
import re
from pathlib import Path

import pytest

from bi.config import CH_ENGINE, CH_NAME, MS_ENGINE, MS_NAME, PG_ENGINE, PG_NAME
from bi.registry import REGISTRY
from etl.domain import NO_CITY_LABEL

pytestmark = pytest.mark.unit


class FakeMetabase:
    """Фасад Metabase без HTTP: запоминает имена созданных карточек в порядке создания.

    P2.36: подключение идентифицируется парой (name, engine) и получает РАЗНЫЙ id.
    Раньше `find_database` отвечал 1 на любой движок, и карточка с SQL чужого диалекта
    (например, `countIf` на Postgres) проходила тест: проверялись только подписи.
    `cards` хранит (db_id, sql, name) — по нему видно, на какое подключение карточка ушла.
    """

    def __init__(self):
        self.card_names: list[str] = []
        self.dashboard_titles: list[str] = []
        self.cards: list[tuple[int, str, str]] = []        # (db_id, sql, name)
        self.sql_queries: list[str] = []                   # запросы списков значений фильтров
        self.parameters: list = []                         # параметры дашборда (фильтры)
        self.connection_ids: dict[tuple[str, str], int] = {}

    def find_database(self, name, engine):
        key = (name, engine)
        if key not in self.connection_ids:
            self.connection_ids[key] = len(self.connection_ids) + 1
        return self.connection_ids[key]

    def engine_of(self, db_id):
        return next((engine for (_, engine), i in self.connection_ids.items() if i == db_id), None)

    def create_card(self, name, db_id, sql, display, viz=None, tags=None):
        self.cards.append((db_id, sql, name))
        self.card_names.append(name)
        return len(self.card_names)

    def run_sql(self, db_id, sql):
        self.sql_queries.append(sql)
        return []

    def upsert_dashboard(self, title):
        self.dashboard_titles.append(title)
        return 100

    def set_dashboard(self, d_id, dashcards, parameters=None):
        self.parameters.append(parameters)
        return None


OVERVIEW_CARDS = [
    "Всего вакансий",
    "Удалённо или гибрид",
    "С указанной зарплатой",
    "Спрос на навыки (топ-15)",
    "Зарплата по опыту · ₽ (пересчёт по курсу)",
    "Топ-15 работодателей",
    "Города (топ-15): вакансии, з/п, «Удалённо или гибрид» · ₽ (пересчёт по курсу)",
]

COMPARISON_CARDS = [
    "Всего вакансий · Postgres",
    "Всего вакансий · ClickHouse",
    "Удалённо или гибрид · Postgres",
    "Удалённо или гибрид · ClickHouse",
    "С зарплатой · Postgres",
    "С зарплатой · ClickHouse",
    "Спрос на навыки · Postgres (mart REFRESH)",
    "Спрос на навыки · ClickHouse (AggregatingMergeTree)",
    "Зарплата по опыту · Postgres · ₽ (пересчёт по курсу)",
    "Зарплата по опыту · ClickHouse (avgMerge) · ₽ (пересчёт по курсу)",
    "Топ-15 работодателей · Postgres",
    "Топ-15 работодателей · ClickHouse",
    "Города · Postgres · ₽ (пересчёт по курсу)",
    "Города · ClickHouse · ₽ (пересчёт по курсу)",
]

COOCCURRENCE_CARDS = [
    "Всего вакансий с навыком",
    "Что ищут ВМЕСТЕ с выбранным навыком",
]

MSSQL_CARDS = [
    "Всего вакансий",
    "Удалённо или гибрид",
    "С зарплатой",
    "Спрос на навыки (топ-15)",
    "Зарплата по опыту · ₽ (пересчёт по курсу)",
    "Топ-15 работодателей",
    "Города (топ-15) · ₽ (пересчёт по курсу)",
]

SOURCES_CARDS = [
    "Вакансий по источникам",
    "Средняя нижняя и верхняя граница з/п по источникам · ₽ (пересчёт по курсу)",
    "Доля «Удалённо или гибрид» по источникам, %",
    "Покрытие зарплатой по источникам",
    "Топ-12 навыков рынка — в разрезе источника",
]


@pytest.mark.parametrize("key, expected", [
    ("overview", OVERVIEW_CARDS),
    ("comparison", COMPARISON_CARDS),
    ("cooccurrence", COOCCURRENCE_CARDS),
    ("mssql", MSSQL_CARDS),
    ("sources", SOURCES_CARDS),
])
def test_card_captions_name_what_the_metric_counts(key, expected):
    client = FakeMetabase()
    REGISTRY[key]().build(client)
    assert client.card_names == expected


@pytest.mark.parametrize("key, title", [
    # Заголовок — ключ идемпотентности `client.upsert_dashboard`: его дрейф создаёт
    # ВТОРОЙ дашборд вместо обновления первого, поэтому он зафиксирован литералом.
    ("overview", "HH — рынок труда (Python / Data Engineer)"),
    ("comparison", "HH — Postgres vs ClickHouse (один BI, два движка)"),
    ("cooccurrence", "HH — стек рядом с языком (co-occurrence)"),
    ("mssql", "HH — MS SQL (T-SQL DWH)"),
    # 09.08.2026: было «Источники — hh vs hirify vs talanto vs getmatch» — 4 портала
    # в заголовке при 9 столбиках на графике.
    ("sources", "Источники — сравнение порталов"),
])
def test_dashboard_title_is_the_idempotency_key(key, title):
    client = FakeMetabase()
    REGISTRY[key]().build(client)
    assert client.dashboard_titles == [title]


# ─── Подключение и диалект: карточка уходит на СВОЙ движок (P2.36) ────────────────
def test_fake_metabase_keeps_distinct_ids_per_name_and_engine():
    """Фейк обязан различать подключения, иначе тест диалекта ничего не проверяет."""
    client = FakeMetabase()
    pg = client.find_database(PG_NAME, PG_ENGINE)
    ch = client.find_database(CH_NAME, CH_ENGINE)
    assert (client.engine_of(pg), client.engine_of(ch)) == (PG_ENGINE, CH_ENGINE)
    assert pg != ch
    assert client.find_database(PG_NAME, PG_ENGINE) == pg          # идемпотентно
    assert client.find_database(PG_NAME, CH_ENGINE) != pg         # движок — часть ключа
    assert client.find_database(MS_NAME, MS_ENGINE) not in (pg, ch)


@pytest.mark.parametrize("key, connections", [
    ("overview", {(PG_NAME, PG_ENGINE)}),
    ("comparison", {(PG_NAME, PG_ENGINE), (CH_NAME, CH_ENGINE)}),
    ("cooccurrence", {(PG_NAME, PG_ENGINE)}),
    ("mssql", {(MS_NAME, MS_ENGINE)}),
    ("sources", {(PG_NAME, PG_ENGINE)}),
])
def test_every_card_runs_on_the_connection_of_its_engine(key, connections):
    client = FakeMetabase()
    REGISTRY[key]().build(client)
    assert set(client.connection_ids) == connections
    assert {client.engine_of(db_id) for db_id, _, _ in client.cards} == {
        engine for _, engine in connections}


# Маркеры диалекта, которых не бывает у другого движка в этом дашборде:
# `core.`/`mart.` — схема звезды PG; CH-функции и `hh.` — широкий факт ClickHouse.
_CH_MARKERS = ("count()", "countIf(", "countMerge(", "avgMerge(", "isNotNull(", "floor(")


def test_comparison_cards_send_each_dialect_to_its_own_connection():
    client = FakeMetabase()
    REGISTRY["comparison"]().build(client)
    for db_id, sql, name in client.cards:
        engine = client.engine_of(db_id)
        if engine == PG_ENGINE:
            assert any(m in sql for m in ("core.", "mart.")), name
            assert not any(m in sql for m in _CH_MARKERS), name
        elif engine == CH_ENGINE:
            assert "hh." in sql, name
            assert any(m in sql for m in _CH_MARKERS), name
            assert not any(m in sql for m in ("core.", "mart.")), name
        else:
            pytest.fail(f"{name}: неизвестное подключение {db_id}")


def test_overview_city_top_keeps_vacancies_without_city_in_the_same_bucket():
    """Обзор рынка группирует города тем же бакетом, что `mart.city_stats`.

    INNER JOIN терял вакансии без локации ДО ограничения топ-15, и сумма `vacancies`
    по карточке не сходилась со `source_stats`. Бакет обязан быть подписан доменной
    константой, а не NULL-строкой: иначе он неотличим от выпавших записей.
    """
    client = FakeMetabase()
    REGISTRY["overview"]().build(client)
    card_name = "Города (топ-15): вакансии, з/п, «Удалённо или гибрид» · ₽ (пересчёт по курсу)"
    sql = next(sql for _, sql, name in client.cards if name == card_name)
    assert "FROM core.vacancies v LEFT JOIN core.cities c ON c.id=v.city_id" in sql
    assert f"{NO_CITY_LABEL}') AS city" in sql
    assert f"GROUP BY coalesce(c.name, '{NO_CITY_LABEL}')" in sql


def test_overview_city_top_is_deterministic_on_equal_counts():
    """На равных `vacancies` 15-я строка не должна выбираться произвольно."""
    client = FakeMetabase()
    REGISTRY["overview"]().build(client)
    sql = next(sql for _, sql, name in client.cards
               if name.startswith("Города (топ-15):"))
    assert "ORDER BY vacancies DESC, city LIMIT 15" in sql


def test_overview_city_filter_uses_the_same_no_city_bucket():
    """Фильтр Город обязан доставать бакет «не указана», а не только строки с `c.name`."""
    client = FakeMetabase()
    REGISTRY["overview"]().build(client)
    total_sql = next(sql for _, sql, name in client.cards if name == "Всего вакансий")
    assert f"coalesce(c.name, '{NO_CITY_LABEL}') = {{{{city}}}}" in total_sql


def test_overview_city_filter_lists_the_whole_distribution_and_the_no_city_bucket():
    """Список фильтра — распределение до топ-15 карточки, а бакет доступен всегда."""
    client = FakeMetabase()
    REGISTRY["overview"]().build(client)
    assert len(client.sql_queries) == 1
    query = client.sql_queries[0]
    assert "LEFT JOIN core.cities c ON c.id=v.city_id" in query
    assert f"GROUP BY coalesce(c.name, '{NO_CITY_LABEL}')" in query
    assert "ORDER BY count(*) DESC, city LIMIT 40" in query
    city_param = next(p for p in client.parameters[0] if p["id"] == "p_city")
    assert city_param["values_source_config"]["values"][-1] == NO_CITY_LABEL


def test_city_cards_select_the_same_row_set():
    """P2.35: PG читает mart.city_stats, где отсутствующая локация — бакет `не указана`;
    CH обязан повторить этот coalesce. `WHERE isNotNull(city)` выбрасывал бакет (~19 %
    вакансий) и давал другой топ-15. Вторичная сортировка по `city` фиксирует границу
    топа на равных `vacancies` — иначе 15-я строка может разойтись между движками."""
    client = FakeMetabase()
    REGISTRY["comparison"]().build(client)
    cards = {name: (db_id, sql) for db_id, sql, name in client.cards}
    pg_id, pg_sql = cards["Города · Postgres · ₽ (пересчёт по курсу)"]
    ch_id, ch_sql = cards["Города · ClickHouse · ₽ (пересчёт по курсу)"]
    assert (client.engine_of(pg_id), client.engine_of(ch_id)) == (PG_ENGINE, CH_ENGINE)
    assert "FROM mart.city_stats" in pg_sql
    assert f"coalesce(v.city, '{NO_CITY_LABEL}')" in ch_sql
    assert "WHERE isNotNull(city)" not in ch_sql
    assert "ORDER BY vacancies DESC, city LIMIT 15" in pg_sql
    assert "ORDER BY vacancies DESC, city LIMIT 15" in ch_sql


# ─── Колонки карточек существуют в витринах (инцидент 09.08.2026) ────────────────
# Схемы переименовали зарплатные метрики в `*_rub`, а SQL карточек остался на старых
# именах: шесть карточек вернули бы «колонки нет» на живом Metabase. Юниты этого не
# ловили — страж выше проверяет ПОДПИСИ, а SQL исполняется только против БД.
# Здесь тот же вопрос решается статически: каждое зарплатное имя, которое карточка
# селектит, обязано встречаться хотя бы в одной schema.sql.
_SALARY_COL = re.compile(r"\b(?:avg|median|with)_salary\w*|\bavg_(?:min|max)\w*")
_SCHEMA_TEXT = "\n".join(
    p.read_text(encoding="utf-8")
    for p in (Path(__file__).resolve().parents[1] / "etl" / "sql").rglob("schema.sql"))


def _salary_columns(key: str) -> set[str]:
    """Зарплатные имена, которые селектит модуль дашборда (SQL живёт в нём строками)."""
    src = Path(inspect.getfile(REGISTRY[key])).read_text(encoding="utf-8")
    return set(_SALARY_COL.findall(src))


@pytest.mark.parametrize("key", sorted(REGISTRY))
def test_every_salary_column_a_card_selects_exists_in_some_mart(key):
    missing = sorted(c for c in _salary_columns(key) if c not in _SCHEMA_TEXT)
    assert missing == []
