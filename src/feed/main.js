/* Main — точка сборки (bootstrap): создаёт Store, подписывает View, связывает
   DOM-события с командами Store, оркеструет сохранение отметок. Поток:
   событие -> store.update -> View.render. Глобалы VACANCIES/SAL_MAX/SAVED_MARKS
   приходят из feed-data.js (грузится <script> до бандла). */

import { duplicateGroup } from './duplicates.js';
import { initInsights } from './insights.js';
import {
  applyMarksPatch, applyVacancy, exportMarks, importMarks, isEmptyMarksPatch, loadInitialMarks,
  marksDiff, pullJson, pushServer, rememberPendingMarks, restorePendingMarks, saveLocal,
} from './marks.js';
import {
  APPLY_LABELS, abCompare, abText, appliedInRange, cardPaint, citiesForSource, collectNotice, convert,
  countActiveFilters, crmStats,
  effectiveApplied, effectiveChat, effectiveHr, effectiveStatus, esc, filtersFromSnapshot, fmtK,
  isHideAppliedOn, isPersonalChat, journalById,
  pickSummary, pulseLine, snapshotFilters, syntheticCard, waitingByAccount,
} from './model.js';
import { createStore } from './store.js';
import {
  applyCardStatus, bustCard, closeModal, refreshCardStatus, render, runThemeTransition,
  setAccounts, setStale, setSync, setThemePaper, showModal, toggleMatchPanel,
} from './view.js';

const V_MAP = Object.fromEntries(VACANCIES.map(v => [v.id, v]));

const CUR_DEFAULT = 'RUB';   /* дефолтный набор валют показа — одна валюта; см. блок «Валюты» ниже */

/* Именованные интервалы (P2.6) — по назначению, а не литерал в месте вызова. Значения
   действующие; менять их без замера нельзя. Подсказки интерфейса считаются от тех же
   чисел: «обновляется каждые 5 минут» в доке и баннере — это OVERLAY_REFRESH_MS. */
const FILTER_INPUT_DEBOUNCE_MS = 150;     /* поиск и город: ре-фильтр по всей выдаче */
const OVERLAY_REFRESH_MS = 5 * 60 * 1000; /* живой оверлей CRM и баннер среза */
const RESTORE_SYNC_DELAY_MS = 0;          /* браузер восстанавливает форму после скрипта */

const PRESET_KEY = 'feed.presets.v1';     /* сохранённые наборы фильтров (IDEA.1) */
const SEEN_KEY = 'feed.seen.v1';          /* ids прошлого визита (IDEA.2) */
const PRESET_STATUS_MS = 4000;            /* сообщение «сохранено/удалено» на экране */

/* Группы-СЕЛЕКТЫ (Формат, Портал): id элемента, ключ состояния, дефолт. ОДИН список на
   восстановление после reload (`syncRestoredSelects`), обработчик change и сброс фильтров:
   отдельные таблицы уже разъезжались — новое поле не синхронизировалось после reload (P2.20).
   От пилюль отличается способом подсветки: там класс `active`, здесь — значение элемента. */
const SELECT_GROUPS = [['sched-sel', 'schedule', 'all'], ['source-sel', 'source', 'all']];

const store = createStore({
  vacancies: VACANCIES,
  groupDuplicates: false,
  marks: loadInitialMarks(),
  serverMode: false,
  langs: new Set(),
  roles: new Set(),
  showNonIt: false,
  exps: new Set(),
  emps: new Set(),           /* формы оформления: ТК/самозанятый/ИП/ГПХ + «не указано» */
  minSal: 0,
  maxSal: SAL_MAX,
  salMax: SAL_MAX,
  city: '',
  cityExact: false,          /* true — значение выбрано из datalist, а не набрано частично */
  countries: new Set(),      /* страны/регионы найма; пусто = все */
  schedule: 'all',
  status: 'all',
  hideApplied: false,        /* скрыть вакансии с откликом (журнал или ручная метка) */
  source: 'all',
  displayCurs: [CUR_DEFAULT],
  dateFrom: '',
  dateTo: '',
  sort: 'none',
  matchSort: false,
  resumeOnly: false,
  chatFilter: '',            /* '' | 'wait' | 'manual' — состояние переписки */
  accountFilter: new Set(),  /* коды аккаунтов hh.ru — мультиселект профилей (RFC-004); пусто = все */
  search: [],
  newOnly: false,            /* только впервые замеченные после прошлого визита (IDEA.2) */
});

/* Браузер восстанавливает значение <select> после reload БЕЗ change-события: в сторе
   оставался старый дефолт, а на экране уже стоял выбранный портал. Для страны это
   критично — группа не знала, что выбран hh/habr, и показывала весь мир. Восстановление
   бывает и ПОСЛЕ выполнения скрипта, поэтому синхронизируем ещё на pageshow/load и
   следующим тиком. */
function syncRestoredSelects() {
  let patch = null;
  let source = null;
  for (const [id, key] of SELECT_GROUPS) {
    const sel = document.getElementById(id);
    if (!sel || sel.value === store.get()[key]) continue;
    if (key === 'source') source = sel.value;
    else patch = { ...(patch || {}), [key]: sel.value };
  }
  if (source !== null) patch = { ...(patch || {}), ...sourcePatch(source) };
  if (!patch) return;
  if (source !== null) {
    syncCountryOptions(patch.source, patch.countries);
    syncCityOptions(patch.source);
  }
  store.update(patch);
}

store.subscribe(render);   /* View перерисовывает список на изменение состояния */

/* Перевязываем только участников групп, не всю ленту. Отделённые ID остаются
   полноценными карточками со своей ссылкой, описанием, отметками и журналом. */
if (typeof DUPLICATE_GROUPS_PY !== 'undefined' && DUPLICATE_GROUPS_PY.length) {
  const toggle = document.getElementById('duplicate-toggle');
  function syncDuplicates() {
    let grouped = false;
    for (const { ids } of DUPLICATE_GROUPS_PY) {
      for (const id of ids) {
        const v = V_MAP[id];
        if (!v) continue;
        v._duplicate = duplicateGroup(id);
        if (v._duplicate) grouped = true;
        bustCard(id);
      }
    }
    toggle.hidden = !grouped;
  }
  syncDuplicates();
  store.update({ groupDuplicates: true }, false);
  toggle.addEventListener('click', () => {
    const groupDuplicates = !store.get().groupDuplicates;
    toggle.setAttribute('aria-pressed', String(groupDuplicates));
    store.update({ groupDuplicates });
  });
  document.addEventListener('duplicates-changed', () => {
    syncDuplicates();
    store.update({});
  });
}

/* ── Сохранение отметок (debounced на сервер, мгновенно в localStorage) ──
   На сервер уходит ПАТЧ относительно `_syncedMarks`, а не вся карта: иначе вкладка
   со старой копией затирала бы отказ, поставленный в соседней вкладке (R2-P1.7). */
let _saveTimer = null;
let _syncedMarks = store.get().marks; // до первого GET — снимок до действий пользователя
const restoredMarks = restorePendingMarks(_syncedMarks);
if (restoredMarks !== _syncedMarks) store.update({ marks: restoredMarks }, false);
let _sending = false;
let _resend = false;

function persist() {
  const { marks, serverMode } = store.get();
  saveLocal(marks);
  rememberPendingMarks(marksDiff(marks, _syncedMarks));
  if (!serverMode) { setSync('local'); return; }
  setSync('busy');
  clearTimeout(_saveTimer);
  _saveTimer = setTimeout(pushMarks, 400);
}

async function pushMarks() {
  if (_sending) { _resend = true; return; }
  const patch = marksDiff(store.get().marks, _syncedMarks);
  if (isEmptyMarksPatch(patch)) { setSync('ok'); return; }
  _sending = true;
  try {
    await pushServer(patch);
    _syncedMarks = applyMarksPatch(_syncedMarks, patch);
    rememberPendingMarks(marksDiff(store.get().marks, _syncedMarks));
    setSync('ok');
  } catch {
    setSync('err');
  } finally {
    _sending = false;
  }
  /* правка, пришедшая во время запроса, считается по новой базе */
  if (_resend) { _resend = false; persist(); }
}

function setStatus(id, st, card) {
  const marks = { ...store.get().marks };
  if (st) marks[id] = st; else delete marks[id];
  /* Под «Скрыть откликнутые» ручная метка меняет СОСТАВ выдачи: карточка обязана исчезнуть
     (или вернуться), а счётчик — совпасть. Обычно полный ре-рендер 10k карточек не нужен и
     остаётся точечная покраска (P2.4). Условие — то же, что у filterVacancies. */
  const rerender = isHideAppliedOn(store.get()) || (store.get().groupDuplicates && !!V_MAP[id]?._duplicate);
  store.update({ marks }, rerender);
  /* Кнопку и тон считает то же правило, что и рендер (model.js::cardPaint): CRM-статус важнее
     ручной отметки, поэтому «✓» по вакансии с отказом работодателя НЕ подсвечивает кнопку —
     иначе она возвращалась к CRM-статусу на ближайшем тике оверлея, и клик «не срабатывал».
     Тон рамки при этом переживает ручной тоггл: жёлтое бот-интервью не зеленеет от «✓ Отклик».
     При rerender карточка уже перерисована списком — точечная покраска была бы лишней. */
  if (card && !rerender) {
    const { status, tone } = cardPaint(V_MAP[id], st);
    applyCardStatus(card, status, tone);
  }
  persist();
}

