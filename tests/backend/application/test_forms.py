"""Формы = часть отклика (RFC-003 + авто-submit): origin-гард, resolve (словарь->suggest->LLM),
try_autofill (полнота -> «Откликнуться»; пробел/пусто -> НЕ шлёт), DOM-литерал вместо exec."""
import datetime
from types import SimpleNamespace

import pytest

from hrwork.application.apply import browser
from hrwork.application.apply.forms import forms
from hrwork.application.apply.forms.form_read import FieldType, FormExtract, FormField
from hrwork.application.apply.outcome import ApplyOutcome
from hrwork.application.apply.runtime import lock
from hrwork.config import log

pytestmark = pytest.mark.usefixtures("isolated_attempts")

# Ожидаемые селекторы — ДАННЫЕ ТЕСТА из спеки (data-qa формы отклика HH), а не ссылки на
# константы реализации (аудит 22.09.2026, §6): тест со ссылкой повторит реализацию и разрешит
# любое переименование селектора, хотя именно от него зависит, уйдёт отклик или нет.
RESPONSE_SUBMIT = ('[data-qa="vacancy-response-letter-submit"], '
                   '[data-qa="vacancy-response-submit-popup"]')
RESPONSE_LETTER = '[data-qa="vacancy-response-popup-form-letter-input"]'
LETTER_TOGGLE = '[data-qa="vacancy-response-letter-toggle"]'


@pytest.fixture(autouse=True)
def _no_real_vacancy_cache(monkeypatch):
    """Растяжка: контекст вакансий пуст, пока тест не подложил свой. `run` берёт работодателя
    из кеша вакансий ещё до открытия страницы (блок-лист, RFC-004), и без подмены полез бы
    в реальный vacancies_raw.json — медленно, и результат зависел бы от машины."""
    monkeypatch.setattr(forms, "_VAC_CTX", {})


def _fld(ftype=FieldType.TEXTAREA, options=(), opt_values=(), prompt="Опыт?"):
    return FormField(selector="input[name=\"task_1\"]", name="task_1", prompt=prompt,
                     ftype=ftype, options=options, opt_values=opt_values)


def _extract(fields, missed=0):
    """Подмена съёма анкеты: поля + сколько вопросов снять не удалось."""
    return lambda _page: FormExtract(fields=tuple(fields), missed=missed)


class _RecPage:
    """Мок Playwright-страницы: пишет, какие селекторы кликнули (проверяем submit) и отдаёт
    маркер подтверждения отклика, который опрашивает `selectors.wait_response_confirmed`.

    `confirm_after` — через сколько опросов маркер появится (0 — сразу, None — не появится):
    так поллинг инцидента 134804227 проверяется на НАСТОЯЩЕЙ функции ожидания, без реального
    сна (мок `wait_for_timeout` мгновенный)."""
    def __init__(self, confirm_after: int | None = 0):
        self.clicks: list[str] = []
        self.confirm_after = confirm_after
        self.polls = 0

    def locator(self, sel):
        page = self

        class _Loc:
            @property
            def first(self):
                return self
            def count(self):
                page.polls += 1
                return int(page.confirm_after is not None and page.polls > page.confirm_after)
            def click(self, **_):
                page.clicks.append(sel)
            def check(self):
                pass
            def fill(self, _v):
                pass
            def select_option(self, **_):
                pass
            def wait_for(self, **_):
                pass

        return _Loc()

    def get_by_text(self, _text):
        return self.locator("<text>")

    def wait_for_timeout(self, _ms):
        pass


# ── origin-гард ──
@pytest.mark.parametrize("url,ok", [
    ("https://hh.ru/vacancy/1", True),
    ("https://spb.hh.ru/vacancy/1", True),
    ("http://hh.ru/vacancy/1", False),
    ("https://evil.com/hh.ru", False),
    ("https://hh.ru.evil.com/x", False),
    ("", False),
])
def test_is_hh_origin_guard(url, ok):
    assert forms._is_hh(url) is ok


# ── _resolve: словарь -> suggest -> LLM -> (None,None) ──
def test_resolve_dict_first(monkeypatch):
    monkeypatch.setattr(forms.form_fill, "match_answer", lambda p, o: ("Нет", None))
    assert forms._resolve(_fld(FieldType.RADIO, ("Да", "Нет")), "ctx") == ("Нет", None)


def test_resolve_grounded_text_via_suggest(monkeypatch):
    monkeypatch.setattr(forms.form_fill, "match_answer", lambda p, o: None)
    monkeypatch.setattr(forms.chat_answer, "suggest", lambda q, **k: {"text": "Да, есть опыт"})
    assert forms._resolve(_fld(FieldType.TEXTAREA), "ctx") == ("Да, есть опыт", None)


def test_resolve_llm_fallback(monkeypatch):
    monkeypatch.setattr(forms.form_fill, "match_answer", lambda p, o: None)
    monkeypatch.setattr(forms.chat_answer, "suggest", lambda *a, **k: None)
    monkeypatch.setattr(forms.form_fill, "answer_field", lambda *a, **k: "LLM-ответ")
    assert forms._resolve(_fld(FieldType.TEXTAREA), "ctx") == ("LLM-ответ", None)


def test_resolve_all_decline_is_gap(monkeypatch):
    monkeypatch.setattr(forms.form_fill, "match_answer", lambda p, o: None)
    monkeypatch.setattr(forms.chat_answer, "suggest", lambda *a, **k: None)
    monkeypatch.setattr(forms.form_fill, "answer_field", lambda *a, **k: None)
    monkeypatch.setattr(forms.form_fill, "answer_quiz", lambda *a, **k: None)
    assert forms._resolve(_fld(FieldType.RADIO, ("Да", "Нет")), "ctx") == (None, None)


def test_resolve_quiz_fallback_for_options(monkeypatch):
    # ролевой квиз: грунт-ответ DECLINE -> экспертный answer_quiz выбирает опцию
    monkeypatch.setattr(forms.form_fill, "match_answer", lambda p, o: None)
    monkeypatch.setattr(forms.form_fill, "answer_field", lambda *a, **k: None)
    monkeypatch.setattr(forms.form_fill, "answer_quiz", lambda p, o, c: "Регресс")
    f = _fld(FieldType.RADIO, ("Регресс", "Смоук"), ("a", "b"), prompt="QA: следующий шаг?")
    assert forms._resolve(f, "ctx") == ("Регресс", None)


