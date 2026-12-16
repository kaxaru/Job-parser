"""Один снимок на запуск Airflow: данные, курсы, контрольные суммы и сводки трёх БД.

Фикстура ниже — временные файлы, а не боевые `data/*.json`: прогон не должен ни читать
родительский кеш, ни трогать живые хранилища. Курсы намеренно синтетические.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from etl import snapshot as snap_mod
from etl.config import Settings
from etl.pipeline import TARGETS, Pipeline
from etl.snapshot import ensure_snapshot, load_pinned_target, verify_pinned_run
from etl.source import JsonSource
from etl.warehouse import FactSummary
from etl.warehouse.base import summarize

pytestmark = pytest.mark.unit

RUN_ID = "scheduled__2026-12-16T00:00:00+00:00"
DATA = '[{"id": "1", "name": "Python", "area": {"name": "Москва"}}]'
DATA_SHA = "dc23118f4e6428b110c6018c4ae3504fa1f8ea3461062dd94a08f4db44751c77"
FX = '{"rates": {"RUB": 100.0, "USD": 1.0}}'
FX_SHA = "ebdea76d1a31fbddcbe1dc76f75e4cc5c7bfe943b42b9cea652f460715f97fab"
REPLACED = '[{"id": "999", "name": "Qa", "area": {"name": "Казань"}}]'


class FakeWarehouse:
    """Хранилище в памяти: сводка считается тем же `summarize`, что и у продуктовых адаптеров."""

    def __init__(self, name: str):
        self.name = name
        self.rows = []

    def init_schema(self) -> None:
        pass

    def load(self, vacancies) -> int:
        self.rows = list(vacancies)
        return len(self.rows)

    def count(self) -> int:
        return len(self.rows)

    def summary(self) -> FactSummary:
        return summarize(self.rows)


@pytest.fixture
def cfg(tmp_path: Path) -> Settings:
    live = tmp_path / "live.json"
    live.write_text(DATA, encoding="utf-8")
    fx = tmp_path / "fx.json"
    fx.write_text(FX, encoding="utf-8")
    return Settings(data_file=live, fx_file=fx, snapshot_dir=tmp_path / "snapshots")


@pytest.fixture
def warehouses() -> dict[str, FakeWarehouse]:
    return {target: FakeWarehouse(target) for target in TARGETS}


@pytest.fixture
def pinned_build(monkeypatch, warehouses):
    def fake_build(targets, cfg):
        return Pipeline(
            JsonSource(cfg.data_file),
            [warehouses[targets[0]]],
            fx_file=cfg.fx_file,
        )

    monkeypatch.setattr(snap_mod, "build_pipeline", fake_build)
    return warehouses


def test_snapshot_records_the_sha256_of_both_inputs(cfg):
    # Литералы посчитаны по содержимому фикстуры ДО прогона: снимок обязан привязываться
    # к байтам входа, а не к «файл существует».
    snap = ensure_snapshot(RUN_ID, cfg)
    assert (snap.data_sha256, snap.fx_sha256) == (DATA_SHA, FX_SHA)
    assert snap.data_file.read_text(encoding="utf-8") == DATA
    assert snap.fx_file.read_text(encoding="utf-8") == FX
    manifest = json.loads((snap.directory / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["run_id"] == RUN_ID
    assert manifest["data_sha256"] == DATA_SHA


def test_export_replaced_after_the_first_load_does_not_change_the_snapshot(cfg):
    # Ровно инцидент из backlog: задачи идут последовательно, хост меняет экспорт между
    # ними. Второй вызов обязан вернуть ПЕРВЫЙ срез, иначе три БД загрузятся из разных.
    ensure_snapshot(RUN_ID, cfg)
    cfg.data_file.write_text(REPLACED, encoding="utf-8")
    cfg.fx_file.write_text('{"rates": {"RUB": 1.0}}', encoding="utf-8")
    second = ensure_snapshot(RUN_ID, cfg)
    assert (second.data_sha256, second.fx_sha256) == (DATA_SHA, FX_SHA)
    assert second.data_file.read_text(encoding="utf-8") == DATA


@pytest.mark.parametrize("filename, replacement", [
    ("data.json", DATA.replace("Python", "Golang")),
    ("fx.json", FX.replace("100.0", "101.0")),
])
def test_same_size_corruption_stops_before_load(cfg, filename, replacement):
    snapshot = ensure_snapshot(RUN_ID, cfg)
    (snapshot.directory / filename).write_text(replacement, encoding="utf-8")
    with pytest.raises(RuntimeError, match="sha256"):
        ensure_snapshot(RUN_ID, cfg)


def test_missing_fx_is_pinned_as_absence_not_as_a_later_file(cfg):
    cfg.fx_file.unlink()
    snap = ensure_snapshot(RUN_ID, cfg)
    assert snap.fx_sha256 is None
    assert not snap.fx_file.exists()
    # Файл появился уже после первой таски — снимок не должен его подхватить.
    cfg.fx_file.write_text(FX, encoding="utf-8")
    again = ensure_snapshot(RUN_ID, cfg)
    assert again.fx_sha256 is None
    assert not again.fx_file.exists()


def test_three_targets_load_the_same_slice_and_the_run_verifies(cfg, pinned_build, warehouses):
    load_pinned_target("postgres", RUN_ID, cfg)
    cfg.data_file.write_text(REPLACED, encoding="utf-8")   # подмена между задачами
    load_pinned_target("clickhouse", RUN_ID, cfg)
    load_pinned_target("mssql", RUN_ID, cfg)
    snap = ensure_snapshot(RUN_ID, cfg)

    verify_pinned_run(RUN_ID, cfg, warehouses=warehouses)
    assert not snap.directory.exists()


def test_verify_names_a_task_that_loaded_a_different_snapshot(cfg, pinned_build, warehouses):
    for target in TARGETS:
        load_pinned_target(target, RUN_ID, cfg)
    snap = ensure_snapshot(RUN_ID, cfg)
    result = snap.directory / "result-postgres.json"
    payload = json.loads(result.read_text(encoding="utf-8"))
    payload["data_sha256"] = "0" * 64
    result.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(RuntimeError, match="разные снимки у postgres"):
        verify_pinned_run(RUN_ID, cfg, warehouses=warehouses)
    assert snap.directory.exists()      # упавшая сверка оставляет снимок для разбора


def test_verify_names_a_backend_whose_fact_no_longer_matches(cfg, pinned_build, warehouses):
    for target in TARGETS:
        load_pinned_target(target, RUN_ID, cfg)
    warehouses["mssql"].rows = []

    with pytest.raises(RuntimeError, match="сводка не совпала у mssql"):
        verify_pinned_run(RUN_ID, cfg, warehouses=warehouses)


def test_verify_refuses_to_call_a_partial_run_green(cfg, pinned_build):
    load_pinned_target("postgres", RUN_ID, cfg)
    with pytest.raises(RuntimeError, match="не загружены clickhouse, mssql"):
        verify_pinned_run(RUN_ID, cfg, warehouses={})


def test_snapshot_is_removed_only_after_successful_verification(cfg, pinned_build, warehouses):
    for target in TARGETS:
        load_pinned_target(target, RUN_ID, cfg)
    snap = ensure_snapshot(RUN_ID, cfg)
    verify_pinned_run(RUN_ID, cfg, warehouses=warehouses)
    assert not snap.directory.exists()
    assert [p.name for p in cfg.snapshot_dir.glob(".verified-*.json")] == [
        f".verified-{snap.directory.name}.json"
    ]


def test_verify_retry_after_success_does_not_need_the_deleted_snapshot(cfg, pinned_build, warehouses):
    for target in TARGETS:
        load_pinned_target(target, RUN_ID, cfg)
    verify_pinned_run(RUN_ID, cfg, warehouses=warehouses)   # удалил снимок и оставил маркер
    verify_pinned_run(RUN_ID, cfg)                           # ни снимка, ни настроек БД не нужно
