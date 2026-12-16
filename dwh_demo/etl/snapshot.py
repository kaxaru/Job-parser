"""Снимок входа на запуск Airflow: один run_id — одни байты данных и курсов.

Каждая load-таска в отдельном процессе Airflow. Пока они читали `DATA_FILE`/`FX_FILE`
напрямую, замена экспорта между тасками давала зелёный DAG на трёх РАЗНЫХ срезах:
`Pipeline._verify` сверяет каждый движок сам с собой и такого расхождения не видит.
Первая таска здесь материализует файлы в каталог, привязанный к `run_id`, остальные
читают уже его; финальная таска сверяет контрольные суммы снимка и сводки всех трёх БД.

Снимок неизменяем: повторный вызов для того же `run_id` возвращает первый срез, даже
если исходный экспорт уже перезаписан. Это и есть предмет проверки, а не оптимизация.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .config import Settings
from .pipeline import TARGETS, build_pipeline, log, log_error, make_warehouse
from .warehouse import Warehouse
from .warehouse.base import FactSummary, summarize

MANIFEST = "manifest.json"
_CHUNK = 1024 * 1024
_LOCK_TIMEOUT = 120.0
_LOCK_POLL = 0.2
_UNSAFE = re.compile(r"[^A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class Snapshot:
    run_id: str
    directory: Path
    data_file: Path
    fx_file: Path
    data_sha256: str
    fx_sha256: str | None


@dataclass(frozen=True)
class RunResult:
    """Что одна load-таска загрузила и что фактически лежит в её хранилище."""

    target: str
    data_sha256: str
    fx_sha256: str | None
    expected: FactSummary
    observed: FactSummary


def _snapshot_name(run_id: str) -> str:
    """Безопасное имя каталога: run_id может содержать `:`, `+`, `/` и пробелы."""
    safe = _UNSAFE.sub("_", run_id).strip("._-")[:80] or "run"
    digest = hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:12]
    return f"{safe}-{digest}"


def _snapshot_dir(run_id: str, root: Path) -> Path:
    return root / _snapshot_name(run_id)


def _copy_and_hash(src: Path, dst: Path) -> tuple[str, int]:
    """Скопировать файл и посчитать sha256 в один проход (без чтения в память целиком)."""
    digest = hashlib.sha256()
    size = 0
    with src.open("rb") as fsrc, dst.open("wb") as fdst:
        while chunk := fsrc.read(_CHUNK):
            digest.update(chunk)
            fdst.write(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Атомарная запись (tmp + replace): читатель не увидит половину JSON."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)


def _read_json(path: Path) -> Any:
    """Чужой файл — внешняя граница; форму проверяет вызывающий."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise RuntimeError(f"снимок {path} не прочитан ({e})") from e


def _text_field(raw: Mapping[Any, Any], key: str, where: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str):
        raise RuntimeError(f"{where}: поле {key!r} отсутствует или не строка")
    return value


def _int_field(raw: Mapping[Any, Any], key: str, where: str) -> int:
    value = raw.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise RuntimeError(f"{where}: поле {key!r} отсутствует или не целое")
    return value


def _optional_text_field(raw: Mapping[Any, Any], key: str, where: str) -> str | None:
    value = raw.get(key)
    if value is not None and not isinstance(value, str):
        raise RuntimeError(f"{where}: поле {key!r} не строка и не null")
    return value


def _verify_digest(path: Path, expected: str) -> None:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(_CHUNK):
            digest.update(chunk)
    if digest.hexdigest() != expected:
        raise RuntimeError(f"{path}: sha256 не совпадает с manifest")