def test_resolve_without_context_skips_quiz(monkeypatch):
    # выключенный FORMS_LLM доходит сюда пустым resume_ctx (dry-превью): провайдера не трогаем.
    # answer_quiz контекст не проверяет сам — гейт держит вызывающий
    called = []
    monkeypatch.setattr(forms.form_fill, "match_answer", lambda p, o: None)
    monkeypatch.setattr(forms.chat_answer, "suggest", lambda *a, **k: None)
    monkeypatch.setattr(forms.form_fill, "answer_field", lambda *a, **k: None)
    monkeypatch.setattr(forms.form_fill, "answer_quiz", lambda *a, **k: called.append(1))
    assert forms._resolve(_fld(FieldType.RADIO, ("Да", "Нет")), "") == (None, None)
    assert called == []


def test_resolve_no_quiz_for_open_text(monkeypatch):
    # у открытого поля (без вариантов) квиз-fallback не зовём
    called = []
    monkeypatch.setattr(forms.form_fill, "match_answer", lambda p, o: None)
    monkeypatch.setattr(forms.chat_answer, "suggest", lambda *a, **k: None)
    monkeypatch.setattr(forms.form_fill, "answer_field", lambda *a, **k: None)
    monkeypatch.setattr(forms.form_fill, "answer_quiz", lambda *a, **k: called.append(1))
    assert forms._resolve(_fld(FieldType.TEXTAREA), "ctx") == (None, None)
    assert called == []


# ── зарплата резолвится КОДОМ и НИКОГДА не уходит в LLM (приватность) ──
def _ban_llm(monkeypatch, sink):
    monkeypatch.setattr(forms.form_fill, "match_answer", lambda *a, **k: sink.append("dict"))
    monkeypatch.setattr(forms.chat_answer, "suggest", lambda *a, **k: sink.append("suggest"))
    monkeypatch.setattr(forms.form_fill, "answer_field", lambda *a, **k: sink.append("llm"))


def test_resolve_salary_uses_code_not_llm(monkeypatch):
    sink = []
    _ban_llm(monkeypatch, sink)
    f = _fld(FieldType.RADIO, ("100к-150к", "150к-200к"), ("a", "b"),
             prompt="Какие у вас ожидания по зарплате?")
    assert forms._resolve(f, "ctx", sal_target=150000) == ("150к-200к", None)
    assert sink == []                                        # ни dict, ни suggest, ни LLM


def test_resolve_salary_no_target_is_gap_not_llm(monkeypatch):
    sink = []
    _ban_llm(monkeypatch, sink)
    f = _fld(FieldType.RADIO, ("100к-150к",), ("a",), prompt="Ваши зарплатные ожидания?")
    assert forms._resolve(f, "ctx", sal_target=None) == (None, None)   # пробел, но
    assert sink == []                                                  # в LLM не пошли


def test_resolve_freetext_salary_writes_amount(monkeypatch):
    # свободный ввод зарплаты (без вариантов) -> «от N руб.» кодом, НЕ через LLM
    sink = []
    _ban_llm(monkeypatch, sink)
    f = _fld(FieldType.TEXTAREA, prompt="На какую вилку заработной платы ориентируешься?")
    assert forms._resolve(f, "ctx", sal_target=150000) == ("от 150 000 руб.", None)
    assert sink == []


# ── письмо: textarea спрятан за тоглом «Добавить» (инцидент 134804227, 2026-07-22:
# _fill_cover молча промахивался — поля нет в DOM, пока тогл не кликнут) ──
class _LetterPage(_RecPage):
    """До клика по тоглу «Добавить» поле письма отсутствует; после — появляется."""
    def __init__(self, toggled=False):
        super().__init__()
        self.toggled = toggled
        self.filled: list[tuple[str, str]] = []

    def locator(self, sel):
        page = self

        class _Loc:
            @property
            def first(self):
                return self
            def count(self):
                return int(page.toggled) if sel == RESPONSE_LETTER else 1
            def click(self, **_):
                page.clicks.append(sel)
                if sel == LETTER_TOGGLE:
                    page.toggled = True
            def fill(self, v):
                page.filled.append((sel, v))

        return _Loc()


def test_fill_cover_opens_toggle_then_fills(monkeypatch):
    monkeypatch.setattr(forms, "_load_vac_ctx", lambda: {})
    monkeypatch.setattr(forms.cover, "build_cover", lambda cand, mode: "текст письма")
    page = _LetterPage()
    forms._fill_cover(page, "1", {"name": "X"}, "template")
    assert LETTER_TOGGLE in page.clicks
    assert (RESPONSE_LETTER, "текст письма") in page.filled


def test_fill_cover_visible_field_needs_no_toggle(monkeypatch):
    monkeypatch.setattr(forms, "_load_vac_ctx", lambda: {})
    monkeypatch.setattr(forms.cover, "build_cover", lambda cand, mode: "текст письма")
    page = _LetterPage(toggled=True)
    forms._fill_cover(page, "1", {"name": "X"}, "template")
    assert LETTER_TOGGLE not in page.clicks
    assert (RESPONSE_LETTER, "текст письма") in page.filled


# ДЕФЕКТ 08.08.2026: под общим suppress лежала и НАША сборка письма. AttributeError в
# build_cover (битый профиль, опечатка в шаблоне) молча превращался в «поле не найдено» —
# свой дефект под видом проблемы HH, и так на каждой вакансии подряд. Fail fast на своей
# ошибке: гасим только DOM.
def test_our_cover_error_is_not_disguised_as_an_hh_problem(monkeypatch):
    def _boom(cand, mode):
        raise AttributeError("'NoneType' object has no attribute 'employer'")

    monkeypatch.setattr(forms, "_load_vac_ctx", lambda: {})
    monkeypatch.setattr(forms.cover, "build_cover", _boom)
    page = _LetterPage()
    with pytest.raises(AttributeError):
        forms._fill_cover(page, "1", {"name": "X"}, "template")
    assert page.filled == []


