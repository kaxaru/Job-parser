"""Airflow DAG: ETL вакансий HH в DWH — независимая цепочка на каждое хранилище.

Граф:  init_<t> -> load_<t> для каждого t в TARGETS
       (сейчас: postgres, clickhouse, mssql), затем один `verify_run`.

Цепочки между собой НЕ связаны: недоступный MS SQL валит только `init_mssql` и
`load_mssql`, Postgres и ClickHouse грузятся штатно. Это graceful degradation на
чужих сбоях (см. ../CLAUDE.md родителя). Раньше `init_schema` был ОДНОЙ таской на
все три бэкенда: `Pipeline.init_schema` идёт по адаптерам без try/except, а
`MSSQLWarehouse.init_schema` открывает настоящее соединение — поэтому не успевший
подняться MS SQL ронял init целиком, и обе оставшиеся load-таски получали
upstream_failed вместо загрузки.

Один запуск = один срез. Первая load-таска материализует `DATA_FILE` и `FX_FILE`
в неизменяемый снимок под `run_id` (`etl/snapshot.py`), остальные читают его же:
замена экспорта между задачами больше не может дать зелёный DAG на трёх разных
срезах. Финальная таска `verify_run` с `ALL_DONE` сверяет контрольные суммы снимка
и сводки трёх БД (число строк, sha256 набора id, зарплатные агрегаты); расхождение
красит прогон и называет движок. Цепочки загрузки от этой таски не зависят: она
только читает результат после них, поэтому отказ одного движка не отменяет другие.

Список бэкендов берётся из `etl.pipeline.TARGETS`: новый бэкенд в `REGISTRY`
появляется в графе сам, как и в CLI.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from airflow import DAG
from airflow.operators.python import PythonOperator
from airflow.utils.trigger_rule import TriggerRule

from etl.pipeline import TARGETS, build_pipeline
from etl.snapshot import load_pinned_target, verify_pinned_run


def init_target(target: str) -> None:
    """Схема ровно ОДНОГО хранилища — отказ движка не выходит за свою цепочку."""
    build_pipeline([target]).init_schema()


def load_target(target: str, run_id: str) -> None:
    """extract + transform + load ровно одного хранилища из снимка этого run_id."""
    load_pinned_target(target, run_id)


def verify_run(run_id: str) -> None:
    """Сверка контрольных сумм снимка и агрегатов всех трёх БД."""
    verify_pinned_run(run_id)


default_args = {
    "owner": "data-eng",
    "retries": 1,
    "retry_delay": timedelta(minutes=2),
    # без потолка зависшая заливка висела бы бесконечно, а retries=1 её просто повторил
    "execution_timeout": timedelta(minutes=30),
}

with DAG(
    dag_id="hh_etl",
    description="ETL вакансий HH: JSON -> Postgres + ClickHouse + MsSql",
    default_args=default_args,
    schedule="@daily",
    start_date=datetime(2024, 1, 1),
    catchup=False,
    # по одной таске за раз. Каждая load-таска делает СВОЙ extract+transform (процессы
    # Airflow изолированы, кэш `Pipeline.prepare` живёт внутри процесса), а вход —
    # JSON на ~480 МБ; три параллельных разбора держали бы три копии графа объектов
    # в памяти. Это именно сериализация, а не зависимость: падение одной цепочки
    # по-прежнему не отменяет остальные.
    max_active_tasks=1,
    dagrun_timeout=timedelta(hours=2),
    tags=["hh", "dwh", "etl"],
) as dag:
    loads = []
    for t in TARGETS:
        init = PythonOperator(
            task_id=f"init_{t}", python_callable=init_target, op_kwargs={"target": t}
        )
        load = PythonOperator(
            task_id=f"load_{t}", python_callable=load_target,
            op_kwargs={"target": t, "run_id": "{{ run_id }}"},
        )
        init >> load
        loads.append(load)

    verify = PythonOperator(
        task_id="verify_run",
        python_callable=verify_run,
        op_kwargs={"run_id": "{{ run_id }}"},
        # ALL_DONE, а не all_success: при упавшей загрузке задача обязана назвать
        # отсутствующий результат и оставить снимок для разбора, а не молча
        # превратиться в upstream_failed.
        trigger_rule=TriggerRule.ALL_DONE,
    )
    loads >> verify