def _open_snapshot(run_id: str, root: Path) -> Snapshot:
    """Прочитать готовый снимок и проверить, что файлы не подменили после записи."""
    directory = _snapshot_dir(run_id, root)
    where = f"снимок run_id={run_id}"
    raw = _read_json(directory / MANIFEST)
    if not isinstance(raw, dict):
        raise RuntimeError(f"{where}: manifest не объект")
    if raw.get("run_id") != run_id:
        raise RuntimeError(f"{where}: manifest относится к другому run_id")
    data_sha = _text_field(raw, "data_sha256", where)
    fx_sha = _optional_text_field(raw, "fx_sha256", where)
    data_bytes = _int_field(raw, "data_bytes", where)
    fx_bytes = raw.get("fx_bytes")
    if fx_bytes is not None and (not isinstance(fx_bytes, int) or isinstance(fx_bytes, bool)):
        raise RuntimeError(f"{where}: поле 'fx_bytes' не целое")
    data_file = directory / "data.json"
    fx_file = directory / "fx.json"
    try:
        if data_file.stat().st_size != data_bytes:
            raise RuntimeError(f"{where}: размер data.json не совпал с manifest")
        _verify_digest(data_file, data_sha)
        if fx_sha is None:
            if fx_file.exists():
                raise RuntimeError(f"{where}: fx отмечен отсутствующим, но файл есть")
        elif not fx_file.exists() or fx_file.stat().st_size != fx_bytes:
            raise RuntimeError(f"{where}: размер fx.json не совпал с manifest")
        else:
            _verify_digest(fx_file, fx_sha)
    except OSError as e:
        raise RuntimeError(f"{where}: файлы снимка повреждены ({e})") from e
    return Snapshot(
        run_id=run_id,
        directory=directory,
        data_file=data_file,
        fx_file=fx_file,
        data_sha256=data_sha,
        fx_sha256=fx_sha,
    )


def ensure_snapshot(run_id: str, cfg: Settings) -> Snapshot:
    """Вернуть снимок run_id, материализовав его при первом обращении.

    Пока снимок создаётся, соседняя таска ждёт manifest. Ждать долго нельзя: если
    создатель умер, ошибка должна назвать run_id, а не висеть до execution_timeout.
    """
    directory = _snapshot_dir(run_id, cfg.snapshot_dir)
    manifest = directory / MANIFEST
    if manifest.exists():
        return _open_snapshot(run_id, cfg.snapshot_dir)
    directory.mkdir(parents=True, exist_ok=True)
    lock = directory / ".lock"
    deadline = time.monotonic() + _LOCK_TIMEOUT
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if manifest.exists():
                return _open_snapshot(run_id, cfg.snapshot_dir)
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"снимок run_id={run_id} не создан за {_LOCK_TIMEOUT:.0f} с: "
                    f"держится lock {lock}"
                ) from None
            time.sleep(_LOCK_POLL)
            continue
        try:
            if manifest.exists():
                return _open_snapshot(run_id, cfg.snapshot_dir)
            return _materialize(run_id, cfg, directory)
        finally:
            os.close(fd)
            lock.unlink(missing_ok=True)


def _materialize(run_id: str, cfg: Settings, directory: Path) -> Snapshot:
    """Скопировать вход и курсы под run_id; manifest пишется последним, как признак готовности."""
    data_file = directory / "data.json"
    fx_file = directory / "fx.json"
    manifest = directory / MANIFEST
    for stale in (data_file, fx_file, manifest):
        stale.unlink(missing_ok=True)
    tmp_data = directory / f".data.{os.getpid()}.tmp"
    tmp_fx = directory / f".fx.{os.getpid()}.tmp"
    try:
        data_sha, data_bytes = _copy_and_hash(cfg.data_file, tmp_data)
        os.replace(tmp_data, data_file)
        if cfg.fx_file.exists():
            fx_sha, fx_bytes = _copy_and_hash(cfg.fx_file, tmp_fx)
            os.replace(tmp_fx, fx_file)
        else:
            # Курсы — чужие данные: их отсутствие не роняет прогон, но должно быть
            # закреплено за снимком так же, как их наличие. Иначе вторая таска
            # подхватила бы файл, появившийся между задачами.
            fx_sha, fx_bytes = None, None
        _write_json(manifest, {
            "run_id": run_id,
            "data_sha256": data_sha,
            "fx_sha256": fx_sha,
            "data_bytes": data_bytes,
            "fx_bytes": fx_bytes,
        })
        return Snapshot(
            run_id=run_id,
            directory=directory,
            data_file=data_file,
            fx_file=fx_file,
            data_sha256=data_sha,
            fx_sha256=fx_sha,
        )
    finally:
        tmp_data.unlink(missing_ok=True)
        tmp_fx.unlink(missing_ok=True)


def _result_path(snapshot: Snapshot, target: str) -> Path:
    return snapshot.directory / f"result-{target}.json"