def test_broken_letter_field_still_degrades_gracefully(monkeypatch):
    # чужая поломка (DOM/таймаут) — по-прежнему деградация, а не падение прогона
    class _DeadPage(_LetterPage):
        def locator(self, sel):
            raise RuntimeError("Timeout 3000ms exceeded")

    monkeypatch.setattr(forms, "_load_vac_ctx", lambda: {})
    monkeypatch.setattr(forms.cover, "build_cover", lambda cand, mode: "текст письма")
    page = _DeadPage()
    forms._fill_cover(page, "1", {"name": "X"}, "template")
    assert page.filled == []


# ── try_autofill: полнота -> submit; пробел/пусто -> НЕ шлёт ──
def _stub_ctx(monkeypatch):
    monkeypatch.setattr(forms.form_fill, "build_resume_ctx", lambda: "ctx")
    monkeypatch.setattr(forms, "_fill_cover", lambda *a, **k: None)


def test_try_autofill_complete_submits(monkeypatch):
    _stub_ctx(monkeypatch)
    monkeypatch.setattr(forms, "_load_vac_ctx", lambda: {})   # без загрузки реального репо (43k)
    monkeypatch.setattr(forms.form_read, "extract_form",
                        _extract([_fld(FieldType.RADIO, ("Да", "Нет"), ("y", "n"))]))
    monkeypatch.setattr(forms, "_resolve", lambda f, ctx, sal=None, vac="": ("Нет", None))
    page = _RecPage()                                         # маркер подтверждения на месте
    assert forms.try_autofill(page, SimpleNamespace(id="1", name="X")) is ApplyOutcome.APPLIED
    assert RESPONSE_SUBMIT in page.clicks                     # «Откликнуться» нажат


def test_try_autofill_unconfirmed_is_not_applied(monkeypatch):
    # Клик был: оставляем резерв, не метим applied.
    _stub_ctx(monkeypatch)
    monkeypatch.setattr(forms, "_load_vac_ctx", lambda: {})
    monkeypatch.setattr(forms.form_read, "extract_form",
                        _extract([_fld(FieldType.RADIO, ("Да", "Нет"), ("y", "n"))]))
    monkeypatch.setattr(forms, "_resolve", lambda f, ctx, sal=None, vac="": ("Нет", None))
    # HH НЕ подтвердил: маркер не появляется ни на одном опросе общего ожидания
    assert forms.try_autofill(_RecPage(confirm_after=None),
                              SimpleNamespace(id="1", name="X")) is ApplyOutcome.UNCONFIRMED


def test_try_autofill_polls_for_late_confirmation(monkeypatch):
    # инцидент 134804227 (2026-07-22): отклик УШЁЛ, но подтверждение появилось позже 2с ->
    # прогон счёл «не отправлено». Теперь поллинг: подтверждение с 3-й попытки = успех.
    _stub_ctx(monkeypatch)
    monkeypatch.setattr(forms, "_load_vac_ctx", lambda: {})
    monkeypatch.setattr(forms.form_read, "extract_form",
                        _extract([_fld(FieldType.RADIO, ("Да", "Нет"), ("y", "n"))]))
    monkeypatch.setattr(forms, "_resolve", lambda f, ctx, sal=None, vac="": ("Нет", None))
    # подтверждение появляется только на третьем опросе общего ожидания (`polls`), а не мгновенно
    assert forms.try_autofill(_RecPage(confirm_after=2),
                              SimpleNamespace(id="1", name="X")) is ApplyOutcome.APPLIED


def test_try_autofill_gap_never_submits(monkeypatch):
    _stub_ctx(monkeypatch)
    monkeypatch.setattr(forms, "_load_vac_ctx", lambda: {})
    monkeypatch.setattr(forms.form_read, "extract_form", _extract([_fld(FieldType.TEXTAREA)]))
    monkeypatch.setattr(forms, "_resolve", lambda f, ctx, sal=None, vac="": (None, None))
    page = _RecPage()
    assert forms.try_autofill(page, SimpleNamespace(id="1", name="X")) is ApplyOutcome.FORM
    assert RESPONSE_SUBMIT not in page.clicks                 # пробел -> вакансия в очередь, НЕ шлём


def test_try_autofill_empty_extraction_never_submits(monkeypatch):
    _stub_ctx(monkeypatch)
    monkeypatch.setattr(forms.form_read, "extract_form", _extract([]))
    page = _RecPage()
    assert forms.try_autofill(page, SimpleNamespace(id="1", name="X")) is ApplyOutcome.FORM
    assert page.clicks == []                                  # непонятную форму не трогаем


# ДЕФЕКТ 08.08.2026: суппресс охватывал ВЕСЬ цикл извлечения в form_read, поэтому исключение
# на пятом вопросе возвращало четыре поля. Все четыре резолвились, гейт полноты считал 4/4 и
# анкета уходила ПО ОБРЕЗАННОМУ СПИСКУ — ловила только валидация HH, причина в логах не видна.
def test_incompletely_read_form_never_submits(monkeypatch):
    _stub_ctx(monkeypatch)
    monkeypatch.setattr(forms, "_load_vac_ctx", lambda: {})
    monkeypatch.setattr(forms.form_read, "extract_form",
                        _extract([_fld(FieldType.RADIO, ("Да", "Нет"), ("y", "n"))], missed=1))
    monkeypatch.setattr(forms, "_resolve", lambda f, ctx, sal=None, vac="": ("Нет", None))
    page = _RecPage()
    assert forms.try_autofill(page, SimpleNamespace(id="1", name="X")) is ApplyOutcome.FORM
    assert page.clicks == []                     # ни одного клика: даже заполнять не начинаем