/* ── Модалка: открытие по клику на карточку, закрытие ── */
document.getElementById('cards').addEventListener('click', e => {
  if (e.target.closest('[data-overview]')) return;
  const match = e.target.closest('.match-badge-btn');
  if (match) {
    const card = match.closest('.card');
    toggleMatchPanel(match, card, V_MAP[card.dataset.id]);
    return;
  }
  if (e.target.closest('.match-explain')) return;
  const stBtn = e.target.closest('.status-btn');
  if (stBtn) {                                  /* тоггл статуса — модалку не открываем */
    const card = stBtn.closest('.card');
    const id   = card.dataset.id;
    const act  = stBtn.dataset.act;
    const next = store.get().marks[id] === act ? '' : act;
    setStatus(id, next, card);
    return;
  }
  const card = e.target.closest('.card');
  if (!card) return;
  const v = V_MAP[card.dataset.id];
  if (v) showModal(v);
});
/* Карточка — div с обработчиком клика, поэтому с клавиатуры она была недоступна вовсе.
   Разметка получила tabindex/role, здесь — реакция на Enter и пробел, как у кнопки. */
document.getElementById('cards').addEventListener('keydown', e => {
  if (e.key !== 'Enter' && e.key !== ' ') return;
  const card = e.target.closest?.('.card');
  if (!card || e.target.closest('button, .card-title, .match-explain')) return;
  e.preventDefault();                              /* пробел не должен прокручивать список */
  const v = V_MAP[card.dataset.id];
  if (v) showModal(v);
});
document.getElementById('modal-overlay').addEventListener('click', e => {
  if (e.target.id === 'modal-overlay') closeModal();
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && !document.getElementById('insights')?.open) closeModal();
});

/* ── Кнопка «Откликнуться в фоне» в модалке (serve-режим) -> POST /api/apply ──
   Подписи исхода — из моста Python (`model.js::APPLY_LABELS` ← `APPLY_LABELS_PY`), словаря
   здесь нет: локальная копия уже разъехалась с сервером (не было метки `taken`, которую отдаёт
   server.py::_apply_post, и `captcha`) — аудит 2026-09-22, §3.2.

   `operation_id` стабилен для вакансии до исхода: таймаут сервера возвращает `unknown`,
   и повторный клик обязан спросить состояние ТОЙ ЖЕ операции, а не отправить второй отклик
   (P1.8). Сбрасываем id только там, где клик заведомо не мог уйти (`skip`/`error`/`taken`)
   либо HH показал капчу; `unconfirmed`/`unknown`/`running`/`pending` сохраняют ключ. */
const APPLY_OPERATION_IDS = new Map();
function applyOperationId(id) {
  let op = APPLY_OPERATION_IDS.get(id);
  if (!op) {
    op = (globalThis.crypto?.randomUUID?.() ||
      `op-${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`);
    APPLY_OPERATION_IDS.set(id, op);
  }
  return op;
}

document.getElementById('modal-box').addEventListener('click', async e => {
  const btn = e.target.closest('#m-apply');
  if (!btn) return;
  const id = btn.dataset.id;
  const cover = (document.getElementById('cover-text')?.value || '').trim();
  const statusEl = document.getElementById('m-apply-status');
  btn.disabled = true;
  if (statusEl) statusEl.textContent = '⏳ Откликаюсь… (браузер + HH; долгий ответ придёт как «исход неизвестен»)';
  try {
    /* employer шлём рядом с name: журнал фиксирует работодателя в момент клика — без него
       карточка-призрак не ищется по компании (инцидент 01.08.2026, docs/errors.md). */
    const res = await applyVacancy(id, btn.dataset.url, cover,
                                   V_MAP[id]?.name || '', V_MAP[id]?.employer || '',
                                   applyOperationId(id));
    /* Сервер мог вернуть id уже существующей операции (дедуп по вакансии) — повторяем его. */
    if (res.operation_id) APPLY_OPERATION_IDS.set(id, res.operation_id);
    if (statusEl) {
      statusEl.textContent = (APPLY_LABELS[res.status] || res.status) + (res.letter ? ' + письмо' : '');
    }
    if (res.status === 'applied' || res.status === 'already') {
      APPLY_OPERATION_IDS.delete(id);
      setStatus(id, 'applied');                 /* отметить в ленте */
    } else if (res.status === 'form') {
      APPLY_OPERATION_IDS.delete(id);
      const v = V_MAP[id];
      if (v) { v.needs_form = true; refreshCardStatus(v); refreshFormsChip(); }  /* живой бейдж «форма» */
      /* кнопку НЕ включаем: форма уже в очереди, повторный автоклик не нужен */
    } else if (res.status === 'queued') {
      APPLY_OPERATION_IDS.delete(id);
      if (statusEl) statusEl.textContent = `➕ в очереди крона (${res.position || '?'} в ожидании) — дожмёт после батча`;
      /* кнопку НЕ включаем: вакансия уже поставлена в очередь */
    } else if (res.status === 'unknown' || res.status === 'pending' || res.status === 'running') {
      /* Неизвестный исход НЕ разрешает новую отправку: ключ операции сохранён, повтор
         вернёт её состояние. Кнопка включена только чтобы это состояние запросить. */
      if (statusEl) statusEl.textContent += ' — нажмите ещё раз, чтобы узнать состояние';
      btn.disabled = false;
    } else {
      if (res.status === 'skip' || res.status === 'error' || res.status === 'taken' ||
          res.status === 'captcha' || res.status === 'no-session') {
        APPLY_OPERATION_IDS.delete(id);
      }
      btn.disabled = false;
    }
  } catch {
    if (statusEl) statusEl.textContent = '⚠ сервер недоступен';
    btn.disabled = false;
  }
});

/* ── Фильтры ──
   Чипы-галочки: четыре группы отличались только селектором и ключом состояния (аудит
   2026-09-22, §3.3) — таблица разводит их одним циклом.
   ЛОВУШКА: `.lang-cb` — общий класс разметки чипа-галочки, поэтому языковой селектор обязан
   исключить ВСЕ специализированные чипы (опыт, оформление), иначе код формы попал бы в набор
   языков и обнулил выдачу. */
const CHECK_GROUPS = [
  ['.lang-cb:not(.exp-cb):not(.emp-cb)', 'langs'],
  ['.exp-cb', 'exps'],
  ['.emp-cb', 'emps'],
  ['.role-cb', 'roles'],
  ['.country-cb', 'countries'],
];
for (const [selector, key] of CHECK_GROUPS) {
  document.querySelectorAll(selector).forEach(cb => {
    cb.addEventListener('change', () => {
      const set = store.get()[key];
      if (cb.checked) set.add(cb.value); else set.delete(cb.value);
      store.update({ [key]: set });
    });
  });
}

/* Снять все страны одним кликом: в фасете 300+ значений, искать выбранные по одному
   в раскрытом списке неудобно. Кнопка не трогает остальные фильтры. */
const countryClear = document.getElementById('country-clear');
if (countryClear) countryClear.addEventListener('click', () => {
  document.querySelectorAll('.country-cb').forEach(cb => { cb.checked = false; });
  store.update({ countries: new Set() });
});

/* Страна зависит от выбранного портала: у hh/habr структурной страны нет, и 300 стран
   в фасете там — ложный выбор. Скрываем группу, если у портала стран нет вообще, и
   оставляем только те страны, которые этот портал реально отдал. Выбранные значения,
   которых нет у нового портала, снимаем — иначе фильтр молча даёт ноль. */
const countryGroup = document.getElementById('country-group');
const countryBoxes = [...document.querySelectorAll('.country-cb')];
/* Подпись пилюли — СЛЕДУЮЩИЙ за чекбоксом `.lang-label` (chip_grid): чекбокс вынесен из
   <label>, иначе `input:checked + .lang-label` не подсвечивает выбор. `closest('label')`
   остаётся фолбэком для старой вложенной разметки. */
const chipLabelEl = cb => (cb.nextElementSibling?.classList.contains('lang-label')
  ? cb.nextElementSibling
  : cb.closest('label'));
const countryLabels = new Map(
  countryBoxes.map(cb => [cb.value, chipLabelEl(cb)]).filter(([, label]) => label));

/* Фасет страны для портала: какие страны он реально отдал и есть ли у него карточки без
   страны. Отдельная чистая функция — её зовут и смена портала, и восстановление формы,
   и применение сохранённой подборки. */
function countryFacet(source) {
  const available = new Set();
  let unknown = false;
  for (const v of VACANCIES) {
    if (source !== 'all' && v.source !== source) continue;
    const cs = v.countries || [];
    if (!cs.length) { unknown = true; continue; }
    for (const c of cs) if (countryLabels.has(c)) available.add(c);
  }
  /* Пустой available = у портала стран нет вовсе (hh, habr): группа не имеет смысла,
     даже пункт «Не указано» здесь отфильтровал бы весь портал. */
  return { available, unknown, visible: available.size > 0 };
}

/* Выбранные страны, суженные фасетом нового портала. */
function countriesForFacet(selected, facet) {
  if (!facet.visible) return new Set();
  const next = new Set();
  for (const c of selected) {
    if (c === '' ? facet.unknown : facet.available.has(c)) next.add(c);
  }
  return next;
}

/* Один патч на смену портала: источник, недоступная страна и точный город меняются
   вместе. Иначе три подписчика делали три store.update -> три полных ре-рендера
   (R2-P2.2). */
