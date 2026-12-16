"""Тёплый воркер откликов для сервера ленты: один браузер на серию кликов.

Вынесено из `autoclick.py` (аудит 22.09.2026, §5). Потребитель — `presentation/server.py`
(`/api/apply`); отклик выполняет `autoclick._apply_one_vacancy` и очередь дожимает
`autoclick._drain_pending` — поэтому модуль зависит от `autoclick`, обратной стрелки нет.

Проблема наивного /api/apply: каждый клик поднимал НОВЫЙ браузер (старт + DDoS-Guard
+ логин) и закрывал — медленно и расточительно. Воркер держит ОДИН браузер в выделенном
потоке (Playwright sync НЕ потокобезопасен — работаем из одного потока), переиспользует
его между кликами, а по простою BROWSER_IDLE_TIMEOUT_S закрывает и отпускает lock (чтобы
не блокировать крон). Запросы шлют задания в очередь и ждут результат.

ОПЕРАЦИЯ, А НЕ «ЗАПРОС» (P1.8). У каждого отклика есть стабильный `operation_id`.
Состояния операции: PENDING (принята, ждёт браузер) -> RUNNING (клик начат) -> DONE
(есть результат). Таймаут ожидания HTTP-потока НЕ отменяет операцию и НЕ разрешает
повтор: запрос с тем же `operation_id` (или с тем же id вакансии, пока её операция
не завершена) возвращает ЕЁ состояние, а второй клик в HH не ставится. Иначе таймаут
600 с после реального клика превращался бы во второй отклик тому же работодателю.
"""
import contextlib
import queue
import threading
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from hrwork.application.apply import account_session, autoclick, browser
from hrwork.application.apply.outcome import ApplyOutcome, TransportStatus
from hrwork.application.apply.runtime import lock
from hrwork.application.apply.runtime.quota import DAILY_CAP_DEFAULT
from hrwork.config import log


def _start_playwright() -> Any:
    """Запуск Playwright, вынесен для тестируемости (мокается в тестах воркера)."""
    from playwright.sync_api import sync_playwright
    return sync_playwright().start()


class _OperationState(Enum):
    PENDING = "pending"   # в очереди воркера, _apply_one_vacancy ещё не звали
    RUNNING = "running"   # отклик начат: результат может быть неизвестен даже при таймауте
    DONE = "done"         # результат есть и не изменится


@dataclass
class _Operation:
    """Одна попытка отклика, которую можно найти по operation_id после таймаута клиента."""
    op_id: str
    vid: str
    state: _OperationState = _OperationState.PENDING
    result: dict[str, Any] | None = None
    done: threading.Event = field(default_factory=threading.Event)