# ── грейд для зарплаты берётся так же, как в чатах: тайтл, затем вилка опыта ──
# РАСХОЖДЕНИЕ 08.08.2026: анкета считала грейд ТОЛЬКО по тайтлу и на «Python-разработчик»
# (experience=between1And3) называла работодателю middle-ставку, тогда как чат по той же
# вакансии называл junior-вилку. Одна вакансия, два канала, разные суммы.
def test_salary_target_is_asked_with_the_vacancy_experience(monkeypatch):
    seen = {}
    _stub_ctx(monkeypatch)
    monkeypatch.setattr(forms, "_VAC_CTX",
                        {"111": ("ООО «Ромашка»", "описание", "Python-разработчик",
                                 None, "between1And3")})
    monkeypatch.setattr(forms.form_read, "extract_form", _extract([_fld(FieldType.TEXTAREA)]))
    monkeypatch.setattr(forms.form_fill, "salary_target",
                        lambda name, floor=None, exp=None: seen.update(name=name, exp=exp))
    monkeypatch.setattr(forms, "_resolve", lambda f, ctx, sal=None, vac="": (None, None))
    forms.try_autofill(_RecPage(), SimpleNamespace(id="111", name="X"))
    assert seen == {"name": "Python-разработчик", "exp": "between1And3"}


# ── sweep: пропускает уже закешированные формы (кеш -> не гоняем браузер повторно) ──
def test_sweep_skips_cached_no_browser(monkeypatch):
    monkeypatch.setattr(forms.store, "forms",
                        lambda: {"111": {"url": "https://hh.ru/vacancy/111", "name": "X"}})
    monkeypatch.setattr(forms.store, "cached_form_ids", lambda: {"111"})
    # всё в кеше -> todo пусто -> возврат до импорта playwright (браузер не поднимается)
    r = forms.sweep()
    assert r == {"queue": 1, "swept": 0, "cached": 1}


# ── FormSweepStatus: VO вместо магических строк "ok"/"empty"/"error" (аудит 2026-07-22) ──
@pytest.mark.parametrize("code, dead", [("ok", False), ("empty", True), ("error", True)])
def test_sweep_status_dead_rule(code, dead):
    assert forms.FormSweepStatus.from_code(code).is_dead is dead


@pytest.mark.parametrize("code", [None, "", "weird"])
def test_sweep_status_unknown_code_is_none(code):
    # мягкий контракт: кеш — внешние данные, мусор -> None, не исключение
    assert forms.FormSweepStatus.from_code(code) is None


# ── clean_queue: убрать мёртвые + уже-откликнутые из форм-очереди (без браузера) ──
def test_clean_queue_removes_dead_and_applied(monkeypatch):
    removed = []
    monkeypatch.setattr(forms.store, "forms",
                        lambda: {"1": {}, "2": {}, "3": {}, "4": {}})
    monkeypatch.setattr(forms.store, "form_cache", lambda: {
        "1": {"status": "ok"}, "2": {"status": "empty"},      # 2 — мёртвая
        "3": {"status": "error"}, "4": {"status": "ok"}})     # 3 — мёртвая
    monkeypatch.setattr(forms.store, "applied_ids", lambda: {"4"})   # 4 — уже откликались
    monkeypatch.setattr(forms.store, "marks", lambda: {})
    monkeypatch.setattr(forms.store, "remove_form", lambda v: removed.append(v))
    r = forms.clean_queue()
    assert set(removed) == {"2", "3", "4"}                    # мёртвые (2,3) + откликнутая (4)
    assert r == {"removed": 3, "dead": 2, "applied": 1,       # осталась только живая «1»
                 "out_of_scope": 0, "left": 1}


@pytest.fixture
def blocklist(monkeypatch):
    """Блок-лист из вымышленных работодателей (репозиторий публичный)."""
    from hrwork.application.apply import candidates
    monkeypatch.setattr(candidates, "APPLY_EMPLOYER_BLOCK", candidates._employer_rx(["K7"]))


# Очередь чистится ТЕМИ ЖЕ правилами, что и отбор кандидатов (candidates.out_of_scope):
# до 07.08.2026 у неё был свой набор, и она копила то, на что отклик не пошёл бы —
# из 78 накопленных 32 оказались QA, аналитиками и руководителями.
def test_clean_queue_drops_titles_outside_the_target_scope(monkeypatch):
    removed = []
    monkeypatch.setattr(forms.store, "forms", lambda: {
        "1": {"name": "Python-разработчик"},                  # целевая — остаётся
        "2": {"name": "QA Automation Engineer (Python)"},
        "3": {"name": "Руководитель группы разработки"},
        "4": {"name": "Аналитик данных"},
        "5": {"name": "Ведущий Python разработчик"},   # lead и выше (senior с 10.08 в области)
    })
    monkeypatch.setattr(forms.store, "form_cache", dict)
    monkeypatch.setattr(forms.store, "applied_ids", set)
    monkeypatch.setattr(forms.store, "marks", dict)
    monkeypatch.setattr(forms.store, "remove_form", lambda v: removed.append(v))
    r = forms.clean_queue()
    assert set(removed) == {"2", "3", "4", "5"}
    assert (r["out_of_scope"], r["dead"], r["applied"], r["left"]) == (4, 0, 0, 1)


def test_clean_queue_removes_user_rejected(monkeypatch):
    # аудит 2026-07-22: гард сверял marks с несуществующим "discard" (словарь marks —
    # applied|rejected), и вакансия с ручным «Отказ» оставалась кандидатом на авто-отклик
    removed = []
    monkeypatch.setattr(forms.store, "forms", lambda: {"1": {}, "2": {}})
    monkeypatch.setattr(forms.store, "form_cache",
                        lambda: {"1": {"status": "ok"}, "2": {"status": "ok"}})
    monkeypatch.setattr(forms.store, "applied_ids", lambda: set())
    monkeypatch.setattr(forms.store, "marks", lambda: {"2": "rejected"})
    monkeypatch.setattr(forms.store, "remove_form", lambda v: removed.append(v))
    assert forms.clean_queue()["left"] == 1
    assert removed == ["2"]


def test_clean_queue_keeps_live_unapplied(monkeypatch):
    removed = []
    monkeypatch.setattr(forms.store, "forms", lambda: {"1": {}})
    monkeypatch.setattr(forms.store, "form_cache", lambda: {"1": {"status": "ok"}})
    monkeypatch.setattr(forms.store, "applied_ids", lambda: set())
    monkeypatch.setattr(forms.store, "marks", lambda: {})
    monkeypatch.setattr(forms.store, "remove_form", lambda v: removed.append(v))
    assert forms.clean_queue()["left"] == 1
    assert removed == []