def _marker_path(run_id: str, root: Path) -> Path:
    """Признак успешной сверки: после удаления снимка ретрай verify не должен падать.

    Лежит рядом со снимком (крошечный JSON), а не внутри: каталог снимка удаляется
    на успехе, а маркер переживает до следующего запуска этой же таски.
    """
    return root / f".verified-{_snapshot_name(run_id)}.json"


def _summary_from_json(raw: object, where: str) -> FactSummary:
    if not isinstance(raw, dict):
        raise RuntimeError(f"{where}: сводка не объект")
    try:
        return FactSummary(
            rows=int(raw["rows"]),
            ids_sha256=str(raw["ids_sha256"]),
            with_salary_rub=int(raw["with_salary_rub"]),
            salary_min_rub_sum=int(raw["salary_min_rub_sum"]),
            salary_max_rub_sum=int(raw["salary_max_rub_sum"]),
            remote_count=int(raw["remote_count"]),
        )
    except (KeyError, TypeError, ValueError) as e:
        raise RuntimeError(f"{where}: битая сводка ({e})") from e


def _write_result(snapshot: Snapshot, result: RunResult) -> None:
    _write_json(_result_path(snapshot, result.target), {
        "target": result.target,
        "data_sha256": result.data_sha256,
        "fx_sha256": result.fx_sha256,
        "expected": result.expected.as_dict(),
        "observed": result.observed.as_dict(),
    })


def _read_result(snapshot: Snapshot, target: str) -> RunResult:
    path = _result_path(snapshot, target)
    where = f"результат {target}"
    raw = _read_json(path)
    if not isinstance(raw, dict):
        raise RuntimeError(f"{where}: файл не объект")
    if raw.get("target") != target:
        raise RuntimeError(f"{where}: файл относится к другому движку")
    return RunResult(
        target=target,
        data_sha256=_text_field(raw, "data_sha256", where),
        fx_sha256=_optional_text_field(raw, "fx_sha256", where),
        expected=_summary_from_json(raw.get("expected"), where),
        observed=_summary_from_json(raw.get("observed"), where),
    )


def _clear_result(snapshot: Snapshot, target: str) -> None:
    """Снять прошлую удачную отметку перед повторной загрузкой.

    Иначе ретрай, упавший после TRUNCATE, оставил бы на диске зелёный результат
    предыдущей попытки, и финальная сверка читала бы его как текущее состояние.
    """
    _result_path(snapshot, target).unlink(missing_ok=True)


def load_pinned_target(target: str, run_id: str, cfg: Settings | None = None) -> None:
    """Загрузить ОДИН движок из снимка run_id и записать его сводку для финальной сверки."""
    cfg = cfg or Settings.from_env()
    # Повторная загрузка таски делает прежнюю сверку недействительной: снимок мог быть
    # пересоздан из нового экспорта, и старый зелёный маркер иначе скрыл бы расхождение.
    _marker_path(run_id, cfg.snapshot_dir).unlink(missing_ok=True)
    snapshot = ensure_snapshot(run_id, cfg)
    _clear_result(snapshot, target)
    pinned = replace(cfg, data_file=snapshot.data_file, fx_file=snapshot.fx_file)
    pipeline = build_pipeline([target], pinned)
    pipeline.load()
    expected = summarize(pipeline.prepare())
    observed = pipeline.warehouses[0].summary()
    if observed != expected:
        log_error(
            f"[{target}] сводка факта не совпала со снимком run_id={run_id}: "
            f"prepare={expected.as_dict()}, в факте={observed.as_dict()}"
        )
        raise RuntimeError(f"{target}: факт не соответствует снимку run_id={run_id}")
    _write_result(snapshot, RunResult(
        target=target,
        data_sha256=snapshot.data_sha256,
        fx_sha256=snapshot.fx_sha256,
        expected=expected,
        observed=observed,
    ))
    log(
        f"[{target}] snapshot run_id={run_id}: data={snapshot.data_sha256[:12]} "
        f"fx={fx_digest(snapshot)}, rows={expected.rows}"
    )


def fx_digest(snapshot: Snapshot) -> str:
    """Короткая отметка курсов для лога: `none`, если кеша не было."""
    return snapshot.fx_sha256[:12] if snapshot.fx_sha256 else "none"