class ApplyWorker:
    # Именованные интервалы: не менять значения без замера (P2.6). Первые два — про
    # жизненный цикл браузера, второй — про ожидание HTTP-потока клиента ленты.
    BROWSER_IDLE_TIMEOUT_S = 300   # сек без кликов -> закрыть браузер, отпустить lock
    RESULT_WAIT_TIMEOUT_S = 600    # предохранитель: submit не виснет вечно
    LOCK_WAIT_RETRIES = 2          # короткий ретрай: транзиентный lock освободится сам
    LOCK_WAIT_S = 15               # длинный крон-батч не переждать в HTTP-запросе
    # Исходы, после которых путь отклика НЕ дренажируем очередь ленты: клик мог уйти
    # (unconfirmed) либо HH требует проверки (captcha). Дренаж здесь — новые клики в стену.
    NO_DRAIN_OUTCOMES = frozenset({ApplyOutcome.CAPTCHA.code, ApplyOutcome.UNCONFIRMED.code})
    # Исходы, после которых НОВЫЙ operation_id на ту же вакансию не получает новую попытку:
    # клик мог уйти, а сверка ещё не подтвердила его. Captcha сюда не входит: она не
    # отправляет отклик, и после ручного прохождения проверки вакансию можно запросить снова
    # (тот же operation_id при этом всё равно вернёт свой прежний результат).
    RETRY_BLOCKING_OUTCOMES = frozenset({ApplyOutcome.UNCONFIRMED.code})

    def __init__(self, headless: bool = True):
        self._q: queue.Queue[Any] = queue.Queue()
        self._ops: dict[str, _Operation] = {}
        self._ops_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._headless = headless

    def submit(self, vid: str, url: str, cover: str, name: str = "",
               employer: str = "", operation_id: str = "") -> dict[str, Any]:
        """Поставить отклик в очередь и дождаться результата (блокирует поток запроса).

        `operation_id` — стабильный идентификатор попытки от клиента. Повтор с тем же id
        (в том числе после таймаута) возвращает состояние УЖЕ существующей операции, а не
        ставит второй клик. Пустой id — совместимость со старым клиентом: ключом становится
        id вакансии, что тоже запрещает дубль, пока её операция не завершена.
        `employer` опционален и нужен только журналу (см. `autoclick._apply_one_vacancy`)."""
        vid = str(vid)
        op_id = str(operation_id or vid)
        with self._ops_lock:
            existing = self._ops.get(op_id)
            if existing is not None:
                # Повтор НЕ ждёт второй раз: возвращаем реальное состояние операции.
                return self._result_of(existing)
            active = self._unresolved_for_vacancy(vid)
            if active is not None:
                # Другой operation_id на ту же вакансию, пока клик мог уйти, — тоже дубль.
                return self._result_of(active)
            op = _Operation(op_id=op_id, vid=vid)
            self._ops[op_id] = op
        # Кладём в очередь ДО старта потока: иначе поток мог бы упасть и слить пустую очередь
        # раньше, чем задание попадёт в неё (гонка -> вечное ожидание). finally потока сольёт
        # это задание статусом 'error', SystemExit-ветка — 'busy'.
        self._q.put((op, vid, url, cover, name, employer))
        self._ensure_thread()
        if not op.done.wait(timeout=self.RESULT_WAIT_TIMEOUT_S):
            log.error("ApplyWorker: операция {} не завершилась за {}с — исход неизвестен",
                      op_id, self.RESULT_WAIT_TIMEOUT_S)
            if op.state is _OperationState.RUNNING:
                return {"status": TransportStatus.UNKNOWN.code, "operation_id": op_id,
                        "letter": False}
            # Не начата: это ожидание, а не неизвестный исход. Повтор безопасен и покажет
            # актуальное состояние (pending/running/done) без второй постановки в очередь.
            return self._result_of(op)
        return self._result_of(op)

    def _result_of(self, op: _Operation) -> dict[str, Any]:
        """Наблюдаемое состояние операции: результат, ожидание или начатый клик."""
        if op.state is _OperationState.DONE and op.result is not None:
            return {**op.result, "operation_id": op.op_id}
        status = (TransportStatus.RUNNING if op.state is _OperationState.RUNNING
                  else TransportStatus.PENDING)
        return {"status": status.code, "operation_id": op.op_id, "letter": False}

    def _unresolved_for_vacancy(self, vid: str) -> _Operation | None:
        """Незавершённая/неопределённая операция этой вакансии (последняя по времени).

        После UNCONFIRMED операция формально DONE, но повторный клик по той же вакансии
        недопустим: первый мог уйти, а сверка ещё не подтвердила его. Такой исход считаем
        «неразрешённым» и отдаём его состояние вместо новой отправки. CAPTCHA сюда НЕ
        входит: отклика она не отправляет, а после ручной проверки вакансию можно запросить
        снова (с тем же operation_id — вернётся прежний captcha-результат).
        """
        for op in reversed(self._ops.values()):
            if op.vid != vid:
                continue
            if op.state is not _OperationState.DONE:
                return op
            if str((op.result or {}).get("status") or "") in self.RETRY_BLOCKING_OUTCOMES:
                return op
        return None

    def _mark_running(self, op: _Operation) -> None:
        with self._ops_lock:
            if op.state is not _OperationState.DONE:
                op.state = _OperationState.RUNNING

    def _finish(self, op: _Operation, result: dict[str, Any]) -> None:
        with self._ops_lock:
            if op.state is _OperationState.DONE:      # уже слит/обработан — не перезаписываем
                return
            op.result = {**result, "operation_id": op.op_id}
            op.state = _OperationState.DONE
        op.done.set()

    def _ensure_thread(self) -> None:
        with self._start_lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, daemon=True)
                self._thread.start()

    def _run(self) -> None:
        try:
            cm = lock._single_instance(wait_retries=self.LOCK_WAIT_RETRIES,
                                       wait_s=self.LOCK_WAIT_S)
            cm.__enter__()
        except SystemExit:
            self._drain("busy")           # lock занят (крон делает отклики) -> задачам busy
            return
        p = ctx = None
        try:
            p = _start_playwright()
            ctx = browser._launch(p, headless=self._headless)
            page = browser._page(ctx)
            state = browser._session_state(page)
            if state is browser.LoginState.UNKNOWN:
                # страница не доехала: это НЕ «нет сессии», паролем не входим (аудит 22.09.2026, §1).
                # Клики вернут no-session — честнее, чем логиниться при живой сессии.
                log.warning("ApplyWorker: состояние сессии неизвестно (страница не доехала) — "
                            "автовход не пробую, клики вернут no-session")
                logged = False
            elif state is browser.LoginState.ANONYMOUS:
                logged = browser._auto_login(page) and browser._session_state(page) is browser.LoginState.LOGGED_IN
            else:
                logged = True
            # чужая личность в сессии = «нет сессии»: кликать от неё нельзя (RFC-004)
            logged = logged and account_session.verify_session()
            log.info("ApplyWorker: браузер поднят (logged_in={}), жду клики…", logged)
            while True:
                try:
                    op, vid, url, cover, name, emp = self._q.get(
                        timeout=self.BROWSER_IDLE_TIMEOUT_S)
                except queue.Empty:
                    log.info("ApplyWorker: простой {}с — закрываю браузер, отпускаю lock",
                             self.BROWSER_IDLE_TIMEOUT_S)
                    break
                self._mark_running(op)
                try:
                    result = ({"status": TransportStatus.NO_SESSION.code, "letter": False}
                              if not logged
                              else autoclick._apply_one_vacancy(page, vid, url, cover, name, emp))
                except Exception as e:
                    result = {"status": TransportStatus.ERROR.code, "letter": False,
                              "error": str(e)}
                self._finish(op, result)
                status = str(result.get("status") or "")
                # Капча — конец браузерного прогона, а не «ещё одна неудачная вакансия»:
                # очередь ленты не дожимаем, остальные задания получают captcha без кликов.
                if status == ApplyOutcome.CAPTCHA.code:
                    log.error("ApplyWorker: HH показал капчу — браузерный прогон остановлен, "
                              "очередь ленты не дренажирую")
                    self._drain(ApplyOutcome.CAPTCHA.code)
                    break
                # Неподтверждённый клик: очередь ленты НЕ дожимаем. Следующий клик ничего
                # не докажет, а каждый новый — бот-сигнал HH (P1.8, R2-P0.4).
                if logged and status not in self.NO_DRAIN_OUTCOMES:
                    try:
                        autoclick._drain_pending(page, DAILY_CAP_DEFAULT)
                    except Exception as e:
                        # Глушитель без лога прятал ошибку ДО обработчика (напр. store.applied_today()):
                        # в логе не появлялось даже строки «Очередь ленты: обработано N» (аудит §1).
                        log.error("дренаж очереди упал: {}", e)
        except Exception as e:                    # браузер не поднялся / упал в цикле — не роняем поток
            log.error("ApplyWorker: браузер/цикл упал: {}", e)
        finally:
            with contextlib.suppress(Exception):
                if ctx is not None:
                    ctx.close()
            with contextlib.suppress(Exception):
                if p is not None:
                    p.stop()
            with contextlib.suppress(Exception):
                cm.__exit__(None, None, None)     # отпустить single-instance lock
            with self._start_lock:
                # Только свой слот: пока этот поток завершался, submit мог уже поднять новый
                # воркер. Безусловное None заставляло следующий submit создать ВТОРОЙ
                # Chromium на тот же persistent-профиль.
                if self._thread is threading.current_thread():
                    self._thread = None
            # Крэш до/во время цикла (напр. браузер не поднялся) оставил бы задания в очереди
            # с невыставленным done -> HTTP-поток завис бы навсегда. Сливаем остаток ошибкой.
            self._drain("error")

    def _drain(self, status: str) -> None:
        """Слить недоделанные операции заданным статусом (busy/error), выставив их done."""
        while True:
            try:
                op, *_ = self._q.get_nowait()
            except queue.Empty:
                break
            self._finish(op, {"status": status, "letter": False})


_apply_worker: "ApplyWorker | None" = None
_apply_worker_lock = threading.Lock()


def get_apply_worker(headless: bool = True) -> ApplyWorker:
    """Синглтон тёплого воркера для сервера (создаётся лениво, потокобезопасно).
    Сервер — ThreadingHTTPServer: без лока два параллельных POST /api/apply создали бы
    два воркера -> два Chromium на один persistent-профиль -> краш."""
    global _apply_worker
    if _apply_worker is None:                    # double-checked: быстрый путь без лока
        with _apply_worker_lock:
            if _apply_worker is None:
                _apply_worker = ApplyWorker(headless=headless)
    return _apply_worker