# ── _fill_field: DOM-литерал, никогда submit; «Свой вариант» -> textarea ──
def test_fill_field_uses_dom_literal_not_submit():
    calls = []

    class _Loc:
        @property
        def first(self):
            return self
        def fill(self, v):
            calls.append(("fill", v))

    class _Page:
        def locator(self, sel):
            return _Loc()

    forms._fill_field(_Page(), _fld(), "текст")
    # Равенство ЦЕЛИКОМ уже говорит «клика нет»: вторая половина прежнего ассерта была
    # тавтологией (мок вообще не имеет метода click — он упал бы AttributeError раньше).
    assert calls == [("fill", "текст")]


def test_fill_field_own_variant_fills_paired_textarea():
    calls = []

    class _Loc:
        @property
        def first(self):
            return self
        def check(self):
            calls.append("check")
        def fill(self, v):
            calls.append(("fill", v))

    class _Page:
        def locator(self, sel):
            calls.append(("loc", sel))
            return _Loc()

    f = _fld(FieldType.RADIO, options=("Свой вариант",), opt_values=("open",))
    forms._fill_field(_Page(), f, "Свой вариант", own="Закончил")
    # Вся последовательность целиком: три проверки вхождения через `and` не увидели бы
    # ни лишнего заполненного поля, ни лишнего клика, хотя calls наблюдаем весь
    # (аудит 09.08.2026). Селекторы — по спеке RFC-003: value радиокнопки и парный
    # textarea «<имя>_text».
    assert calls == [
        ("loc", 'input[name="task_1"][value="open"]'), "check",
        ("loc", 'textarea[name="task_1_text"]'), ("fill", "Закончил")]


# ── учёт отправки: дренаж очереди — такой же реальный отклик, как крон-путь ──
# ДЕФЕКТ 28.07: run() звал только remove_form+mark_applied. Суточная квота и журнал его не
# видели: счётчик показывал 35 при реально отправленных ~103, поэтому HH_DAILY_APPLY_CAP не
# сработал и прогон упёрся в лимит HH. В журнал такие отклики попадали лишь позже — синком
# из чатов и с чужим каналом `hh`, как будто человек откликался руками.
def _stub_browser(monkeypatch, autofill_result: bool):
    import contextlib as _ctx

    monkeypatch.setattr(forms, "FORMS_ENABLED", True)
    monkeypatch.setattr(forms.time, "sleep", lambda *_a: None)      # FORM_PAUSE не ждём
    monkeypatch.setattr(lock, "_single_instance", _ctx.nullcontext)
    monkeypatch.setattr(browser, "_launch", lambda *a, **k: object())
    monkeypatch.setattr(browser, "_page", lambda *a, **k: _RunPage())
    monkeypatch.setattr(browser, "_session_state", lambda *_a: browser.LoginState.LOGGED_IN)
    # Личность — по умолчанию «своя»: реальная сверка читала бы сессию машины и писала
    # identity.json. Тесты чужой сессии переопределяют это на False.
    monkeypatch.setattr(forms.account_session, "verify_session", lambda: True)
    monkeypatch.setattr(browser, "_goto", lambda *_a: True)
    monkeypatch.setattr(browser, "is_captcha", lambda *_a: False)
    monkeypatch.setattr(forms, "_open_form", lambda *_a: None)
    outcome = ApplyOutcome.APPLIED if autofill_result else ApplyOutcome.FORM
    monkeypatch.setattr(forms, "try_autofill", lambda *a, **k: outcome)
    monkeypatch.setattr(forms, "sync_playwright", _ctx.nullcontext, raising=False)


class _RunPage:
    def set_default_navigation_timeout(self, *_a):
        pass

    def set_default_timeout(self, *_a):
        pass

    def wait_for_timeout(self, *_a):
        pass


def _stub_playwright(monkeypatch):
    """Подменить playwright ДО локального импорта внутри run/sweep: реальный sync_playwright
    поднял бы драйвер браузера."""
    import contextlib as _ctx
    import sys
    monkeypatch.setitem(sys.modules, "playwright.sync_api", type(sys)("playwright.sync_api"))
    sys.modules["playwright.sync_api"].sync_playwright = _ctx.nullcontext


def _recent_journal(n: int) -> list[dict[str, str]]:
    """n откликов за последний час — база скользящего окна (как в test_autoclick)."""
    now = datetime.datetime.now(datetime.timezone.utc)
    return [{"id": f"j{i}", "ts": (now - datetime.timedelta(minutes=i + 1)).isoformat()}
            for i in range(n)]


@pytest.fixture
def drain_env(monkeypatch):
    """Очередь из одной вакансии + перехват всех записей учёта."""
    seen: dict = {"quota": 0, "journal": [], "employers": [], "marked": [], "removed": []}
    monkeypatch.setattr(forms.store, "forms",
                        lambda: {"111": {"name": "Backend разработчик",
                                         "url": "https://hh.ru/vacancy/111"}})
    # Контекст вакансий — заглушкой: в очереди лежат только {name, url, ts}, работодателя
    # дренаж берёт отсюда. Без подмены _load_vac_ctx() полез бы в реальный vacancies_raw.json.
    monkeypatch.setattr(forms, "_VAC_CTX",
                        {"111": ("ООО Пример", "", "Backend разработчик",
                                 None, "between1And3")})
    monkeypatch.setattr(forms.store, "applied_ids", set)
    monkeypatch.setattr(forms.store, "marks", dict)
    # Квота — из фикстуры, а не с диска: иначе результат теста зависел бы от того, сколько
    # откликов машина отправила сегодня.
    monkeypatch.setattr(forms.store, "applied_today", lambda: 0)
    monkeypatch.setattr(forms.store, "daily_cap", lambda: 200)
    # Скользящее окно считается по журналу: без подмены тест читал бы реальный
    # applied_log.jsonl машины и результат зависел бы от её прогонов.
    monkeypatch.setattr(forms.store, "applied_log", list)
    monkeypatch.setattr(forms.store, "remove_form", lambda v: seen["removed"].append(v))
    monkeypatch.setattr(forms.store, "mark_applied", lambda v: seen["marked"].append(v))
    monkeypatch.setattr(forms.store, "bump_quota",
                        lambda n: seen.__setitem__("quota", seen["quota"] + n))
    def _log(row):
        seen["journal"].append((row.vid, row.via))
        seen["employers"].append(row.employer)
    monkeypatch.setattr(forms.store, "log_applied", _log)
    return seen


