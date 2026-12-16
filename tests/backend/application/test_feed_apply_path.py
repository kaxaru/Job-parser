"""Путь отклика из ленты: что попадает в журнал и что происходит с очередью ожидания.

Две находки аудита 08.08.2026, обе про потерю данных на НЕОБРАТИМОМ пути.

1. ЖУРНАЛ (`autoclick.py::_apply_one_vacancy`). В `applied_log.jsonl` уходили сырой аргумент
   `name` и всегда пустой `employer`: `Candidate` создавался без работодателя. Вакансия уходит
   из выдачи, карточка-призрак в ленте синтезируется из журнала — и без работодателя она не
   находится ни поиском по компании, ни воронкой `funnel.py`. Это вторая половина инцидента
   01.08.2026, закрытая тогда только для forms-пути.

2. ОЧЕРЕДЬ (`autoclick.py::_drain_pending`). `pop_pending` снимает запись с диска ДО обработки,
   вызов был обёрнут в `contextlib.suppress(Exception)`, результат игнорировался, а счётчик рос
   безусловно. Клик в ленте при занятом кроне -> запись в очередь -> НАША ошибка при дренаже ->
   исключение проглочено, запись уже удалена: отклика нет, лога нет, в сводке «+1 доп. отклик».
"""
import datetime

import pytest

from hrwork.application.apply import autoclick
from hrwork.application.apply.outcome import ApplyOutcome
from hrwork.infrastructure.storage import followup

pytestmark = pytest.mark.usefixtures("isolated_attempts")
VACANCY_URL = "https://hh.ru/vacancy/777"


@pytest.fixture
def journal(monkeypatch):
    """Отклик всегда «уходит»; записываем только то, что попало в журнал."""
    rows: list[tuple[str, str, str, str]] = []
    monkeypatch.setattr(autoclick, "apply_one", lambda *a, **k: ApplyOutcome.APPLIED)
    monkeypatch.setattr(autoclick.store, "mark_applied", lambda vid: None)
    monkeypatch.setattr(autoclick.store, "bump_quota", lambda n: n)
    monkeypatch.setattr(autoclick.store, "log_applied",
                        lambda row: rows.append((row.vid, row.name, row.url, row.employer)))
    monkeypatch.setattr(autoclick, "_send_cover_via_chat", lambda *a, **k: True)
    monkeypatch.setattr(autoclick, "_VACANCY_META", {})
    # Чужие аккаунты — пусто (P2.27): иначе результат зависел бы от taken.json машины.
    monkeypatch.setattr(autoclick.taken, "taken_by_others", dict)
    return rows


def test_feed_apply_journals_employer_from_the_vacancy_cache(journal, monkeypatch):
    monkeypatch.setattr(autoclick, "_VACANCY_META",
                        {"777": ("Python-разработчик", "ООО Ромашка")})
    autoclick._apply_one_vacancy(None, "777", VACANCY_URL, "", name="Python-разработчик")
    assert journal == [("777", "Python-разработчик", VACANCY_URL, "ООО Ромашка")]


def test_direct_feed_apply_respects_rolling_cap(journal, monkeypatch):
    monkeypatch.setattr(autoclick, "HH_APPLY_ROLLING_CAP", 1)
    monkeypatch.setattr(autoclick.store, "applied_log", lambda: _recent_applies(1))
    result = autoclick._apply_one_vacancy(None, "777", VACANCY_URL, "")
    assert result["status"] == "error"
    assert journal == []


def test_feed_apply_journals_explicit_employer(journal):
    autoclick._apply_one_vacancy(None, "777", VACANCY_URL, "", name="Python-разработчик",
                                 employer="Сбер. IT")
    assert journal == [("777", "Python-разработчик", VACANCY_URL, "Сбер. IT")]


def test_feed_apply_never_journals_a_nameless_vacancy(journal):
    # журнал append-only: пустое имя задним числом не чинится, вакансия навсегда осталась бы
    # безымянной в «моих откликах» и в воронке. Фолбэк — id вакансии.
    autoclick._apply_one_vacancy(None, "777", VACANCY_URL, "", name="")
    assert journal == [("777", "777", VACANCY_URL, "")]


def test_feed_apply_prefers_the_cached_name_over_the_id_fallback(journal, monkeypatch):
    monkeypatch.setattr(autoclick, "_VACANCY_META", {"777": ("Data Engineer", "Ozon")})
    autoclick._apply_one_vacancy(None, "777", VACANCY_URL, "", name="")
    assert journal == [("777", "Data Engineer", VACANCY_URL, "Ozon")]