function sourcePatch(source) {
  return facetPatch({ source });
}

/* Смена портала одной записью: сначала DOM-фасеты, затем ОДИН store.update. */
function applySource(source) {
  if (source === store.get().source) return;
  const patch = sourcePatch(source);
  syncCountryOptions(patch.source, patch.countries);
  syncCityOptions(patch.source);
  if (cityInput && cityInput.value !== patch.city) cityInput.value = patch.city;
  store.update(patch);
}

/* Перерисовать видимость/checked стран. Стор не трогает: вызывающий уже посчитал
   итоговый набор и обновит его вместе с остальными полями (R2-P2.2). */
function syncCountryOptions(source = store.get().source, selected = store.get().countries) {
  if (!countryGroup) return;
  const facet = countryFacet(source);
  countryGroup.hidden = !facet.visible;
  /* Прячем ОБА узла: чекбокс больше не лежит внутри label, и один hidden на ярлыке
     оставлял его в tab-порядке — фокус уходил в невидимую и недоступную страну. */
  for (const cb of countryBoxes) {
    const allowed = facet.visible && (cb.value === '' ? facet.unknown : facet.available.has(cb.value));
    cb.hidden = !allowed;
    const label = countryLabels.get(cb.value);
    if (label) label.hidden = !allowed;
    /* Браузер восстанавливает `checked` после reload БЕЗ change-события. Источник правды —
       стор: приводим ВСЕ флажки к итоговому набору, а не только снимаем исчезнувшие. */
    cb.checked = selected.has(cb.value);
  }
}

/* Подписи свёрнутых выпадашек «Язык»/«Роль»/«Страна» (24.09.2026: пилюли ушли в выпадающие
   списки). Порядок — разметки; источник выбора — стор, поэтому подпись верна и после сброса. */
const PICK_SUMMARIES = [['lang-summary', '.lang-cb:not(.exp-cb):not(.emp-cb)', 'langs'],
                        ['role-summary', '.role-cb', 'roles'],
                        ['country-summary', '.country-cb', 'countries']];
for (const [id, selector, key] of PICK_SUMMARIES) {
  const el = document.getElementById(id);
  if (!el) continue;
  const boxes = [...document.querySelectorAll(selector)];
  /* Подпись — ТЕКСТ ярлыка, а не сырой value: у страны пункт «Не указано» имеет value="",
     и свёрнутая подпись получалась пустой (но с классом active) либо с висячей запятой
     рядом со страной (P2.2, 03.12.2026). У языка/роли подпись совпадает с кодом, поэтому
     их подпись не меняется. */
  const labels = new Map(boxes.map(cb => [cb.value, chipLabelEl(cb)?.textContent.trim()
    || (cb.value === '' ? 'Не указано' : cb.value)]));
  const order = boxes.map(cb => labels.get(cb.value));
  let last = '';
  store.subscribe(() => {
    /* pickSummary фильтрует order по выбранным значениям; переводим выбор в подписи,
       чтобы пустая страна не давала пустую строку/лишнюю запятую. Состояние берём из
       store.get(): единственный источник правды, даже если подписчиков несколько. */
    const selected = new Set([...store.get()[key]].map(v => labels.get(v) ?? v));
    const text = pickSummary(selected, order);
    if (text !== last) { last = text; el.textContent = text; el.classList.toggle('active', text !== 'все'); }
  });
}

const nonitBtn = document.getElementById('nonit-toggle');
if (nonitBtn) nonitBtn.addEventListener('click', () => {
  const showNonIt = !store.get().showNonIt;
  nonitBtn.classList.toggle('active', showNonIt);
  store.update({ showNonIt });
});

/* Скрыть откликнутые. Это НЕ CRM-статус: не пишем в marks и не трогаем журнал.
   В режиме «Мои» (status='mine') кнопка disabled — там уже только отклики, и флаг
   дал бы пустую выдачу без объяснения. `filterVacancies` дополнительно игнорирует
   флаг в mine, поэтому даже старое состояние не может обнулить режим. */
const hideAppliedBtn = document.getElementById('hide-applied-toggle');
if (hideAppliedBtn) {
  hideAppliedBtn.addEventListener('click', () => {
    if (hideAppliedBtn.disabled) return;
    const hideApplied = !store.get().hideApplied;
    hideAppliedBtn.classList.toggle('active', hideApplied);
    store.update({ hideApplied });
  });
  store.subscribe(s => {
    const mine = s.status === 'mine';
    hideAppliedBtn.disabled = mine;
    hideAppliedBtn.classList.toggle('active', s.hideApplied && !mine);
    hideAppliedBtn.title = mine
      ? 'В режиме «Мои» уже только отклики'
      : 'Скрыть вакансии, на которые уже есть отклик (журнал или метка)';
  });
}

const salMinEl  = document.getElementById('sal-min');
const salMaxEl  = document.getElementById('sal-max');
const salMinVal = document.getElementById('sal-min-val');
const salMaxVal = document.getElementById('sal-max-val');

salMinEl.addEventListener('input', () => {
  const minSal = +salMinEl.value;
  let { maxSal } = store.get();
  if (minSal > maxSal) { maxSal = minSal; salMaxEl.value = minSal; salMaxVal.textContent = fmtK(maxSal); }
  salMinVal.textContent = fmtK(minSal);
  store.update({ minSal, maxSal });
});
salMaxEl.addEventListener('input', () => {
  const maxSal = +salMaxEl.value;
  let { minSal } = store.get();
  if (maxSal < minSal) { minSal = maxSal; salMinEl.value = maxSal; salMinVal.textContent = fmtK(minSal); }
  salMaxVal.textContent = fmtK(maxSal);
  store.update({ minSal, maxSal });
});
salMinVal.textContent = fmtK(0);
salMaxVal.textContent = fmtK(SAL_MAX);

/* ── Валюты показа зарплат — МУЛЬТИВЫБОР: вилка печатается в КАЖДОЙ выбранной валюте
   (`model.js::fmtSalMulti`), свёрнуто набор видно в подписи `<summary>`.
   ПЕРВАЯ выбранная (порядок разметки) — валюта ШКАЛЫ ползунка и сортировки: вилки
   сравниваются в одной валюте, и это же число уходит в `comparableSalary`.
   ИНВАРИАНТ: SAL_MAX приходит из Python уже В РУБЛЯХ (feed.py::_salary_slider_max), поэтому
   здесь ровно одна конверсия RUB -> валюта шкалы. Раньше это число было максимумом по СЫРЫМ
   вилкам разных валют, и та же строка конвертировала узбекские сумы как рубли. ── */
const curBoxes = [...document.querySelectorAll('.cur-cb')];

function pickedCurs() {
  return curBoxes.filter(cb => cb.checked).map(cb => cb.value);
}

/* Подпись свёрнутой группы — выбранные валюты в порядке разметки. */
function curSummary(curs) {
  const el = document.getElementById('cur-summary');
  if (!el) return;
  el.textContent = curBoxes.filter(cb => curs.includes(cb.value))
    .map(cb => cb.parentElement.textContent.trim()).join(' ') || CUR_DEFAULT;
}

function rescaleSalary(curs) {
  const cur = curs[0];
  const max = Math.round(convert(SAL_MAX, 'RUR', cur));
  salMinEl.max = max; salMaxEl.max = max;
  salMinEl.value = 0; salMaxEl.value = max;
  salMinVal.textContent = fmtK(0);
  salMaxVal.textContent = fmtK(max);
  store.update({ minSal: 0, maxSal: max, salMax: max, displayCurs: curs });
}

/* Сброс набора к дефолту (рубль) — из `resetFilters`, чтобы дефолт не был закодирован дважды. */
function resetCurs() {
  curBoxes.forEach(cb => { cb.checked = cb.value === CUR_DEFAULT; });
  curSummary([CUR_DEFAULT]);
}
/* Активация пилюли: `active` — ровно на одной кнопке группы (снять с соседей, зажечь нажатой).
   Блок был скопирован пять раз подряд (`[data-cur]`/`[data-sort]`/`[data-status]`/`[data-source]`,
   аудит 2026-09-22, §3.3): теперь одна функция на все группы. Группы-селекты и мультивыбор
   валют в подсветке не нуждаются — состояние видно по самой выпадашке/набору галочек. */
function activate(btn) {
  btn.closest('.sched-btns')?.querySelectorAll('.sched-btn').forEach(b => { b.classList.remove('active'); });
  btn.classList.add('active');
}

/* Дефолты пилюль — ОДИН список на три роли: атрибут группы в разметке, значение, которое
   зажигается, и ключ состояния ленты. Раньше дефолты были закодированы дважды (разметка +
   resetFilters против store), а два селектора из пяти брались без null-guard: удаление кнопки
   из разметки роняло сброс TypeError-ом (аудит 2026-09-22, §5). */
const UI_DEFAULTS = [['data-sort', 'none', 'sort'], ['data-status', 'all', 'status']];
/* Сброс группы к дефолту: зажечь дефолтную пилюлю, а если её нет в разметке — просто снять
   активность со всей группы (единый null-guard вместо падения). */
function resetPills(attr, value) {
  const def = document.querySelector(`[${attr}="${value}"]`);
  if (def) { activate(def); return; }
  document.querySelectorAll(`[${attr}]`).forEach(b => { b.classList.remove('active'); });
}

/* Смена набора: пустым он быть НЕ МОЖЕТ (печатать нечего) — последнюю галочку возвращаем на
   месте, ровно как прежние пилюли не давали снять единственную активную валюту. */