def test_sent_form_reply_counts_toward_daily_quota(monkeypatch, drain_env):
    import sys
    monkeypatch.setitem(sys.modules, "playwright.sync_api",
                        type(sys)("playwright.sync_api"))
    import contextlib as _ctx
    sys.modules["playwright.sync_api"].sync_playwright = _ctx.nullcontext
    _stub_browser(monkeypatch, autofill_result=True)
    assert forms.run() == {"forms": 1, "submitted": 1}
    assert drain_env["quota"] == 1
    assert drain_env["journal"] == [("111", "cron")]
    assert drain_env["marked"] == ["111"]
    assert drain_env["removed"] == ["111"]


def test_drained_form_writes_employer_to_journal(monkeypatch, drain_env):
    # Регрессия 01.08.2026: дренаж форм писал журнал без работодателя (в очереди его нет),
    # и «призрак» выпавшей из выдачи вакансии не находился поиском по компании.
    import sys
    monkeypatch.setitem(sys.modules, "playwright.sync_api",
                        type(sys)("playwright.sync_api"))
    import contextlib as _ctx
    sys.modules["playwright.sync_api"].sync_playwright = _ctx.nullcontext
    _stub_browser(monkeypatch, autofill_result=True)
    forms.run()
    assert drain_env["employers"] == ["ООО Пример"]


# ДЕФЕКТ 08.08.2026: квота только ИНКРЕМЕНТИЛАСЬ. Гейта не было ни одного — ограничивал лишь
# `--limit` с CLI-дефолтом 0 (безлимит), так что вечерний `hh.py forms` при выбранных 200/200
# добавлял сверху всю очередь и пробивал суточный лимит HH (капча + бот-флаг, как 28.07).
def test_form_drain_stops_at_the_daily_cap(monkeypatch, drain_env):
    import sys
    monkeypatch.setitem(sys.modules, "playwright.sync_api", type(sys)("playwright.sync_api"))
    import contextlib as _ctx
    sys.modules["playwright.sync_api"].sync_playwright = _ctx.nullcontext
    _stub_browser(monkeypatch, autofill_result=True)
    monkeypatch.setattr(forms.store, "daily_cap", lambda: 200)
    monkeypatch.setattr(forms.store, "applied_today", lambda: 200)   # сутки уже выбраны
    assert forms.run() == {"forms": 1, "submitted": 0}
    assert drain_env["quota"] == 0
    assert drain_env["journal"] == []
    assert drain_env["marked"] == []
    assert drain_env["removed"] == []


def test_form_drain_sends_while_the_cap_is_not_reached(monkeypatch, drain_env):
    import sys
    monkeypatch.setitem(sys.modules, "playwright.sync_api", type(sys)("playwright.sync_api"))
    import contextlib as _ctx
    sys.modules["playwright.sync_api"].sync_playwright = _ctx.nullcontext
    _stub_browser(monkeypatch, autofill_result=True)
    monkeypatch.setattr(forms.store, "daily_cap", lambda: 200)
    monkeypatch.setattr(forms.store, "applied_today", lambda: 199)   # остался ровно один слот
    assert forms.run() == {"forms": 1, "submitted": 1}
    assert drain_env["quota"] == 1


def test_dry_preview_ignores_the_daily_cap(monkeypatch, drain_env):
    # `--dry` ничего не отправляет, поэтому выбранная квота не повод не показать резолвинг
    import sys
    monkeypatch.setitem(sys.modules, "playwright.sync_api", type(sys)("playwright.sync_api"))
    import contextlib as _ctx
    sys.modules["playwright.sync_api"].sync_playwright = _ctx.nullcontext
    _stub_browser(monkeypatch, autofill_result=True)
    monkeypatch.setattr(forms.store, "applied_today", lambda: 200)
    previewed = []
    monkeypatch.setattr(forms, "_dry_preview", lambda page, vid, rec: previewed.append(vid))
    assert forms.run(dry=True) == {"forms": 1, "submitted": 0}
    assert previewed == ["111"]


# ── сессия: чужая личность = «нет сессии» (RFC-004) ──
# `_session_state` подтверждает лишь «кто-то залогинен»: второй аккаунт в persistent-профиле
# проходил этот гейт и дренаж отправлял отклики от чужого имени. Личность проверяется ДО
# любой навигации/отправки; отказ — нормальный пустой результат без записи форм/журнала.
def test_form_drain_stops_on_foreign_session_without_state(monkeypatch, drain_env):
    _stub_playwright(monkeypatch)
    _stub_browser(monkeypatch, autofill_result=True)
    checked = []
    monkeypatch.setattr(forms.account_session, "verify_session",
                        lambda: checked.append("verify") or False)
    opened = []
    monkeypatch.setattr(browser, "_goto", lambda page, url: opened.append(url) or True)
    assert forms.run() == {"forms": 1, "submitted": 0}
    assert checked == ["verify"]                  # сверка после LOGGED_IN, но до навигации
    assert opened == []                           # ни одной страницы не открыли
    assert drain_env["quota"] == 0
    assert drain_env["journal"] == []
    assert drain_env["marked"] == []
    assert drain_env["removed"] == []


def test_sweep_stops_on_foreign_session_without_cache_mutation(monkeypatch):
    _stub_playwright(monkeypatch)
    _stub_browser(monkeypatch, autofill_result=False)
    monkeypatch.setattr(forms.account_session, "verify_session", lambda: False)
    monkeypatch.setattr(forms.store, "forms",
                        lambda: {"111": {"name": "Backend разработчик",
                                         "url": "https://hh.ru/vacancy/111"}})
    monkeypatch.setattr(forms.store, "cached_form_ids", set)
    cached, opened = [], []
    monkeypatch.setattr(forms.store, "cache_form", lambda *a, **k: cached.append(a))
    monkeypatch.setattr(browser, "_goto", lambda page, url: opened.append(url) or True)
    assert forms.sweep() == {"queue": 1, "swept": 0, "cached": 0}
    assert opened == []
    assert cached == []