# ── Блок-лист работодателей (RFC-004 R9) ───────────────────────────────────────────────
# Лента и очередь ожидания идут мимо `pick_candidates`: блок-лист, стоящий только на отборе,
# пропустил бы ручной клик и всё, что легло в очередь до пополнения блок-листа.
@pytest.fixture
def blocklist(monkeypatch):
    """Блок-лист из вымышленного работодателя (репозиторий публичный)."""
    from hrwork.application.apply import candidates
    monkeypatch.setattr(candidates, "APPLY_EMPLOYER_BLOCK", candidates._employer_rx(["K7"]))


@pytest.mark.parametrize("cached_employer, explicit_employer", [
    ("K7 Tech", ""),                    # работодатель из кеша вакансий
    ("", "К7 Медиа"),              # явный, с кириллической «К»
])
def test_feed_apply_never_clicks_a_blocked_employer(journal, blocklist, monkeypatch,
                                                    cached_employer, explicit_employer):
    clicks: list[str] = []
    monkeypatch.setattr(autoclick, "apply_one",
                        lambda page, cand, **k: clicks.append(cand.id) or ApplyOutcome.APPLIED)
    monkeypatch.setattr(autoclick, "_VACANCY_META", {"777": ("Python-разработчик", cached_employer)})
    result = autoclick._apply_one_vacancy(None, "777", VACANCY_URL, "", name="Python-разработчик",
                                          employer=explicit_employer)
    assert result == {"status": "skip", "letter": False}
    assert clicks == []
    assert journal == []


# ── Дренаж очереди ожидания ────────────────────────────────────────────────────────────
_ROLLING_CAP = 45              # дефолт config.HH_APPLY_ROLLING_CAP
_UNCONFIRMED_STREAK_MAX = 5    # дефолт config.APPLY_UNCONFIRMED_STREAK_MAX


def _recent_applies(n: int) -> list[dict[str, str]]:
    """n откликов за последний час — база скользящего окна для тестов дренажа."""
    now = datetime.datetime.now(datetime.timezone.utc)
    return [{"id": f"j{i}", "ts": (now - datetime.timedelta(minutes=i + 1)).isoformat()}
            for i in range(n)]


@pytest.fixture
def queue(tmp_path, monkeypatch):
    """Настоящая очередь на диске во временном каталоге + отключённые паузы.

    Журнал и чужие аккаунты ИЗОЛИРОВАНЫ (P2.27): иначе дренаж читал бы живой
    `applied_log.jsonl`, и на машине с полным окном тесты падали бы, не проверяя clamp."""
    monkeypatch.setattr(followup, "PENDING_FILE", tmp_path / "apply_pending.json")
    monkeypatch.setattr(followup, "DATA_DIR", tmp_path)
    monkeypatch.setattr(autoclick.store, "applied_today", lambda: 0)
    monkeypatch.setattr(autoclick.store, "applied_log", list)
    monkeypatch.setattr(autoclick.taken, "taken_by_others", dict)
    monkeypatch.setattr(autoclick.time, "sleep", lambda s: None)
    # Пороги прибиты к ДЕФОЛТАМ: ожидаемые ниже — литералы, а не значения из чужого .env.
    monkeypatch.setattr(autoclick, "HH_APPLY_ROLLING_CAP", _ROLLING_CAP)
    monkeypatch.setattr(autoclick, "APPLY_UNCONFIRMED_STREAK_MAX", _UNCONFIRMED_STREAK_MAX)
    return followup


def _outcomes(monkeypatch, by_id: dict[str, str]) -> list[str]:
    """Заглушка отклика: исход задаётся по id вакансии. Возвращает список попыток."""
    tried: list[str] = []

    def one(page, vid, url, cover_text, name="", employer="", **kwargs):
        tried.append(str(vid))
        return {"status": by_id[str(vid)], "letter": False}

    monkeypatch.setattr(autoclick, "_apply_one_vacancy", one)
    return tried


def test_only_applied_outcomes_are_counted(queue, monkeypatch):
    queue.enqueue_pending("1", "u1", "n1", "c1")
    queue.enqueue_pending("2", "u2", "n2", "c2")
    queue.enqueue_pending("3", "u3", "n3", "c3")
    _outcomes(monkeypatch, {"1": "applied", "2": "skip", "3": "form"})
    assert autoclick._drain_pending(page=None, daily_cap=200) == 1
    assert queue.load_pending() == []          # исход дошёл до всех трёх — очередь пуста