def verify_pinned_run(
    run_id: str,
    cfg: Settings | None = None,
    warehouses: Mapping[str, Warehouse] | None = None,
) -> None:
    """Сверить три БД между собой и со снимком; удалить снимок только после успеха.

    `warehouses` инжектируется тестом; в Airflow адаптеры собираются из настроек.
    """
    cfg = cfg or Settings.from_env()
    marker = _marker_path(run_id, cfg.snapshot_dir)
    if marker.exists():
        # Ретрай verify после успеха: снимок уже удалён, повторно БД не читаем.
        _remove_snapshot(_snapshot_dir(run_id, cfg.snapshot_dir))
        log(f"verify snapshot run_id={run_id}: уже сверен, повтор не нужен")
        return
    snapshot = _open_snapshot(run_id, cfg.snapshot_dir)
    where = f"run_id={run_id}"
    missing = [t for t in TARGETS if not _result_path(snapshot, t).exists()]
    if missing:
        log_error(f"{where}: нет результата загрузки для {missing} — сверка невозможна")
        raise RuntimeError(f"{where}: не загружены {', '.join(missing)}")
    results = {t: _read_result(snapshot, t) for t in TARGETS}

    wrong_snapshot = [
        t for t, r in results.items()
        if (r.data_sha256, r.fx_sha256) != (snapshot.data_sha256, snapshot.fx_sha256)
    ]
    if wrong_snapshot:
        log_error(
            f"{where}: задачи читали РАЗНЫЕ снимки: {wrong_snapshot}; "
            f"manifest data={snapshot.data_sha256[:12]} fx={fx_digest(snapshot)}"
        )
        raise RuntimeError(f"{where}: разные снимки у {', '.join(wrong_snapshot)}")

    expected: dict[str, FactSummary] = {t: r.expected for t, r in results.items()}
    if len(set(expected.values())) != 1:
        log_error(f"{where}: задачи подготовили разные срезы: "
                  f"{ {t: s.as_dict() for t, s in expected.items()} }")
        raise RuntimeError(f"{where}: подготовленные срезы различаются")

    live = warehouses or {t: make_warehouse(t, cfg) for t in TARGETS}
    absent = [t for t in TARGETS if t not in live]
    if absent:
        raise RuntimeError(f"{where}: не переданы хранилища {', '.join(absent)}")
    observed: dict[str, FactSummary] = {}
    errors: dict[str, str] = {}
    for target in TARGETS:
        try:
            observed[target] = live[target].summary()
        except Exception as e:  # внешний движок: отказ называем, а не глотаем
            errors[target] = str(e)
    if errors:
        log_error(f"{where}: сводка факта недоступна: {errors}")
        raise RuntimeError(f"{where}: не прочитан факт {', '.join(errors)}")

    per_target = [t for t in TARGETS if observed[t] != expected[t]]
    if per_target:
        log_error(
            f"{where}: факт расходится со снимком: "
            f"{ {t: observed[t].as_dict() for t in per_target} }"
        )
        raise RuntimeError(f"{where}: сводка не совпала у {', '.join(per_target)}")
    if len(set(observed.values())) != 1:
        log_error(f"{where}: три БД загрузили разные срезы: "
                  f"{ {t: s.as_dict() for t, s in observed.items()} }")
        raise RuntimeError(f"{where}: БД разошлись по сводке")

    fact = expected[TARGETS[0]]
    log(
        f"verify snapshot {where}: data={snapshot.data_sha256[:12]} "
        f"fx={fx_digest(snapshot)} rows={fact.rows} ids={fact.ids_sha256[:12]} "
        f"targets={list(TARGETS)}"
    )
    _write_json(marker, {
        "run_id": run_id,
        "data_sha256": snapshot.data_sha256,
        "fx_sha256": snapshot.fx_sha256,
        "rows": fact.rows,
    })
    _remove_snapshot(snapshot.directory)


def _remove_snapshot(directory: Path) -> None:
    """Снимок нужен только до успешной сверки; упавшая сверка оставляет его для разбора."""
    if not directory.exists():
        return
    try:
        shutil.rmtree(directory)
    except OSError as e:
        log(f"снимок {directory} не удалён ({e}) — разобрать вручную")