curBoxes.forEach(cb => {
  cb.addEventListener('change', () => {
    if (!curBoxes.some(b => b.checked)) cb.checked = true;
    const curs = pickedCurs();
    curSummary(curs);
    rescaleSalary(curs);
  });
});
curSummary(pickedCurs());   /* подпись при загрузке: набор уже проставлен `checked` в разметке */

/* Группы-селекты: смена значения сразу пишет код фильтра в состояние (ре-фильтр идёт по всей
   выдаче). Селект отдельного класса-подсветки не требует — видно выбранную опцию. */
for (const [id, key] of SELECT_GROUPS) {
  const sel = document.getElementById(id);
  if (sel) sel.addEventListener('change', () => {
    if (key === 'source') applySource(sel.value);
    else store.update({ [key]: sel.value });
  });
}

/* Пилюли-переключатели: группы `[data-sort]`/`[data-status]` отличались только атрибутом и
   ключом состояния (аудит 2026-09-22, §3.3). Атрибут и есть ключ `dataset`, второй столбец —
   ключ состояния.
   ЛОВУШКА: `#mine-toggle` (инжектится оверлеем ПОЗЖЕ, несёт `data-status="mine"`) — свой
   тоггл-обработчик; общий цикл идёт по разметке на старте и доинжектенных кнопок не видит. */
const PILL_GROUPS = [['sort', 'sort'], ['status', 'status']];
for (const [attr, key] of PILL_GROUPS) {
  document.querySelectorAll(`[data-${attr}]`).forEach(btn => {
    btn.addEventListener('click', () => {
      activate(btn);
      store.update({ [key]: btn.dataset[attr] });
    });
  });
}

/* Город тоже зависит от портала: в общем списке к hh подмешивались города talanto/ATS
   (Aachen, AU-Sydney), выбрать их при фильтре hh было нельзя — получался ноль. Список
   перестраиваем по VACANCIES выбранного source; выбранный из списка город, которого у
   нового портала нет, снимаем, как и страну. Набранный вручную фрагмент не трогаем. */
const cityInput = document.getElementById('city-inp');
const cityList = document.getElementById('city-list');
let citySet = new Set();
let lastCitySource = null;

/* Пересобрать datalist под портал. Стор не трогает: точный город, которого у нового
   портала нет, снимает `sourcePatch` вместе с источником и страной (R2-P2.2). */
function syncCityOptions(source = store.get().source) {
  if (source === lastCitySource) return;
  lastCitySource = source;
  const cities = citiesForSource(VACANCIES, source);
  citySet = new Set(cities);
  if (cityList) {
    cityList.replaceChildren(...cities.map(city => {
      const option = document.createElement('option');
      option.value = city;
      return option;
    }));
  }
}

/* Браузер восстанавливает не только `<select>`, но и `checked` флажков стран и текст города —
   тоже без change/input. Стор — источник правды: без сверки на экране стояли зажжённые
   пилюли при подписи «все», а поле города показывало город, не участвующий в фильтре (P3.1).
   Восстановление бывает ПОСЛЕ выполнения скрипта, поэтому зовём на тех же событиях, что и
   селекты, и следующим тиком. Сверка идёт только стор -> DOM: `resetFilters` чистит и стор,
   и разметку, поэтому сброс не воскрешается. */
function syncRestoredFilters() {
  syncRestoredSelects();
  const { countries, city } = store.get();
  for (const cb of countryBoxes) {
    const checked = countries.has(cb.value);
    if (cb.checked !== checked) cb.checked = checked;
  }
  if (cityInput && cityInput.value !== city) cityInput.value = city;
}
syncCountryOptions();
syncCityOptions();
syncRestoredFilters();
window.addEventListener('pageshow', syncRestoredFilters);
window.addEventListener('load', syncRestoredFilters);
setTimeout(syncRestoredFilters, RESTORE_SYNC_DELAY_MS);

/* Город: выбор из datalist даёт ТОЧНОЕ имя (cityExact), свободный ввод — поиск по подстроке
   («сан» -> Санкт-Петербург). Дебаунс как у поиска: ре-фильтр идёт по всей выдаче. */
(() => {
  const inp = cityInput;
  if (!inp) return;
  let t = null;
  inp.addEventListener('input', () => {
    clearTimeout(t);
    t = setTimeout(() => {
      const city = inp.value.trim();
      store.update({ city, cityExact: citySet.has(city) });
    }, FILTER_INPUT_DEBOUNCE_MS);
  });
})();

const resumeBtn = document.getElementById('resume-toggle');
resumeBtn.addEventListener('click', () => {
  const resumeOnly = !store.get().resumeOnly;
  resumeBtn.classList.toggle('active', resumeOnly);
  store.update({ resumeOnly });
});

const matchBtn = document.getElementById('match-toggle');
if (matchBtn) matchBtn.addEventListener('click', () => {
  const matchSort = !store.get().matchSort;
  matchBtn.classList.toggle('active', matchSort);
  store.update({ matchSort });   /* совпадение — основной ключ; зарплата ↑/↓ остаётся вторичным */
});

function resetFilters() {
  /* Один проход по выдаче пересчитывает ВСЕ профильные поля (статус, чат, отклик), а не только
     статусы: сброс профилей оставлял чаты и отклики от прежнего аккаунта до следующего тика
     оверлея. До store.update — ре-рендер должен увидеть уже общие значения. */
  recomputeForAccounts(new Set());
  /* Состояние сброса: ключи пилюль дописывает цикл ниже (из UI_DEFAULTS) — так значение
     дефолта не разъезжается между разметкой, UI и стором. */
  const state = {
    minSal: 0, maxSal: SAL_MAX, salMax: SAL_MAX, city: '', cityExact: false,
    dateFrom: '', dateTo: '', matchSort: false, resumeOnly: false, search: [],
    showNonIt: false, hideApplied: false, chatFilter: '', accountFilter: new Set(),
    countries: new Set(), newOnly: false,
    displayCurs: [CUR_DEFAULT],          /* валюты показа — галочки ставит resetCurs ниже */
  };
  store.get().langs.clear();
  store.get().exps.clear();
  store.get().emps.clear();
  store.get().roles.clear();
  store.get().countries.clear();
  document.querySelectorAll('.lang-cb, .role-cb, .country-cb').forEach(cb => { cb.checked = false; });
  nonitBtn?.classList.remove('active');
  hideAppliedBtn?.classList.remove('active');
  salMinEl.max = SAL_MAX; salMaxEl.max = SAL_MAX;          /* валюта -> дефолт RUB */
  salMinEl.value = 0; salMaxEl.value = SAL_MAX;
  salMinVal.textContent = fmtK(0); salMaxVal.textContent = fmtK(SAL_MAX);
  for (const [attr, value, key] of UI_DEFAULTS) { resetPills(attr, value); state[key] = value; }
  for (const [id, key, def] of SELECT_GROUPS) {           /* селекты: дефолт — значением */
    const sel = document.getElementById(id);
    if (sel) sel.value = def;
    state[key] = def;
  }
  resetCurs();                                            /* валюты: дефолт — набором галочек */
  const ci = document.getElementById('city-inp');
  if (ci) ci.value = '';
  resumeBtn.classList.remove('active');
  if (matchBtn) matchBtn.classList.remove('active');
  document.getElementById('new-toggle')?.classList.remove('active');
  /* Фасеты портала возвращаем вместе со стором: подписки на смену source больше нет
     (R2-P2.2), и без этого группа стран оставалась скрытой после сброса с hh. */
  syncCountryOptions(state.source, state.countries);
  syncCityOptions(state.source);
  /* `#search-input` живёт в разметке липкой полосы (templates/feed.html.j2), поэтому guard
     на его отсутствие больше не нужен. */
  document.getElementById('search-input').value = '';
  store.update(state);
}
window.resetFilters = resetFilters;   /* вызывается из onclick в feed.html.j2 */

/* ── IDEA.2 «Новые с прошлого визита» ────────────────────────────────────────────────
   Полный список длинных id уже превышает квоту localStorage. IndexedDB хранит точные
   ключи без хеш-коллизий. Чтение и замена — одна транзакция даже при двух вкладках. */
const newGroup = document.getElementById('new-group');
const newToggle = document.getElementById('new-toggle');
const ghostIds = new Set();
let seenDirty = false;
function showNew(previous) {
  if (!previous) return;   /* первый визит задаёт базу */
  let count = 0;
  for (const v of VACANCIES) {
    if (v._synthetic || previous.has(v.id)) continue;
    v._new = true;
    bustCard(v.id);
    count++;
  }
  if (!count) return;
  if (newGroup) newGroup.hidden = false;
  const label = document.getElementById('new-count');
  if (label) label.textContent = String(count);
  store.update({});
}
function historyError() {
  const note = document.getElementById('seen-error');
  if (note) note.hidden = false;
}
function saveSeen(initial = false) {
  seenDirty = false;
  try {
    if (!globalThis.indexedDB) {
      /* Ограниченные браузеры: компактные ленты всё ещё работают без IndexedDB. */
      const old = initial && JSON.parse(localStorage.getItem(SEEN_KEY) || 'null');
      localStorage.setItem(SEEN_KEY, JSON.stringify(VACANCIES.map(v => v.id)));
      if (Array.isArray(old)) showNew(new Set(old));
      return;
    }
    const request = indexedDB.open(SEEN_KEY, 1);
    request.onupgradeneeded = () => request.result.createObjectStore('visits');
    request.onerror = historyError;
    request.onsuccess = () => {
      const db = request.result;
      const tx = db.transaction('visits', 'readwrite');
      db.close();
      tx.onabort = historyError;
      const visits = tx.objectStore('visits');
      if (initial) {
        const ids = visits.get('ids');
        const ghosts = visits.get('ghosts');
        tx.oncomplete = () => {
          if (!ids.result) return;
          for (const id of ghosts.result || []) ids.result.add(id);
          showNew(ids.result);
        };
        const current = new Set();
        for (const v of VACANCIES) if (!v._synthetic) current.add(v.id);
        visits.put(current, 'ids');
      }
      visits.put(ghostIds, 'ghosts');
    };
  } catch { historyError(); }
}
saveSeen(true);
if (newGroup && newToggle) {
  newToggle.addEventListener('click', () => {
    const newOnly = !store.get().newOnly;
    newToggle.classList.toggle('active', newOnly);
    store.update({ newOnly });
  });
  store.subscribe(s => {
    newToggle.classList.toggle('active', s.newOnly);
    if (s.newOnly) newGroup.hidden = false;
  });
}