def test_restart_after_possible_send_does_not_repeat_click(queue, monkeypatch):
    queue.enqueue_pending("1", "u1", "n1", "c1")
    clicks = []

    def crash(page, cand, **kwargs):
        autoclick.attempts.reserve(cand.id)
        clicks.append(cand.id)
        raise SystemExit(7)

    monkeypatch.setattr(autoclick, "apply_one", crash)
    with pytest.raises(SystemExit):
        autoclick._drain_pending(None, 200)
    assert autoclick._drain_pending(None, 200) == 0
    assert clicks == ["1"]
    assert autoclick.attempts.pending("1") is True
    assert queue.load_pending() == []


def test_failed_item_returns_to_the_queue_whole(queue, monkeypatch):
    queue.enqueue_pending("1", "u1", "Python-разработчик", "моё письмо")

    def boom(*a, **k):
        raise TypeError("build_cover() got an unexpected keyword argument")

    monkeypatch.setattr(autoclick, "_apply_one_vacancy", boom)
    assert autoclick._drain_pending(page=None, daily_cap=200) == 0
    assert queue.load_pending() == [{"id": "1", "url": "u1", "name": "Python-разработчик",
                                     "cover": "моё письмо", "employer": ""}]


def test_systematic_failure_does_not_eat_the_queue(queue, monkeypatch):
    for i in ("1", "2", "3"):
        queue.enqueue_pending(i, f"u{i}", f"n{i}", f"c{i}")
    tried: list[str] = []

    def boom(page, vid, *a, **k):
        tried.append(str(vid))
        raise RuntimeError("смена вёрстки HH")

    monkeypatch.setattr(autoclick, "_apply_one_vacancy", boom)
    assert autoclick._drain_pending(page=None, daily_cap=200) == 0
    assert tried == ["1", "2", "3"]                                   # по одной попытке на запись
    assert sorted(x["id"] for x in queue.load_pending()) == ["1", "2", "3"]


def test_returned_item_is_not_retried_twice_in_one_run(queue, monkeypatch):
    # возврат идёт в КОНЕЦ очереди, поэтому без защиты дренаж крутил бы её бесконечно
    queue.enqueue_pending("1", "u1", "n1", "c1")
    tried: list[str] = []

    def boom(page, vid, *a, **k):
        tried.append(str(vid))
        raise RuntimeError("наша ошибка")

    monkeypatch.setattr(autoclick, "_apply_one_vacancy", boom)
    autoclick._drain_pending(page=None, daily_cap=200)
    assert tried == ["1"]


def test_our_error_in_cover_returns_the_item(queue, monkeypatch):
    # письмо строится ДО отклика; наша ошибка здесь тоже не имеет права съесть запись
    queue.enqueue_pending("1", "u1", "n1", "")     # cover пуст -> зовётся build_cover

    def boom(cand, mode="template"):
        raise AttributeError("'Candidate' object has no attribute 'desc'")

    monkeypatch.setattr(autoclick.cover, "build_cover", boom)
    assert autoclick._drain_pending(page=None, daily_cap=200) == 0
    assert [x["id"] for x in queue.load_pending()] == ["1"]


def test_captcha_stops_the_drain_and_keeps_the_rest_queued(queue, monkeypatch):
    # под капчей каждый следующий клик — ещё один бот-сигнал HH (та же логика, что в _apply_batch)
    for i in ("1", "2", "3"):
        queue.enqueue_pending(i, f"u{i}", f"n{i}", f"c{i}")
    tried = _outcomes(monkeypatch, {"1": "captcha", "2": "applied", "3": "applied"})
    assert autoclick._drain_pending(page=None, daily_cap=200) == 0
    assert tried == ["1"]
    assert sorted(x["id"] for x in queue.load_pending()) == ["1", "2", "3"]


def test_drain_stops_at_the_daily_cap(queue, monkeypatch):
    queue.enqueue_pending("1", "u1", "n1", "c1")
    monkeypatch.setattr(autoclick.store, "applied_today", lambda: 200)
    tried = _outcomes(monkeypatch, {"1": "applied"})
    assert autoclick._drain_pending(page=None, daily_cap=200) == 0
    assert tried == []
    assert [x["id"] for x in queue.load_pending()] == ["1"]      # очередь не тронута


def test_drain_passes_employer_from_the_queue_record(queue, monkeypatch):
    queue.requeue_pending({"id": "1", "url": "u1", "name": "n1", "cover": "c1",
                           "employer": "ООО Ромашка"})
    got: list[str] = []

    def one(page, vid, url, cover_text, name="", employer="", **kwargs):
        got.append(employer)
        return {"status": "applied", "letter": False}

    monkeypatch.setattr(autoclick, "_apply_one_vacancy", one)
    autoclick._drain_pending(page=None, daily_cap=200)
    assert got == ["ООО Ромашка"]


