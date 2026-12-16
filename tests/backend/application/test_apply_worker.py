"""Тёплый воркер сервера: операция отклика переживает таймаут HTTP-клиента (P1.8).

Главный договор: таймаут ожидания НЕ отменяет операцию и НЕ разрешает второй клик.
Состояния операции различаются (pending / running / unknown), а повтор по operation_id
возвращает её состояние вместо новой отправки.
"""
import contextlib
import threading
import time
import types

import pytest

from hrwork.application.apply import autoclick, browser
from hrwork.application.apply import worker as apply_worker
from hrwork.application.apply.runtime import lock

pytestmark = pytest.mark.usefixtures("apply_defaults")


@pytest.fixture
def warm(monkeypatch):
    """Воркер без Playwright: браузер и личность сессии подменены заглушками."""
    monkeypatch.setattr(lock, "_single_instance", lambda **k: contextlib.nullcontext())
    monkeypatch.setattr(apply_worker, "_start_playwright",
                        lambda: types.SimpleNamespace(stop=lambda: None))
    monkeypatch.setattr(browser, "_launch",
                        lambda *a, **k: types.SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(browser, "_page", lambda ctx: object())
    monkeypatch.setattr(browser, "_session_state", lambda page: browser.LoginState.LOGGED_IN)
    monkeypatch.setattr(apply_worker.account_session, "verify_session", lambda: True)
    monkeypatch.setattr(autoclick, "_drain_pending", lambda *a, **k: 0)
    monkeypatch.setattr(apply_worker.ApplyWorker, "BROWSER_IDLE_TIMEOUT_S", 0.05)
    return monkeypatch


def _wait_idle(worker: apply_worker.ApplyWorker, timeout: float = 3.0) -> None:
    deadline = time.time() + timeout
    while worker._thread is not None and time.time() < deadline:
        time.sleep(0.01)
    assert worker._thread is None


def _fake_apply(monkeypatch, result: dict, calls: list[str] | None = None):
    def fake(page, vid, url, cover, name="", employer=""):
        if calls is not None:
            calls.append(str(vid))
        return dict(result)
    monkeypatch.setattr(autoclick, "_apply_one_vacancy", fake)


def test_same_operation_id_returns_the_recorded_result_without_second_click(warm):
    calls: list[str] = []
    _fake_apply(warm, {"status": "applied", "letter": False}, calls)
    worker = apply_worker.ApplyWorker(headless=True)

    first = worker.submit("1", "https://hh.ru/vacancy/1", "письмо", "Вакансия",
                          operation_id="op-1")
    second = worker.submit("1", "https://hh.ru/vacancy/1", "письмо", "Вакансия",
                           operation_id="op-1")

    assert first == {"status": "applied", "letter": False, "operation_id": "op-1"}
    assert second == first
    assert calls == ["1"]
    _wait_idle(worker)


def test_missing_operation_id_falls_back_to_the_vacancy_key(warm):
    """Старый клиент не шлёт operation_id: ключом становится id вакансии."""
    calls: list[str] = []
    _fake_apply(warm, {"status": "applied", "letter": False}, calls)
    worker = apply_worker.ApplyWorker(headless=True)

    first = worker.submit("77", "u", "c", "n")
    second = worker.submit("77", "u", "c", "n")

    assert first["operation_id"] == "77"
    assert second == first
    assert calls == ["77"]
    _wait_idle(worker)


def test_started_operation_reports_running_and_does_not_click_twice(warm):
    calls: list[str] = []
    started = threading.Event()
    release = threading.Event()

    def fake(page, vid, url, cover, name="", employer=""):
        calls.append(str(vid))
        started.set()
        assert release.wait(timeout=5)
        return {"status": "applied", "letter": False}

    warm.setattr(autoclick, "_apply_one_vacancy", fake)
    warm.setattr(apply_worker.ApplyWorker, "RESULT_WAIT_TIMEOUT_S", 2)
    worker = apply_worker.ApplyWorker(headless=True)
    first: list[dict] = []

    thread = threading.Thread(
        target=lambda: first.append(worker.submit("1", "u", "c", "n", operation_id="op-1")))
    thread.start()
    assert started.wait(timeout=2)

    # Другой operation_id на ту же вакансию: операция уже начата — второй клик не нужен.
    second = worker.submit("1", "u", "c", "n", operation_id="op-2")

    assert second == {"status": "running", "operation_id": "op-1", "letter": False}
    release.set()
    thread.join(timeout=2)
    assert first == [{"status": "applied", "letter": False, "operation_id": "op-1"}]
    assert calls == ["1"]
    _wait_idle(worker)


def test_client_timeout_reports_unknown_and_retry_returns_the_same_operation(warm):
    calls: list[str] = []
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def fake(page, vid, url, cover, name="", employer=""):
        calls.append(str(vid))
        started.set()
        assert release.wait(timeout=5)
        finished.set()
        return {"status": "applied", "letter": False}

    warm.setattr(autoclick, "_apply_one_vacancy", fake)
    warm.setattr(apply_worker.ApplyWorker, "RESULT_WAIT_TIMEOUT_S", 0.05)
    worker = apply_worker.ApplyWorker(headless=True)

    first = worker.submit("1", "u", "c", "n", operation_id="op-1")
    assert started.is_set()
    assert first == {"status": "unknown", "operation_id": "op-1", "letter": False}

    # Повтор по тому же ключу — это вопрос о состоянии, а не вторая постановка в очередь.
    second = worker.submit("1", "u", "c", "n", operation_id="op-1")
    assert second == {"status": "running", "operation_id": "op-1", "letter": False}

    release.set()
    assert finished.wait(timeout=2)
    third = second
    deadline = time.time() + 2
    while time.time() < deadline:
        third = worker.submit("1", "u", "c", "n", operation_id="op-1")
        if third["status"] == "applied":
            break
        time.sleep(0.01)

    assert third == {"status": "applied", "letter": False, "operation_id": "op-1"}
    assert calls == ["1"]
    _wait_idle(worker)


def test_unconfirmed_result_blocks_a_new_operation_id_for_the_same_vacancy(warm):
    """Клик мог уйти: новый ключ операции не должен превратиться во вторую отправку."""
    calls: list[str] = []
    _fake_apply(warm, {"status": "unconfirmed", "letter": False}, calls)
    worker = apply_worker.ApplyWorker(headless=True)

    first = worker.submit("1", "u", "c", "n", operation_id="op-1")
    second = worker.submit("1", "u", "c", "n", operation_id="op-2")

    assert first == {"status": "unconfirmed", "letter": False, "operation_id": "op-1"}
    assert second == first
    assert calls == ["1"]
    _wait_idle(worker)


def test_operation_that_never_started_times_out_as_pending(warm):
    """Ожидание и неизвестный результат — разные состояния: клика ещё не было."""
    warm.setattr(apply_worker.ApplyWorker, "RESULT_WAIT_TIMEOUT_S", 0.05)
    worker = apply_worker.ApplyWorker(headless=True)
    warm.setattr(worker, "_ensure_thread", lambda: None)

    first = worker.submit("1", "u", "c", "n", operation_id="op-1")
    second = worker.submit("1", "u", "c", "n", operation_id="op-2")

    assert first == {"status": "pending", "operation_id": "op-1", "letter": False}
    assert second == first
    worker._drain("error")            # убрать задание из очереди после проверки


def test_captcha_stops_the_browser_run_before_the_next_queued_click(warm):
    calls: list[str] = []
    started = threading.Event()
    release = threading.Event()

    def fake(page, vid, url, cover, name="", employer=""):
        calls.append(str(vid))
        started.set()
        assert release.wait(timeout=5)
        return {"status": "captcha", "letter": False}

    warm.setattr(autoclick, "_apply_one_vacancy", fake)
    worker = apply_worker.ApplyWorker(headless=True)
    first: list[dict] = []
    second: list[dict] = []

    thread = threading.Thread(
        target=lambda: first.append(worker.submit("1", "u1", "c", "n", operation_id="op-1")))
    thread.start()
    assert started.wait(timeout=2)
    other = threading.Thread(
        target=lambda: second.append(worker.submit("2", "u2", "c", "n", operation_id="op-2")))
    other.start()
    deadline = time.time() + 2
    while worker._q.qsize() == 0 and time.time() < deadline:
        time.sleep(0.01)
    assert worker._q.qsize() == 1, "вторая операция должна ждать в очереди"
    release.set()
    thread.join(timeout=3)
    other.join(timeout=3)

    assert first == [{"status": "captcha", "letter": False, "operation_id": "op-1"}]
    assert second == [{"status": "captcha", "letter": False, "operation_id": "op-2"}]
    assert calls == ["1"]            # под капчей вторую карточку не открывали
    _wait_idle(worker)


@pytest.mark.parametrize("outcome, drains", [
    ("captcha", 0),         # HH просит проверку: следующие клики только вредят
    ("unconfirmed", 0),     # клик мог уйти: повторный дренаж — второй отклик
    ("applied", 1),         # здоровый исход: очередь ленты дожимаем
    ("skip", 1),            # архивы/внешние сайты: очередь дожимаем
])
def test_queue_drain_is_skipped_for_captcha_and_unknown_outcome(warm, outcome, drains):
    drained: list[str] = []
    warm.setattr(autoclick, "_apply_one_vacancy",
                 lambda *a, **k: {"status": outcome, "letter": False})
    warm.setattr(autoclick, "_drain_pending",
                 lambda *a, **k: drained.append("drain") or 0)
    worker = apply_worker.ApplyWorker(headless=True)

    result = worker.submit("1", "u", "c", "n", operation_id="op-1")
    assert result["status"] == outcome
    _wait_idle(worker)
    assert len(drained) == drains