/* ── IDEA.1 «Сохранённые наборы фильтров» ────────────────────────────────────────────
   Подборка — JSON-снимок всех фильтров (model.js::snapshotFilters) и имя. Хранение
   локальное: работает и из `file://`, и без сервера; сохранение по тому же имени
   обновляет ровно одну подборку, удаление трогает только выбранную. */
function readPresets() {
  try {
    const raw = JSON.parse(localStorage.getItem(PRESET_KEY) || '[]');
    return Array.isArray(raw)
      ? raw.filter(p => p && typeof p.name === 'string' && p.filters && typeof p.filters === 'object')
      : [];
  } catch { return []; }
}
let presets = readPresets();
function savePresets(next) {
  try { localStorage.setItem(PRESET_KEY, JSON.stringify(next)); }
  catch {
    presetMessage('Не удалось сохранить изменения в браузере');
    return false;
  }
  presets = next;
  return true;
}
const presetSel = document.getElementById('preset-sel');
const presetName = document.getElementById('preset-name');
const presetSave = document.getElementById('preset-save');
const presetDelete = document.getElementById('preset-delete');
const presetStatus = document.getElementById('preset-status');
let _presetMsgTimer = null;
function presetMessage(text) {
  if (!presetStatus) return;
  presetStatus.textContent = text;
  clearTimeout(_presetMsgTimer);
  _presetMsgTimer = setTimeout(() => { presetStatus.textContent = ''; }, PRESET_STATUS_MS);
  _presetMsgTimer?.unref?.();   /* node:test не должен ждать декоративный таймер */
}
function renderPresetOptions(selected = '') {
  if (!presetSel) return;
  const placeholder = document.createElement('option');
  placeholder.value = '';
  placeholder.textContent = '— выберите —';
  presetSel.replaceChildren(placeholder, ...presets.map(p => {
    const option = document.createElement('option');
    option.value = p.name;
    option.textContent = p.name;
    return option;
  }));
  presetSel.value = presets.some(p => p.name === selected) ? selected : '';
}

/* Записать снимок фильтров в элементы управления. Нужен и подборкам, и восстановлению:
   стор — источник правды, но разметка (селекты, чекбоксы, ползунки) без этого осталась бы
   на прежних значениях. */
function writeFilterDom(patch) {
  for (const [id, key] of SELECT_GROUPS) {
    const sel = document.getElementById(id);
    if (sel && patch[key] !== undefined) sel.value = patch[key];
  }
  const checkboxGroups = [
    ['.lang-cb:not(.exp-cb):not(.emp-cb)', 'langs'],
    ['.exp-cb', 'exps'],
    ['.emp-cb', 'emps'],
    ['.role-cb', 'roles'],
    ['.country-cb', 'countries'],
  ];
  for (const [selector, key] of checkboxGroups) {
    const set = patch[key] || new Set();
    document.querySelectorAll(selector).forEach(cb => { cb.checked = set.has(cb.value); });
  }
  const curs = patch.displayCurs?.length ? patch.displayCurs : [CUR_DEFAULT];
  curBoxes.forEach(cb => { cb.checked = curs.includes(cb.value); });
  curSummary(curs);
  const salMax = Number.isFinite(patch.salMax) ? patch.salMax : store.get().salMax;
  const minSal = Number.isFinite(patch.minSal) ? patch.minSal : store.get().minSal;
  const maxSal = Number.isFinite(patch.maxSal) ? patch.maxSal : store.get().maxSal;
  salMinEl.max = salMax; salMaxEl.max = salMax;
  salMinEl.value = minSal; salMaxEl.value = maxSal;
  salMinVal.textContent = fmtK(minSal);
  salMaxVal.textContent = fmtK(maxSal);
  const searchInput = document.getElementById('search-input');
  if (searchInput) searchInput.value = (patch.search || []).join(' ');
  if (cityInput) cityInput.value = patch.city ?? '';
  for (const [id, value] of [['date-from', patch.dateFrom], ['date-to', patch.dateTo]]) {
    const el = document.getElementById(id);
    if (el && value !== undefined) el.value = value;
  }
  resetPills('data-sort', patch.sort ?? store.get().sort);
  resetPills('data-status', patch.status ?? store.get().status);
  nonitBtn?.classList.toggle('active', !!patch.showNonIt);
  hideAppliedBtn?.classList.toggle('active', !!patch.hideApplied && patch.status !== 'mine');
  resumeBtn.classList.toggle('active', !!patch.resumeOnly);
  matchBtn?.classList.toggle('active', !!patch.matchSort);
  newToggle?.classList.toggle('active', !!patch.newOnly);
}

/* Итоговый набор стран/города под портал — общий для смены портала и подборки. */
function facetPatch(raw = {}) {
  const source = raw.source ?? store.get().source;
  const facet = countryFacet(source);
  const countries = countriesForFacet(raw.countries ?? store.get().countries, facet);
  const cities = new Set(citiesForSource(VACANCIES, source));
  let { city, cityExact } = { city: raw.city ?? store.get().city,
                              cityExact: raw.cityExact ?? store.get().cityExact };
  if (cityExact && city && !cities.has(city)) { city = ''; cityExact = false; }
  return { ...raw, source, countries, city, cityExact };
}

function applyPreset(name) {
  const entry = presets.find(p => p.name === name);
  if (!entry) return;
  /* Снимок мог быть сохранён старой версией: недостающие поля берём из текущих, чтобы
     подборка не обнулила фильтр, о котором тогда ещё не знала. */
  const parsed = filtersFromSnapshot({ ...snapshotFilters(store.get()), ...entry.filters });
  if (!parsed) { presetMessage('Подборка повреждена — пересохраните её'); return; }
  const patch = facetPatch(parsed);
  /* Профиль в подборке мог отличаться: статус, чат и дата отклика пересчитываются ДО
     store.update, иначе карточки покажут данные прежнего аккаунта (RFC-004 / R2-P2.3). */
  recomputeForAccounts(patch.accountFilter || new Set());
  refreshChatFilter();
  writeFilterDom(patch);
  syncCountryOptions(patch.source, patch.countries);
  syncCityOptions(patch.source);
  store.update(patch);
  if (presetName) presetName.value = name;
  presetMessage(`Применена подборка «${name}»`);
}

function savePreset() {
  const name = (presetName?.value || '').trim();
  if (!name) {
    presetName?.focus();
    presetMessage('Введите название подборки');
    return;
  }
  const entry = { name, filters: snapshotFilters(store.get()) };
  const next = readPresets();
  const idx = next.findIndex(p => p.name === name);
  if (idx >= 0) next[idx] = entry; else next.push(entry);
  if (!savePresets(next)) return;
  renderPresetOptions(name);
  presetMessage(idx >= 0 ? `«${name}» обновлена` : `«${name}» сохранена`);
}

function deletePreset() {
  const name = presetSel?.value || (presetName?.value || '').trim();
  const next = readPresets();
  const idx = next.findIndex(p => p.name === name);
  if (idx < 0) { presetMessage('Выберите подборку для удаления'); return; }
  next.splice(idx, 1);
  if (!savePresets(next)) return;
  renderPresetOptions('');
  if (presetName) presetName.value = '';
  presetMessage(`«${name}» удалена; остальные подборки сохранены`);
}

if (presetSave) presetSave.addEventListener('click', savePreset);
if (presetDelete) presetDelete.addEventListener('click', deletePreset);
if (presetSel) presetSel.addEventListener('change', () => {
  const name = presetSel.value;
  if (name) applyPreset(name);
});
presetName?.addEventListener('keydown', e => {
  if (e.key === 'Enter') { e.preventDefault(); savePreset(); }
});
renderPresetOptions();

/* ── Поиск по названию/компании — живёт в ЛИПКОЙ полосе, а не в панели фильтров:
      панель сворачивается, а поиск нужен всегда. Сам `#search-input` — в разметке полосы
      (templates/feed.html.j2, перед .toolbar-spacer): поле, созданное из JS, жило только до
      первой полосы с разметкой и требовало фолбэка на сворачиваемую панель. Здесь остаётся
      только привязка дебаунса: ре-фильтр идёт по всей выдаче. ── */