def test_drain_drops_a_blocked_employer_without_clicking(queue, journal, blocklist, monkeypatch):
    # запись легла в очередь до пополнения блок-листа: не кликаем и не возвращаем в очередь,
    # иначе она пробовалась бы каждый прогон
    queue.requeue_pending({"id": "1", "url": "u1", "name": "n1", "cover": "c1",
                           "employer": "K7, Управляющая компания"})
    clicks: list[str] = []
    monkeypatch.setattr(autoclick, "apply_one",
                        lambda page, cand, **k: clicks.append(cand.id) or ApplyOutcome.APPLIED)
    assert autoclick._drain_pending(page=None, daily_cap=200) == 0
    assert clicks == []
    assert journal == []
    assert queue.load_pending() == []


# ── Дренаж: те же потолки, что у батча (P1.5/P2.27) ────────────────────────────────────

def test_drain_does_not_start_when_the_rolling_window_is_full(queue, monkeypatch):
    """Окно 24ч заполнено -> ни одной попытки, очередь не тронута (P2.27).

    Без изолированного журнала тест зависел бы от живого applied_log.jsonl машины: на полном
    окне он «проходил» бы, ничего не проверив, а на пустом — молча трогал бы очередь."""
    for i in ("1", "2"):
        queue.enqueue_pending(i, f"u{i}", f"n{i}", f"c{i}")
    monkeypatch.setattr(autoclick.store, "applied_log", lambda: _recent_applies(45))
    tried = _outcomes(monkeypatch, {"1": "applied", "2": "applied"})
    assert autoclick._drain_pending(page=None, daily_cap=200) == 0
    assert tried == []
    assert sorted(x["id"] for x in queue.load_pending()) == ["1", "2"]


def test_unconfirmed_streak_stops_the_drain(queue, monkeypatch):
    """Тот же предохранитель, что в батче: 5 кликов подряд без ответа HH — стоп (P1.5).

    До правки UNCONFIRMED шёл общим «-> status», и дренаж после батча продолжал кликать в
    стену. Запись не возвращаем (повтор — ещё один бот-сигнал), остаток очереди не трогаем."""
    for i in range(1, 8):
        queue.enqueue_pending(str(i), f"u{i}", f"n{i}", f"c{i}")
    monkeypatch.setattr(autoclick, "APPLY_UNCONFIRMED_STREAK_MAX", 5)
    tried = _outcomes(monkeypatch, {str(i): "unconfirmed" for i in range(1, 8)})
    assert autoclick._drain_pending(page=None, daily_cap=200) == 0
    assert tried == ["1", "2", "3", "4", "5"]
    assert sorted(x["id"] for x in queue.load_pending()) == ["6", "7"]


@pytest.mark.parametrize("noise", ["form", "already"])
def test_form_and_already_do_not_reset_the_drain_streak(queue, monkeypatch, noise):
    """FORM/ALREADY ничего не отправили — серию «клик был, ответа нет» не сбрасывают (P1.5)."""
    for i in range(1, 6):
        queue.enqueue_pending(str(i), f"u{i}", f"n{i}", f"c{i}")
    monkeypatch.setattr(autoclick, "APPLY_UNCONFIRMED_STREAK_MAX", 2)
    tried = _outcomes(monkeypatch, {"1": "unconfirmed", "2": noise,
                                    "3": "unconfirmed", "4": "applied", "5": "applied"})
    assert autoclick._drain_pending(page=None, daily_cap=200) == 0
    assert tried == ["1", "2", "3"]
    assert [x["id"] for x in queue.load_pending()] == ["4", "5"]


def test_unconfirmed_clicks_consume_the_rolling_room(queue, monkeypatch):
    """Остаток окна тратит ЛЮБОЙ клик, а не только подтверждённый отклик (P1.5/P2.27).

    Окно полно на 43 из 45 -> комната 2. Две неподтверждённые попытки её выбирают, третьей
    быть не должно: HH место уже потратил (либо это и есть упор в потолок)."""
    for i in ("1", "2", "3"):
        queue.enqueue_pending(i, f"u{i}", f"n{i}", f"c{i}")
    monkeypatch.setattr(autoclick.store, "applied_log", lambda: _recent_applies(43))
    tried = _outcomes(monkeypatch, {"1": "unconfirmed", "2": "unconfirmed", "3": "applied"})
    assert autoclick._drain_pending(page=None, daily_cap=200) == 0
    assert tried == ["1", "2"]
    assert [x["id"] for x in queue.load_pending()] == ["3"]