def test_sweep_does_not_cache_fields_when_navigation_is_unconfirmed(monkeypatch):
    """P1.6: после упавшего goto в DOM остаётся ПРЕДЫДУЩАЯ страница HH. `_goto == False` —
    поля с неё не извлекаем и не кешируем под текущим id; свип встаёт, кеш не тронут."""
    _stub_playwright(monkeypatch)
    _stub_browser(monkeypatch, autofill_result=False)
    monkeypatch.setattr(forms.store, "forms",
                        lambda: {"111": {"name": "Backend разработчик",
                                         "url": "https://hh.ru/vacancy/111"}})
    monkeypatch.setattr(forms.store, "cached_form_ids", set)
    writes, opened, extracted = [], [], []
    monkeypatch.setattr(forms.store, "cache_form", lambda *a, **k: writes.append(a))
    monkeypatch.setattr(forms, "_open_form", lambda *_a: opened.append("open"))
    monkeypatch.setattr(forms.form_read, "extract_fields",
                        lambda page: extracted.append("read") or [])
    monkeypatch.setattr(browser, "_goto", lambda *_a: False)
    assert forms.sweep() == {"queue": 1, "swept": 0, "cached": 0}
    assert opened == []                           # клик по карточке не делали
    assert extracted == []                        # поля не читали
    assert writes == []                           # кеш не тронут


# ── второй потолок HH: скользящие 24ч (замер 23.09.2026) ──
# Дневная квота окно не видит: при 189 свободных из 200 HH уже не подтверждал отклики.
# Окно общее с крон-путём, поэтому дренаж форм обязан остановиться ДО следующего submit.
def test_form_drain_stops_when_the_rolling_window_is_full(monkeypatch, drain_env):
    _stub_playwright(monkeypatch)
    _stub_browser(monkeypatch, autofill_result=True)
    monkeypatch.setattr(forms, "HH_APPLY_ROLLING_CAP", 45)
    monkeypatch.setattr(forms.store, "applied_log", lambda: _recent_journal(45))
    autofilled, opened = [], []
    monkeypatch.setattr(forms, "try_autofill",
                        lambda *a, **k: autofilled.append("try") or True)
    monkeypatch.setattr(browser, "_goto", lambda page, url: opened.append(url) or True)
    assert forms.run() == {"forms": 1, "submitted": 0}
    assert opened == []                            # страницу даже не открывали
    assert autofilled == []                        # и submit не жали
    assert drain_env["quota"] == 0
    assert drain_env["journal"] == []
    assert drain_env["marked"] == []
    assert drain_env["removed"] == []


def test_unconfirmed_form_uses_last_slot_without_marking_applied(monkeypatch, drain_env):
    _stub_playwright(monkeypatch)
    _stub_browser(monkeypatch, autofill_result=True)
    monkeypatch.setattr(forms, "HH_APPLY_ROLLING_CAP", 1)
    monkeypatch.setattr(forms.store, "forms", lambda: {
        "111": {"url": "https://hh.ru/vacancy/111"},
        "222": {"url": "https://hh.ru/vacancy/222"},
    })
    tried = []
    monkeypatch.setattr(forms, "try_autofill", lambda page, cand, mode:
                        tried.append(cand.id) or ApplyOutcome.UNCONFIRMED)
    assert forms.run() == {"forms": 2, "submitted": 0}
    assert tried == ["111"]
    assert drain_env["journal"] == []


def test_form_drain_stops_at_the_rolling_cap_mid_queue(monkeypatch, drain_env):
    """44 отклика в окне при потолке 45 -> проходит ровно один, второй submit не жмётся."""
    _stub_playwright(monkeypatch)
    _stub_browser(monkeypatch, autofill_result=True)
    monkeypatch.setattr(forms, "HH_APPLY_ROLLING_CAP", 45)
    monkeypatch.setattr(forms.store, "applied_log", lambda: _recent_journal(44))
    monkeypatch.setattr(forms.store, "forms", lambda: {
        "111": {"name": "Backend разработчик", "url": "https://hh.ru/vacancy/111"},
        "222": {"name": "Python-разработчик", "url": "https://hh.ru/vacancy/222"},
    })
    monkeypatch.setattr(forms, "_VAC_CTX", {
        "111": ("ООО Пример", "", "Backend разработчик", None, "between1And3"),
        "222": ("ООО Пример", "", "Python-разработчик", None, "between1And3"),
    })
    assert forms.run() == {"forms": 2, "submitted": 1}
    assert drain_env["removed"] == ["111"]
    assert drain_env["journal"] == [("111", "cron")]


def test_dry_preview_ignores_a_full_rolling_window(monkeypatch, drain_env):
    # `--dry` не отправляет, поэтому исчерпанное окно — не повод не показать резолвинг
    _stub_playwright(monkeypatch)
    _stub_browser(monkeypatch, autofill_result=True)
    monkeypatch.setattr(forms, "HH_APPLY_ROLLING_CAP", 45)
    monkeypatch.setattr(forms.store, "applied_log", lambda: _recent_journal(45))
    previewed = []
    monkeypatch.setattr(forms, "_dry_preview", lambda page, vid, rec: previewed.append(vid))
    assert forms.run(dry=True) == {"forms": 1, "submitted": 0}
    assert previewed == ["111"]


# RFC-004 R9: дренаж форм — отдельный путь отклика мимо `pick_candidates`. Анкета, легшая в
# очередь до пополнения блок-листа, не отправляется и снимается из очереди до открытия страницы.
def test_form_drain_drops_blocked_employer_without_opening_it(monkeypatch, drain_env, blocklist):
    import sys
    monkeypatch.setitem(sys.modules, "playwright.sync_api", type(sys)("playwright.sync_api"))
    import contextlib as _ctx
    sys.modules["playwright.sync_api"].sync_playwright = _ctx.nullcontext
    _stub_browser(monkeypatch, autofill_result=True)
    monkeypatch.setattr(forms, "_VAC_CTX",
                        {"111": ("K7, Управляющая компания", "", "Backend разработчик", None, None)})
    opened = []
    monkeypatch.setattr(browser, "_goto", lambda page, url: opened.append(url) or True)
    assert forms.run() == {"forms": 1, "submitted": 0}
    assert opened == []
    assert drain_env["quota"] == 0
    assert drain_env["journal"] == []
    assert drain_env["marked"] == []
    assert drain_env["removed"] == ["111"]