(function initSearch() {
  const inp = document.getElementById('search-input');
  let t = null;
  inp.addEventListener('input', () => {
    clearTimeout(t);
    t = setTimeout(() => {
      const search = inp.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
      store.update({ search });
    }, FILTER_INPUT_DEBOUNCE_MS);
  });
})();

/* ── Тема: тёмная (по умолчанию) / светлая ──
   Переключатель в шапке: иконка показывает ТЕКУЩУЮ тему (луна = сейчас тёмная), подпись
   кнопки говорит, что произойдёт по клику. Палитра целиком в CSS-токенах, поэтому здесь
   меняется один атрибут на <html>. Единственное, что нельзя отдать CSS, — тона, которые
   считаются под контраст с подложкой (цвет технологии, бейдж возраста): их пересчитывает
   view.js, поэтому подложку берём из самих токенов, а не дублируем константой в JS. */
(function initTheme() {
  const btn = document.getElementById('theme-toggle');
  const KEY = 'feed.theme';
  const apply = theme => {
    const light = theme === 'light';
    document.documentElement.dataset.theme = light ? 'light' : 'dark';
    if (btn) {
      btn.setAttribute('aria-label', light ? 'Включить тёмную тему' : 'Включить светлую тему');
      btn.setAttribute('aria-pressed', String(light));
    }
    const paper = getComputedStyle(document.documentElement).getPropertyValue('--paper').trim();
    setThemePaper(paper);
  };
  apply(localStorage.getItem(KEY) === 'light' ? 'light' : 'dark');
  btn?.addEventListener('click', e => {
    const next = document.documentElement.dataset.theme === 'light' ? 'dark' : 'light';
    const swap = () => {
      localStorage.setItem(KEY, next);
      apply(next);
      store.update({});                  /* перерисовать карточки с пересчитанными тонами */
    };
    runThemeTransition(swap, e.currentTarget);
  });
})();

/* ── Панель фильтров: сворачивание + счётчик активных ──
   Панель занимала 40% экрана на 1600px и 77% на 900px, оставаясь липкой при прокрутке.
   Теперь она обычный блок, который можно свернуть; состояние помнится между сессиями,
   а счётчик на кнопке не даёт забыть, что выдача урезана свёрнутыми фильтрами. */
(function initFiltersPanel() {
  const btn = document.getElementById('filters-toggle');
  const panel = document.getElementById('filter-bar');
  const badge = document.getElementById('filters-count');
  if (!btn || !panel) return;
  const KEY = 'feed.filtersOpen';
  const apply = open => {
    panel.hidden = !open;
    btn.setAttribute('aria-expanded', String(open));
  };
  apply(localStorage.getItem(KEY) !== '0');
  btn.addEventListener('click', () => {
    const open = panel.hidden;                    /* было скрыто -> открываем */
    apply(open);
    localStorage.setItem(KEY, open ? '1' : '0');
  });
  if (badge) {
    store.subscribe(s => {
      const n = countActiveFilters(s);
      badge.textContent = String(n);
      badge.hidden = n === 0;
    });
  }
})();

/* ── Экспорт/импорт отметок ── */
const expBtn = document.getElementById('marks-export');
if (expBtn) expBtn.addEventListener('click', () => exportMarks(store.get().marks));
const impInput = document.getElementById('marks-import');
if (impInput) impInput.addEventListener('change', async e => {
  const file = e.target.files?.[0];
  e.target.value = '';
  if (!file) return;
  const marks = await importMarks(file);
  if (!marks) { alert('Не удалось прочитать marks.json'); return; }
  store.update({ marks });
  persist();
});

/* ── Подхватить marks.json с сервера (serve-режим): GET того же эндпоинта, что и pushServer.
   Прежний отдельный GET-хелпер отметок был второй реализацией marks.js::pullJson (тела
   совпадали символ в символ, различался только путь) — аудит 2026-09-22, §3.4. ── */
async function initSync() {
  const disk = await pullJson('api/marks');
  if (disk === null) { setSync('local'); return; }
  /* Встроенный снимок не является правкой: не воскрешать удалённые отметки.
     Сохраняем действия до завершения GET и неотправленные изменения после F5. */
  const merged = applyMarksPatch(restorePendingMarks(disk), marksDiff(store.get().marks, _syncedMarks));
  _syncedMarks = disk;
  store.update({ marks: merged, serverMode: true });
  saveLocal(merged);
  const pending = marksDiff(merged, disk);
  rememberPendingMarks(pending);
  if (isEmptyMarksPatch(pending)) setSync('ok'); else persist();
}

/* Локальная дата 'YYYY-MM-DD' (по часовому поясу пользователя, не UTC — иначе у полуночи
   съезжает на день). Для пресетов календаря. */
function ymd(d) {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}

/* Журнал откликов -> обогащение существующих карточек + синтез «призраков» для откликов
   на вакансии, которых нет в текущем сборе (видны в «Мои отклики» и под чат-фильтрами).
   Свёртка журнала и форма карточки — в model.js (чистые, под тестом). */
function applyJournal(applied) {
  let count = 0;
  const filter = store.get().accountFilter;
  for (const [id, a] of Object.entries(journalById(applied))) {
    let v = V_MAP[id];
    if (!v) {
      v = syntheticCard(id, a); VACANCIES.push(v); V_MAP[id] = v;
      /* Призрак пришёл из журнала, а не из новой публикации: запоминаем, чтобы при
         следующем визите он не всплыл как «новый». */
      ghostIds.add(id); seenDirty = true;
    }
    /* Отклик ПО АККАУНТАМ (RFC-004): показываемая запись (дата, via) — профиля из фильтра;
       полный набор accounts остаётся для метки-конфликта. Пересчёт при смене фильтра — ниже. */
    v.appliedByAcct = a.byAcct;
    v.appliedAccounts = a.accounts;
    v.applied = effectiveApplied(a.byAcct, filter, a.accounts);
    bustCard(id); count++;
  }
  return count;
}

/* Панель аккаунтов hh.ru (RFC-004): баннер «нужен вход», сводка по меткам и чипы-фильтры
   по профилю. Рисуется только при ≥2 аккаунтах — с одним лента прежняя. Идемпотентна:
   ре-полл оверлея перерисовывает её на месте. */
const SESSION_WORD = { ok: '', expired: 'нужен вход', foreign: 'чужая сессия', unknown: 'вход не проверен' };
/* Пересчитать показываемые по выбранным профилям поля карточек (RFC-004): статус, чат и отклик
   у вакансии берутся у профиля из фильтра, а не у основного аккаунта. Было три копии одного
   прохода по всей выдаче (статусы / чаты / отклики, аудит 2026-09-22, §3.3), причём отклики
   пересчитывались построчно тем же effectiveApplied, что вызывающий (applyJournal) уже применил.

   Флаги для вызывающих: `changed` — изменился хоть один показываемый СТАТУС (нужен ре-рендер
   бейджей), `any` — нашлась хоть одна вакансия с чатом или откликом по аккаунтам (на первом
   полле это тоже повод перерисовать список). */
function recomputeForAccounts(filter = store.get().accountFilter) {
  let changed = false, any = false;
  for (const v of VACANCIES) {
    if (v.statusByAcct) {
      const st = effectiveStatus(v.statusByAcct, filter);
      if (v.status !== st) { v.status = st; bustCard(v.id); changed = true; }
    }
    /* Чат — объект (на ре-полле новый инстанс), поэтому переустанавливаем и бустим карточку
       безусловно: под фильтром acc2 показываем чат и его дату у acc2, а не у основного
       (иначе на бейдже отказа светилась бы дата main). */
    if (v.chatByAcct) {
      v.chat = effectiveChat(v.chatByAcct, filter);
      bustCard(v.id); any = true;
    }
    /* Время ЖИВОГО ответа HR — тоже свой у каждого профиля. Испечённый `hr_ts` собран из
       чатов основного; под фильтром acc2 он показывал бы дату чужого ответа. */
    if (v.hrByAcct) {
      const ts = effectiveHr(v.hrByAcct, filter);
      if (v.hr_ts !== ts) { v.hr_ts = ts; bustCard(v.id); any = true; }
    }
    /* Отклик: дата и via на бейдже 📮, счётчик «Показать (N)» и фильтр по периоду — по
       выбранному профилю, а не по самому раннему среди всех. */
    if (v.appliedByAcct) {
      v.applied = effectiveApplied(v.appliedByAcct, filter, v.appliedAccounts);
      bustCard(v.id); any = true;
    }
  }
  return { changed, any };
}

/* Счётчики чипов «Чаты» из ЭФФЕКТИВНОГО чата (под текущим фильтром профиля): ждут ответа,
   личные (живой человек, открыт), с контактами. Под фильтром acc2 считаются чаты acc2.
   «Личный» считает model.js::isPersonalChat — то же правило, что отбирает ветка
   `chatFilter === 'personal'` в filterVacancies, иначе счётчик на чипе расходился бы с выдачей. */
function chatCounts() {
  let count = 0, personal = 0, contacts = 0;
  for (const v of VACANCIES) {
    const info = v.chat;
    if (!info) continue;
    if (info.contact) contacts++;
    if (info.needs_reply) {
      count++;
      if (isPersonalChat(info)) personal++;
    }
  }
  return { count, personal, contacts };
}

/* Единый конвейер «пересчёт -> chatCounts -> injectChatFilter»: он был написан дважды
   (setAccountFilter и initOverlay) и условия вставки уже разъехались — `|| count` против
   `waiting || contacts`. Условие одно: группа нужна, если есть что показать (ждут ответа или
   есть контакты). Существующую группу injectChatFilter освежает на месте (идемпотентен),
   поэтому счётчики не застревают на числах прежнего профиля, когда чатов стало ноль.
   Возвращает «есть что показать» — по нему initOverlay решает, перерисовывать ли список. */
function refreshChatFilter() {
  const { count, personal, contacts } = chatCounts();
  const show = !!(count || contacts);
  if (show || document.getElementById('chat-group')) injectChatFilter(count, personal, contacts);
  return show;
}

/* Сменить фильтр профилей: СНАЧАЛА пересчитать статусы/чаты/отклики под новый набор, обновить
   счётчики чипов «Чаты», потом обновить стор — чтобы ре-рендер списка и подписчики (счётчик
   «Показать (N)») увидели уже верные значения (подписчик render зарегистрирован раньше). */
function setAccountFilter(next) {
  recomputeForAccounts(next);
  refreshChatFilter();
  store.update({ accountFilter: next });
}

/* Каркас группы фильтров: вернуть существующую (ре-полл оверлея перерисовывает на месте)
   или создать и вставить в начало панели. Блок «создать `.filter-group` и вставить» был
   скопирован в трёх инжектах (панель профилей, чипы чатов, «Мои отклики») — аудит 2026-09-22,
   §3.3. null — панели фильтров в разметке нет, инжектить некуда. */
function filterGroup(id) {
  const bar = document.querySelector('.filter-bar');
  if (!bar) return null;
  let g = document.getElementById(id);
  if (!g) {
    g = document.createElement('div');
    g.className = 'filter-group';
    g.id = id;
    bar.insertBefore(g, bar.firstChild);
  }
  return g;
}

/* Последний снимок данных оверлея {accounts, applied, statuses}: по нему панель профилей
   перерисовывается при смене выбора (подписка ниже). */
let _accData = null;
let _accSubscribed = false;
/* Выпадающий список профилей с чекбоксами — можно выбрать один или несколько (RFC-004).
   `<details>` даёт открытие/закрытие без своего JS. Идемпотентна: ре-полл оверлея перерисовывает
   на месте, сохраняя выбор (из store) и открытость (запоминаем перед перерисовкой).
   Аргументов нет: данные — тот же `_accData`, который заполняет вызывающий; три параметра
   дублировали его поля (аудит 2026-09-22, §3.3). */
function renderAccountsPanel() {
  const { accounts, applied, statuses } = _accData || {};
  if (!accounts || accounts.length < 2) return;
  /* Главный переключатель страницы — В ШАПКЕ (`#acc-slot`, решение владельца 24.09.2026): от
     профиля зависят статусы, чаты, даты и все счётчики, и свёрнутая панель фильтров его прятать
     не должна. Фолбэк — группа в панели: старый feed.html без слота (бандл новее каркаса). */
  const slot = document.getElementById('acc-slot');
  const g = slot || filterGroup('acc-group');
  if (!g) return;
  if (!_accSubscribed) {     /* выбор профиля -> перерисовать сводку/чекбоксы (render уже отфильтрует) */
    _accSubscribed = true;
    let prev = store.get().accountFilter;
    store.subscribe(s => {
      if (s.accountFilter !== prev) { prev = s.accountFilter; if (_accData) renderAccountsPanel(); }
    });
  }
  const stats = crmStats(applied, statuses);
  /* «Ждут ответа» — по чату КАЖДОГО профиля, мимо фильтра: чипы «Чаты» считают только выбранный
     профиль, а у второго резюме автоответов нет — его письма нельзя прятать за переключателем. */
  const waiting = waitingByAccount(VACANCIES);
  const waitAll = Object.values(waiting).reduce((n, k) => n + k, 0);
  const sel = store.get().accountFilter || new Set();
  const anyWarn = accounts.some(a => a.session && a.session !== 'ok');
  const summary = sel.size === 0 ? 'все' : accounts.filter(a => sel.has(a.code))
    .map(a => a.label).join(', ');
  const row = a => {
    const s = stats[a.code] || { applied: 0, invited: 0, rejected: 0, other: 0 };
    const warn = a.session && a.session !== 'ok' ? ` ⚠ ${SESSION_WORD[a.session] || a.session}` : '';
    const wait = waiting[a.code] || 0;
    const pulse = pulseLine(a);          /* сегодня / окно 24ч / последний отклик / синк */
    return `<label class="acc-opt" title="За всё время: приглашений ${s.invited}, отказов ${s.rejected}, без исхода ${s.other}${warn}">`
         + `<input type="checkbox" data-acc="${esc(a.code)}"${sel.has(a.code) ? ' checked' : ''}>`
         + `<span>${esc(a.label)} · ${s.applied} <span class="acc-mini">📩${s.invited} ✖${s.rejected}</span>`
         + `${wait ? `<span class="acc-wait" title="Живой человек написал последним — ждёт ответа (как чип «👤 Личные»)">💬 ${wait}</span>` : ''}`
         + `${warn ? `<span class="acc-warn">${esc(warn)}</span>` : ''}`
         + `${pulse ? `<span class="acc-pulse">${esc(pulse)}</span>` : ''}</span></label>`;
  };
  /* A/B резюме за ОБЩИЙ период (crmStats выше — за всё время, у профилей оно несопоставимо). */
  const ab = abCompare(applied, statuses);
  let abHtml = '';
  if (ab) {
    const t = abText(ab, accounts);
    abHtml = `<div class="acc-ab"><div class="acc-ab-head">${esc(t.head)}</div>`
      + t.lines.map(l => `<div>${esc(l)}</div>`).join('')
      + `${t.note ? `<div class="acc-ab-note">${esc(t.note)}</div>` : ''}</div>`;
  }
  const wasOpen = g.querySelector('details')?.open || false;
  g.innerHTML = `<span class="filter-label">👥 ${slot ? 'Профиль' : 'Профили'}</span>`
    + `<details class="acc-dd"${wasOpen ? ' open' : ''}>`
    + `<summary class="acc-summary${sel.size ? ' active' : ''}">${anyWarn ? '⚠ ' : ''}`
    + `${esc(summary)}${waitAll ? ` · 💬${waitAll}` : ''} ▾</summary>`
    + `<div class="acc-menu">${accounts.map(row).join('')}${abHtml}`
    + '<button class="acc-clear" id="acc-clear">Сбросить</button></div></details>';
  for (const box of g.querySelectorAll('input[data-acc]')) {
    box.addEventListener('change', () => {
      const next = new Set(store.get().accountFilter || []);
      box.checked ? next.add(box.getAttribute('data-acc')) : next.delete(box.getAttribute('data-acc'));
      setAccountFilter(next);
    });
  }
  g.querySelector('#acc-clear')?.addEventListener('click', () => setAccountFilter(new Set()));
}

/* Контрол «Чаты ждут ответа»: показать только те вакансии, где работодатель написал
   последним. Отдельная кнопка — «лично» (деньги/переезд, бот отвечать не должен). */
function injectChatFilter(count, personal, contacts) {
  if (document.getElementById('chat-group')) {   /* ре-полл оверлея: освежить счётчики */
    document.getElementById('chat-personal').textContent = `👤 Личные (${personal})`;
    document.getElementById('chat-wait').textContent = `Все ждут ответа (${count})`;
    document.getElementById('chat-contact').textContent = `📞 С контактами (${contacts})`;
    return;
  }
  const g = filterGroup('chat-group');
  if (!g) return;
  g.innerHTML =
    '<span class="filter-label">💬 Чаты</span>' +
    '<div class="sched-btns">' +
    `<button class="sched-btn" id="chat-personal" title="Живой человек (без фризов: заглушек «свяжемся» и бот-интервью), чат открыт для ответа">👤 Личные (${personal})</button>` +
    `<button class="sched-btn" id="chat-wait">Все ждут ответа (${count})</button>` +
    '<button class="sched-btn" id="chat-manual">💰 Решай сам</button>' +
    `<button class="sched-btn" id="chat-contact" title="Рекрутёр оставил телефон/телеграм в переписке">📞 С контактами (${contacts})</button>` +
    '</div>';
  const set = f => () => store.update({ chatFilter: store.get().chatFilter === f ? '' : f });
  document.getElementById('chat-personal').addEventListener('click', set('personal'));
  document.getElementById('chat-wait').addEventListener('click', set('wait'));
  document.getElementById('chat-manual').addEventListener('click', set('manual'));
  document.getElementById('chat-contact').addEventListener('click', set('contact'));
  store.subscribe(s => {
    for (const [id, f] of [['chat-personal', 'personal'], ['chat-wait', 'wait'],
                           ['chat-manual', 'manual'], ['chat-contact', 'contact']]) {
      document.getElementById(id)?.classList.toggle('active', s.chatFilter === f);
    }
  });
}

/* «📮 Мои» — режим статуса отклика (решение владельца 24.09.2026). Раньше это была отдельная
   группа «Мои отклики за период» из 8 контролов первой строкой панели (на телефоне она и
   распирала страницу вбок), хотя по смыслу это ещё одно значение `status` — фильтр разбирает
   его тем же ключом. Теперь пилюля живёт в группе «Статус отклика», а строка периода (даты +
   пресеты) появляется только в режиме «Мои». Фолбэк — своя группа, если статусной в каркасе
   нет (`has_status` = false). Числа на кнопке при инжекте нет: единственный источник числа —
   подписка ниже (аудит 2026-09-22, §3.3). */