def test_unsent_form_leaves_quota_untouched(monkeypatch, drain_env):
    # пробел/неподтверждённая отправка -> вакансия остаётся в очереди, счётчики не трогаем
    import sys
    monkeypatch.setitem(sys.modules, "playwright.sync_api",
                        type(sys)("playwright.sync_api"))
    import contextlib as _ctx
    sys.modules["playwright.sync_api"].sync_playwright = _ctx.nullcontext
    _stub_browser(monkeypatch, autofill_result=False)
    assert forms.run() == {"forms": 1, "submitted": 0}
    assert drain_env["quota"] == 0
    assert drain_env["journal"] == []
    assert drain_env["removed"] == []


# ── полнота ЗАПОЛНЕНИЯ, а не только резолва ──
# ДЕФЕКТ: результат _fill_field выбрасывался, и submit жался даже когда поле не вписалось
# (селектор разъехался / вариант не совпал / поле скрыто). Инвариант «шлём ТОЛЬКО при
# полноте» должен покрывать оба этапа: ответ найден И вписан в форму.
def _autofill_env(monkeypatch, fill_ok):
    monkeypatch.setattr(forms.form_read, "extract_form",
                        _extract([_fld(FieldType.RADIO, ("Да", "Нет"), ("1", "0"))]))
    monkeypatch.setattr(forms.form_fill, "build_resume_ctx", lambda: "ctx")
    monkeypatch.setattr(forms, "_vacancy_ctx", lambda _v: ("", "", ""))
    monkeypatch.setattr(forms, "_vacancy_floor", lambda _v: None)
    monkeypatch.setattr(forms, "_vacancy_exp", lambda _v: None)
    monkeypatch.setattr(forms, "_resolve", lambda *a, **k: ("Да", None))
    monkeypatch.setattr(forms, "_fill_field", lambda *a, **k: fill_ok)
    monkeypatch.setattr(forms, "_fill_cover", lambda *a, **k: None)


def test_unfilled_field_blocks_submit(monkeypatch):
    page = _RecPage()
    _autofill_env(monkeypatch, fill_ok=False)
    assert forms.try_autofill(page, SimpleNamespace(id="1", name="X")) is ApplyOutcome.FORM
    assert page.clicks == []                      # submit НЕ нажат


def test_filled_field_allows_submit(monkeypatch):
    page = _RecPage()
    _autofill_env(monkeypatch, fill_ok=True)
    assert forms.try_autofill(page, SimpleNamespace(id="1", name="X")) is ApplyOutcome.APPLIED
    assert page.clicks == [RESPONSE_SUBMIT]


# ── метки CRM: тип вместо магических строк ──
def test_settled_marks_are_applied_and_rejected():
    from hrwork.application.apply.outcome import SETTLED_MARKS, VacancyMark
    assert VacancyMark.APPLIED.code == "applied"
    assert VacancyMark.REJECTED.code == "rejected"
    assert sorted(SETTLED_MARKS) == ["applied", "rejected"]


# ═══ Контекст вакансий анкет: отказ загрузки НЕ кэшируется навсегда (аудит 22.09.2026, §1) ═══
# `_VAC_CTX = {}` выставлялся ДО попытки загрузки: и отказ, и обрыв на середине 580-МБ реестра
# запоминались навсегда и молча, и весь процесс заполнял анкеты без работодателя и вилки —
# в журнал уходил пустой employer (инцидент 01.08.2026, «карточка-призрак»).

@pytest.fixture
def log_lines():
    """Отформатированные строки лога за тест (loguru не пишет в `caplog`)."""
    lines: list[str] = []
    sink = log.add(lambda m: lines.append(str(m).rstrip("\n")), format="{message}", level="DEBUG")
    yield lines
    log.remove(sink)


def test_failed_vacancy_context_load_warns_and_retries(monkeypatch, log_lines):
    monkeypatch.setattr(forms, "_VAC_CTX", None)
    attempts: list[str] = []

    def broken():
        attempts.append("load")
        raise OSError("registry unreadable")

    monkeypatch.setattr(forms, "_read_vac_ctx", broken)
    assert forms._load_vac_ctx() == {}
    assert attempts == ["load", "load"]            # отказ + РОВНО одна повторная попытка
    assert log_lines == [
        "Контекст вакансий не загружен (OSError: registry unreadable) — попытка 1/2; "
        "анкеты пойдут без работодателя и вилки",
        "Контекст вакансий не загружен (OSError: registry unreadable) — попытка 2/2; "
        "анкеты пойдут без работодателя и вилки",
    ]


def test_failed_vacancy_context_load_is_not_cached_forever(monkeypatch):
    monkeypatch.setattr(forms, "_VAC_CTX", None)

    def broken():
        raise OSError("registry unreadable")

    monkeypatch.setattr(forms, "_read_vac_ctx", broken)
    assert forms._load_vac_ctx() == {}
    assert forms._VAC_CTX is None                  # отказ НЕ запомнен -> следующий вызов повторит
    loaded = {"1": ("Ромашка", "описание", "N", 100, "between1And3")}
    monkeypatch.setattr(forms, "_read_vac_ctx", lambda: loaded)
    assert forms._load_vac_ctx() == loaded
    assert loaded == forms._VAC_CTX


def test_loaded_but_empty_registry_is_remembered(monkeypatch):
    """«Загружено и пусто» — НЕ «не загружено»: иначе каждая анкета перечитывала бы 580-МБ реестр."""
    monkeypatch.setattr(forms, "_VAC_CTX", None)
    loads: list[str] = []
    monkeypatch.setattr(forms, "_read_vac_ctx", lambda: loads.append("load") or {})
    assert forms._load_vac_ctx() == {}
    assert forms._load_vac_ctx() == {}
    assert loads == ["load"]