function injectAppliedControl() {
  if (document.getElementById('mine-toggle')) return;
  let pills = document.querySelector('.sched-btns [data-status="all"]')?.parentElement || null;
  let g = pills?.closest('.filter-group') || null;
  if (!g) {
    g = filterGroup('applied-group');
    if (!g) return;
    g.innerHTML = '<span class="filter-label">📮 Мои отклики</span><div class="sched-btns"></div>';
    pills = g.querySelector('.sched-btns');
  }
  const mineBtn = document.createElement('button');
  mineBtn.className = 'sched-btn';
  mineBtn.id = 'mine-toggle';
  mineBtn.dataset.status = 'mine';
  mineBtn.title = 'Мои отклики; период — строкой ниже';
  mineBtn.textContent = '📮 Мои';
  pills.appendChild(mineBtn);
  const period = document.createElement('div');
  period.className = 'sched-btns mine-period';
  period.id = 'mine-period';
  period.hidden = true;
  period.innerHTML =
    '<input type="date" id="date-from" class="date-input" title="С даты">' +
    '<span class="date-dash">—</span>' +
    '<input type="date" id="date-to" class="date-input" title="По дату">' +
    '<button class="sched-btn" data-preset="today">Сегодня</button>' +
    '<button class="sched-btn" data-preset="7">7 дней</button>' +
    '<button class="sched-btn" data-preset="30">30 дней</button>' +
    '<button class="sched-btn" data-preset="all">Все</button>' +
    '<button class="sched-btn" data-preset="reset" title="Сбросить диапазон">⨯</button>';
  g.appendChild(period);

  mineBtn.addEventListener('click', () => {
    store.update({ status: store.get().status === 'mine' ? 'all' : 'mine' });
  });
  const df = document.getElementById('date-from');
  const dt = document.getElementById('date-to');
  df.addEventListener('change', () => store.update({ dateFrom: df.value, status: 'mine' }));
  dt.addEventListener('change', () => store.update({ dateTo: dt.value, status: 'mine' }));
  period.querySelectorAll('[data-preset]').forEach(b => {
    b.addEventListener('click', () => {
      const p = b.dataset.preset;
      // «Все» и «⨯» — снять границы дат и показать все отклики (режим «Мои отклики»)
      if (p === 'all' || p === 'reset') { store.update({ dateFrom: '', dateTo: '', status: 'mine' }); return; }
      const now = new Date();
      const to = ymd(now);
      const from = p === '7' ? ymd(new Date(now.getTime() - 6 * 864e5))
        : p === '30' ? ymd(new Date(now.getTime() - 29 * 864e5)) : to;
      store.update({ dateFrom: from, dateTo: to, status: 'mine' });
    });
  });

  /* Синхронизация UI контрола с состоянием: счётчик на кнопке = число откликов в ВЫБРАННОМ
     диапазоне (пусто -> все), активность кнопки, значения дат, гашение чипов статуса.
     Снимок откликов берётся ЗДЕСЬ, на каждом тике: журнал дописывает вакансии-«призраки»
     в VACANCIES уже после первого инжекта, и снимок, снятый один раз, их не считал. */
  store.subscribe(state => {
    const n = VACANCIES.filter(v => v.applied && appliedInRange(v, state.dateFrom, state.dateTo)).length;
    mineBtn.textContent = `📮 Мои (${n})`;
    period.hidden = state.status !== 'mine';
    if (df.value !== state.dateFrom) df.value = state.dateFrom;
    if (dt.value !== state.dateTo) dt.value = state.dateTo;
    /* Подсветка статусных пилюль — ПО СОСТОЯНИЮ: выход из «Мои» повторным кликом ставит
       status='all' мимо общего обработчика пилюль, и без этого «Все» оставалась погашенной. */
    document.querySelectorAll('.sched-btns [data-status]')
      .forEach(b => { b.classList.toggle('active', b.dataset.status === state.status); });
  });
}

/* Живой счётчик чипа «Формы»: число из шаблона запечено при сборке ленты и отстаёт от
   очереди (крон дописывает формы весь день). Считаем по факту оверлея: актуальные/всего. */
function refreshFormsChip() {
  const btn = document.querySelector('.sched-btns [data-status="form"]');
  if (!btn) return;
  const inFeed = VACANCIES.filter(v => v.needs_form);
  const alive = inFeed.filter(v => !v.form_dead).length;
  btn.textContent = inFeed.length === alive
    ? `📝 Формы (${alive})`
    : `📝 Формы (${alive}+${inFeed.length - alive}⌛)`;   /* живые + протухшие (серые) */
}

/* ── Живой оверлей форм/статусов/журнала с сервера: подхватывает изменения, случившиеся
   ПОСЛЕ сборки ленты (форма после отклика, свежий --sync-status, журнал откликов), без
   пересборки feed-data.js. file:// -> fetch падает -> null -> no-op. ── */
async function initOverlay() {
  const [forms, statuses, applied, chats, accounts] = await Promise.all([
    pullJson('api/forms'), pullJson('api/statuses'), pullJson('api/applied'),
    pullJson('api/chats'), pullJson('api/accounts'),
  ]);
  let changed = false;
  /* Аккаунты (RFC-004) — ДО applyJournal: карточка-призрак сразу получит метку профиля.
     При одном аккаунте setAccounts/крон-сводка старый вид не меняют. */
  if (Array.isArray(accounts) && accounts.length) {
    setAccounts(accounts);
    _accData = { accounts, applied, statuses };   /* снимок для перерисовки панели при выборе */
    /* Сама панель рисуется в КОНЦЕ оверлея: ей нужны чаты профилей (v.chatByAcct) для «ждут
       ответа», а они раскладываются ниже. */
  }
  /* Журнал — ПЕРВЫМ: applyJournal синтезирует карточки-призраки для вакансий, выпавших из
     выдачи; формы/статусы/чаты, обработанные ДО него, призраков не находили и терялись
     (чаты: инцидент «46 из 93»; формы: 52 в очереди vs 51 подсвеченных — fix.md №12). */
  const nApplied = applyJournal(applied);
  if (nApplied) { injectAppliedControl(); changed = true; }
  for (const [id, rec] of Object.entries(forms || {})) {
    const v = V_MAP[id];
    if (!v) continue;
    const dead = !!rec?.dead;
    if (!v.needs_form || v.form_dead !== dead) {
      v.needs_form = true; v.form_dead = dead; bustCard(id); changed = true;
    }
  }
  refreshFormsChip();
  /* Статусы приходят ПО АККАУНТАМ ({vid: {account: state}}, RFC-004): у вакансии с откликом от
     обоих статусы разные. Кладём карту на карточку, а показываемый статус выбираем по фильтру
     профиля — иначе под фильтром acc2 светилась бы метка основного. */
  for (const [id, byAcct] of Object.entries(statuses || {})) {
    const v = V_MAP[id];
    if (v) { v.statusByAcct = byAcct; }
  }
  /* Чаты приходят ПО АККАУНТАМ ({vid: {account: info}}, RFC-004): у вакансии с откликом от обоих
     чат и ДАТА разные. Кладём карту, показываемый чат выбираем по фильтру профиля — иначе под
     фильтром acc2 светились бы чат и дата основного. Обе карты раскладываются ДО пересчёта:
     один проход (recomputeForAccounts) читает их вместе и сразу. */
  for (const [id, byAcct] of Object.entries(chats || {})) {
    const v = V_MAP[id];
    if (v) v.chatByAcct = byAcct;
  }
  /* Один проход по выдаче вместо трёх (статусы/чаты/отклики); флаги — те же, что были у
     прежних трёх функций: смена статуса и наличие профильных чатов/откликов. */
  const rec = recomputeForAccounts();
  if (rec.changed || rec.any) changed = true;
  if (refreshChatFilter()) changed = true;
  if (_accData) renderAccountsPanel();   /* после чатов: «ждут ответа» считается по v.chatByAcct */
  if (seenDirty) saveSeen();
  if (changed) store.update({});   /* ре-рендер с обновлёнными CRM-бейджами */
}

/* file:// не тянет /api/*: статусы и чаты здесь — снимок сборки, без живого синка и без
   переключения профиля. Молчать об этом нельзя — иначе снимок основного выглядит как
   «данные второго» (R2-P2.3). На сервере баннера нет: там данные живые. */
(function initOfflineCrmNote() {
  if (globalThis.location?.protocol !== 'file:') return;
  const el = document.getElementById('offline-note');
  if (!el) return;
  el.textContent = '📦 Офлайн-снимок: статусы и чаты на момент сборки ленты. '
    + 'Обзор поиска, живое обновление и переключение профиля доступны через python hh.py serve.';
  el.hidden = false;
})();

/* первый рендер + синхронизация */
recomputeForAccounts();   /* статические статусы/чаты — по профилю (до оверлея и в file://) */
store.update({});   /* notify -> render */
initSync();
initOverlay();
initInsights(V_MAP, () => {
  initSync();
  initOverlay();
});
setStale(collectNotice());
/* Вкладка живёт открытой весь день, а one-shot оверлей устаревал до F5 (fix.md №11):
   ре-полл раз в 5 мин — все ветки initOverlay идемпотентны (инжекты обновляют счётчики).
   Баннер (возраст среза + потери сбора) пересчитывается тем же тиком: вкладку не
   перезагружают сутками, и порог должен переступаться сам, без F5. */
setInterval(() => { initOverlay(); setStale(collectNotice()); }, OVERLAY_REFRESH_MS);
