/* Аналитика эффективности резюме (IDEA.8) — чистая логика + рендер панели обзора.
   Вместо вывода о победителе A/B сравниваем профили за ОДИН общий период и только в
   сопоставимых сегментах «роль · опыт · график»: ниши профилей разные (`ab_split.py`),
   а выборки малы. Поэтому панель показывает размер выборки и раздельные исходы —
   ответы работодателя, приглашения, «рассматривается», отказы, без ответа — и не
   ранжирует профили по успешности.

   Исход считается по статусу HH (как в `funnel.py`): DISCARD_STATES -> отказ,
   INVITED_STATES без CONSIDER -> приглашение, CONSIDER -> «рассматривается». Если
   статус не терминальный и по отклику есть ответ работодателя (`/api/replies` — хотя
   бы одно НЕ наше, НЕ бота, непустое сообщение; семантика как у feed._last_hr_replies),
   это «ответ»; иначе «без ответа». Категории взаимоисключающие, сумма равна выборке.
   `/api/chats` для этого не годится: свёртка теряет диалоги, где последним писал
   пользователь без контакта, и считает ответами ботов.

   Данные: VACANCIES (роль/опыт/график) + /api/accounts, /api/applied, /api/statuses,
   /api/replies. Другие эндпоинты и описания не грузятся. Журнал откликов схлопывается
   по (профиль, вакансия) до самого раннего ts (`model.js::journalById`).
   Призраки — отклики на вакансии вне выдачи или с `_synthetic`-карточкой: их метаданных
   нет, поэтому они входят в итоги профиля и в отдельный блок «вне выдачи», но НЕ в
   сегменты (иначе «Не указано» смешало бы их с реальными вакансиями без грейда). */
import {
  AB_MATURE_DAYS, AB_THIN, SCHED_LABELS, esc, isDiscard, isInvited, journalById,
} from './model.js';

const CONSIDER = 'CONSIDER';

/* Ключи исходов в порядке колонок таблицы. `applied` — отдельный счётчик выборки. */
const OUTCOME_COLUMNS = [
  ['answered', 'Ответы'],
  ['invited', 'Приглашения'],
  ['considering', 'Рассматривается'],
  ['rejected', 'Отказы'],
  ['quiet', 'Без ответа'],
];
/* В узкой карточке профиля длинные подписи сокращаем, полный текст — в title. */
const OUTCOME_SHORT = { invited: 'Приглаш.', considering: 'Рассмотр.' };

const UNKNOWN_ROLE = 'Не указано';
const UNKNOWN_EXP = 'Не указан';
const UNKNOWN_SCHEDULE = 'Не указано';

function zeroStats() {
  return { applied: 0, answered: 0, invited: 0, considering: 0, rejected: 0, quiet: 0 };
}

function bump(stats, outcome) {
  stats.applied += 1;
  stats[outcome] += 1;
}

/* Один исход на отклик, приоритет: отказ -> приглашение -> рассматривается -> ответ
   работодателя -> без ответа. `replied` — булев признак из /api/replies: есть хотя бы
   одно не наше, не ботово, непустое сообщение работодателя. CONSIDER входит в
   INVITED_STATES домена и БЕЗ этого исключения считался бы приглашением (ровно та
   проблема, из-за которой в воронке колонку звали «Позитив/в работе»); здесь
   «рассматривается» — отдельный исход. `DISCARD_BY_APPLICANT` в DISCARD_STATES не
   входит (наш отказ): без ответа работодателя он остаётся «без ответа». */
export function classifyOutcome(status, replied) {
  if (isDiscard(status)) return 'rejected';
  if (isInvited(status) && status !== CONSIDER) return 'invited';
  if (status === CONSIDER) return 'considering';
  return replied ? 'answered' : 'quiet';
}

/* Метаданные сегмента из карточки VACANCIES. null — меты нет (призрак вне выдачи или
   синтетическая карточка): такой отклик не сегментируется. Реальная карточка с пустым
   грейдом остаётся сегментом «Не указан» — это качество данных, а не призрак. */
function segmentMeta(v) {
  if (!v || v._synthetic === true) return null;
  const role = typeof v.role === 'string' ? v.role : '';
  const expId = typeof v.exp_id === 'string' ? v.exp_id : '';
  const schedule = typeof v.schedule === 'string' ? v.schedule : '';
  if (!role && !expId && !schedule) return null;
  const exp = typeof v.exp === 'string' ? v.exp : '';
  return {
    key: JSON.stringify([role, expId, schedule]),
    role,
    roleLabel: role || UNKNOWN_ROLE,
    expId,
    expLabel: exp || expId || UNKNOWN_EXP,
    schedule,
    scheduleLabel: SCHED_LABELS[schedule] || schedule || UNKNOWN_SCHEDULE,
  };
}

/* Чистый расчёт по уже загруженным данным. `nowMs`/`matureDays` — параметрами (тесты и
   переиспользование): зрелость та же, что у `model.js::abCompare` (AB_MATURE_DAYS).
   Общий период — от первого отклика МЛАДШЕГО профиля до «сейчас минус matureDays»:
   так у профилей одинаковое окно наблюдения, а свежие отклики не успевают проиграть
   из-за возраста. `vacanciesById` — карта VACANCIES (её передаёт main.js::V_MAP). */
export function resumeAnalytics({
  accounts = [],
  applied = [],
  statuses = {},
  replies = {},
  vacanciesById = {},
  nowMs = Date.now(),
  matureDays = AB_MATURE_DAYS,
} = {}) {
  const byId = journalById(applied);

  const profiles = [];
  const seen = new Set();
  const addProfile = (code, label) => {
    if (!code || seen.has(code)) return;
    seen.add(code);
    profiles.push({ code, label: label || code });
  };
  for (const a of accounts) {
    const code = a && typeof a === 'object' ? String(a.code || '') : '';
    if (code) addProfile(code, typeof a.label === 'string' ? a.label : '');
  }

  /* Профили, которые есть в журнале, но не пришли в /api/accounts (удалённый аккаунт):
     не теряем их отклики — показываем под кодом. */
  for (const entry of Object.values(byId)) {
    for (const code of Object.keys(entry.byAcct || {})) addProfile(code, code);
  }

  const rawByAcc = {};
  for (const row of applied) {
    if (!row?.id) continue;
    const code = row.account || 'main';
    rawByAcc[code] = (rawByAcc[code] || 0) + 1;
  }
  const uniqueByAcc = {};
  for (const entry of Object.values(byId)) {
    for (const code of Object.keys(entry.byAcct || {})) {
      uniqueByAcc[code] = (uniqueByAcc[code] || 0) + 1;
    }
  }
  const duplicates = {};
  for (const [code, raw] of Object.entries(rawByAcc)) {
    const collapsed = raw - (uniqueByAcc[code] || 0);
    if (collapsed > 0) duplicates[code] = collapsed;
  }

  const firstMs = {};
  const undated = {};
  for (const entry of Object.values(byId)) {
    for (const [code, rec] of Object.entries(entry.byAcct || {})) {
      const t = Date.parse(rec?.ts || '');
      if (Number.isNaN(t)) {
        undated[code] = (undated[code] || 0) + 1;
        continue;
      }
      if (firstMs[code] === undefined || t < firstMs[code]) firstMs[code] = t;
    }
  }

  const totals = {};
  for (const p of profiles) totals[p.code] = zeroStats();

  const model = {
    period: null,
    reason: Object.keys(firstMs).length ? 'empty-window' : 'no-data',
    matureDays,
    profiles,
    totals,
    thin: false,
    segments: [],
    unpaired: { count: 0, applied: {} },
    ghost: {},
    duplicates,
    undated,
  };

  const dataCodes = Object.keys(firstMs);
  if (!dataCodes.length) return model;
  const fromMs = Math.max(...dataCodes.map(code => firstMs[code]));
  const toMs = nowMs - matureDays * 864e5;
  if (fromMs >= toMs) return model;

  model.period = { fromMs, toMs };
  model.reason = '';

  const segmentMap = new Map();
  for (const [id, entry] of Object.entries(byId)) {
    const meta = segmentMeta(vacanciesById[id]);
    for (const [code, rec] of Object.entries(entry.byAcct || {})) {
      const t = Date.parse(rec?.ts || '');
      if (Number.isNaN(t) || t < fromMs || t > toMs) continue;
      const outcome = classifyOutcome(statuses[id]?.[code], Boolean(replies[id]?.[code]));
      bump(totals[code], outcome);
      if (!meta) {
        if (!model.ghost[code]) model.ghost[code] = zeroStats();
        bump(model.ghost[code], outcome);
        continue;
      }
      let seg = segmentMap.get(meta.key);
      if (!seg) {
        seg = { ...meta, rows: {} };
        segmentMap.set(meta.key, seg);
      }
      if (!seg.rows[code]) seg.rows[code] = zeroStats();
      bump(seg.rows[code], outcome);
    }
  }

  /* Сопоставимые — только сегменты, где откликались минимум два профиля. Одиночные
     сегменты в сравнение не идут: именно они и создают ложную «победу» ниши. */
  const ordered = [...segmentMap.values()].sort((a, b) => (
    a.key < b.key ? -1 : a.key > b.key ? 1 : 0
  ));
  for (const seg of ordered) {
    const rows = {};
    for (const p of profiles) {
      if (seg.rows[p.code]?.applied) rows[p.code] = seg.rows[p.code];
    }
    if (Object.keys(rows).length >= 2) {
      model.segments.push({
        key: seg.key,
        role: seg.role, roleLabel: seg.roleLabel,
        expId: seg.expId, expLabel: seg.expLabel,
        schedule: seg.schedule, scheduleLabel: seg.scheduleLabel,
        rows,
      });
      continue;
    }
    model.unpaired.count += 1;
    for (const [code, stats] of Object.entries(seg.rows)) {
      model.unpaired.applied[code] = (model.unpaired.applied[code] || 0) + stats.applied;
    }
  }

  model.thin = profiles.some(p => totals[p.code].applied < AB_THIN);
  return model;
}

/* ── Разметка (безопасно: все динамические строки через model.js::esc) ── */

function fmtDay(ms, tz) {
  const opts = { day: '2-digit', month: '2-digit', year: 'numeric' };
  if (tz) opts.timeZone = tz;
  return new Intl.DateTimeFormat('ru-RU', opts).format(new Date(ms));
}

function outcomeCell(value, total) {
  if (!total) return String(value);
  return `${value} (${Math.round((100 * value) / total)}%)`;
}

function outcomeHeaders() {
  return OUTCOME_COLUMNS.map(([, label]) => `<th class="num">${esc(label)}</th>`).join('');
}

/* Доли показываем только в сопоставимых сегментах: рядом стоящие проценты по разным
   нишам — это ровно тот «A/B», от которого IDEA.8 уходит. Итоги и призраки — счётчики. */
function outcomeCells(stats, withShare = false) {
  return OUTCOME_COLUMNS
    .map(([key]) => `<td class="num">${withShare ? outcomeCell(stats[key], stats.applied) : stats[key]}</td>`)
    .join('');
}

function labelOf(model, code) {
  return model.profiles.find(p => p.code === code)?.label || code;
}

function sumValues(map) {
  return Object.values(map).reduce((sum, n) => sum + n, 0);
}

function renderProfileCards(model, codes, totals, muted = false) {
  const cards = codes.map(code => {
    const stats = totals[code];
    const kpis = OUTCOME_COLUMNS.map(([key, label]) => (
      `<div class="analytics-kpi" data-outcome="${key}" title="${esc(label)}">`
      + `<span>${esc(OUTCOME_SHORT[key] || label)}</span><strong>${stats[key]}</strong></div>`
    )).join('');
    return `<article class="analytics-profile${muted ? ' analytics-profile-muted' : ''}"
        data-profile="${esc(code)}">
      <header class="analytics-profile-head"><strong>${esc(labelOf(model, code))}</strong>
        <span class="analytics-profile-sample">${stats.applied} откликов</span></header>
      <div class="analytics-kpis">${kpis}</div>
    </article>`;
  }).join('');
  return `<div class="analytics-profiles">${cards}</div>`;
}

/* Чистый билдер HTML — тестируется без DOM. Возвращает разметку для root пустого div
   в общем диалоге обзора. `tz` — только для тестов (в браузере — местный пояс). */
export function renderAnalyticsHtml(model, { tz } = {}) {
  if (!model.period) {
    const why = model.reason === 'no-data'
      ? 'Нет откликов с распознаваемой датой — общий период не определить.'
      : `Общий период ещё не набрался: отклики моложе ${model.matureDays} дн не считаются `
        + 'зрелыми, а у профилей нет общего зрелого окна.';
    return '<div class="analytics-panel"><h3>Эффективность резюме</h3>'
      + `<p class="insight-note">${esc(why)}</p></div>`;
  }

  const { fromMs, toMs } = model.period;

  let html = '<div class="analytics-panel">'
    + '<h3>Эффективность резюме</h3>'
    + `<div class="analytics-period"><span class="analytics-period-label">Общий период</span>`
    + `<strong>${fmtDay(fromMs, tz)} — ${fmtDay(toMs, tz)}</strong>`
    + `<span class="analytics-period-hint">отклики старше ${model.matureDays} дн</span></div>`
    + '<p class="insight-note">Доли показаны только там, где минимум два профиля '
    + 'откликались на вакансии с одинаковыми ролью, опытом и графиком.</p>'
    + renderProfileCards(model, model.profiles.map(p => p.code), model.totals)
    + '<p class="insight-note">Каждый отклик учтён один раз. Приглашение, отказ и статус '
    + '«Рассматривается» на HH имеют приоритет над перепиской. В «Ответах» — остальные '
    + 'отклики с сообщением работодателя, кроме сообщений ботов.</p>';

  if (model.thin) {
    const which = model.profiles
      .filter(p => model.totals[p.code].applied < AB_THIN)
      .map(p => `${esc(p.label)} (${model.totals[p.code].applied})`)
      .join(', ');
    html += `<p class="insight-warning">Мало данных: меньше ${AB_THIN} откликов у профиля — `
      + `${which}. Доли чувствительны к случайности; разница не доказывает превосходство.</p>`;
  }

  const withData = model.profiles.filter(p => model.totals[p.code].applied > 0);
  if (model.profiles.length === 1) {
    html += '<p class="insight-note">В ленте один профиль — показаны его итоги за период, '
      + 'сравнения нет.</p>';
  } else if (withData.length < 2) {
    const names = withData.map(p => esc(p.label)).join(', ') || '—';
    html += `<p class="insight-note">Отклики за период есть только у профиля ${names}; `
      + 'сравнивать не с кем.</p>';
  }

  html += '<h3 class="analytics-section-title">Сопоставимые сегменты</h3>';
  if (model.segments.length) {
    const header = '<tr><th>Профиль</th><th class="num">Откликов (N)</th>'
      + `${outcomeHeaders()}</tr>`;
    const rows = [];
    for (const seg of model.segments) {
      const segLabel = `${seg.roleLabel} · ${seg.expLabel} · ${seg.scheduleLabel}`;
      rows.push(`<tr class="analytics-segment-row"><th colspan="${2 + OUTCOME_COLUMNS.length}">`
        + `${esc(segLabel)}</th></tr>`);
      for (const p of model.profiles) {
        const s = seg.rows[p.code];
        if (!s?.applied) continue;
        rows.push(`<tr data-profile="${esc(p.code)}"><td>${esc(p.label)}</td>`
          + `<td class="num">${s.applied}</td>${outcomeCells(s, true)}</tr>`);
      }
    }
    html += '<div class="insight-scroll analytics-scroll"><table class="analytics-table analytics-segments">'
      + `<thead>${header}</thead><tbody>${rows.join('')}</tbody>`
      + '</table></div>';
  } else {
    html += '<p class="insight-note">Сопоставимых сегментов нет: за период нет сегмента '
      + '«роль · опыт · график», где откликались бы минимум два профиля.</p>';
  }
  if (model.unpaired.count > 0) {
    const total = sumValues(model.unpaired.applied);
    html += `<p class="insight-note">Сегментов только у одного профиля: `
      + `${model.unpaired.count} (откликов ${total}) — в сравнение не входят.</p>`;
  }

  const ghostCodes = model.profiles
    .filter(p => model.ghost[p.code]?.applied > 0)
    .map(p => p.code);
  if (ghostCodes.length) {
    html += '<section class="analytics-secondary"><h3>Вне выдачи (без метаданных)</h3>'
      + '<p class="insight-note">Отклики на вакансии, которых нет в текущей выдаче или '
      + 'у которых нет роли/опыта/графика («призраки»): учтены в итогах профиля, но не '
      + 'в сегментах — сравнивать их не по чему.</p>'
      + renderProfileCards(model, ghostCodes, model.ghost, true)
      + '</section>';
  }

  const notes = [];
  if (Object.keys(model.duplicates).length) {
    const parts = Object.entries(model.duplicates)
      .map(([code, n]) => `${esc(labelOf(model, code))} — ${n}`).join(', ');
    notes.push(`Дубли журнала схлопнуты по самому раннему отклику на вакансию у профиля: `
      + `${parts}.`);
  }
  if (Object.keys(model.undated).length) {
    const parts = Object.entries(model.undated)
      .map(([code, n]) => `${esc(labelOf(model, code))} — ${n}`).join(', ');
    notes.push(`Записи без распознаваемой даты в общий период не учтены: ${parts}.`);
  }
  if (notes.length) html += `<p class="insight-note">${notes.join(' ')}</p>`;
  return `${html}</div>`;
}

/* Сеть — только четыре существующих GET-эндпоинта; каждому передаётся один и тот же
   AbortSignal, чтобы закрытие вкладки/переключение панели отменяло запросы. Любой сбой
   (сеть, HTTP, битый JSON, неожиданная форма) пробрасывается как Error — вызывающий
   показывает сбой и кнопку обновления. */
async function getJson(path, signal) {
  const response = await fetch(path, { cache: 'no-store', signal });
  if (!response.ok) throw new Error(`${path}: HTTP ${response.status}`);
  return response.json();
}

function requireArray(value, name) {
  if (!Array.isArray(value)) throw new Error(`${name}: ожидается массив`);
  return value;
}

function requireObject(value, name) {
  if (value == null || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error(`${name}: ожидается объект`);
  }
  return value;
}

/* Точка входа панели: `root` — пустой div в общем диалоге, `signal` — AbortSignal
   загрузки, `vacanciesById` — уже собранная карта V_MAP из main.js (без повторной
   индексации VACANCIES; вызов без неё — договорное нарушение, fallback не строим).
   Возвращает модель (для отладки/тестов), разметку кладёт в root. */
export async function renderAnalytics(root, signal, vacanciesById) {
  const [accounts, applied, statuses, replies] = await Promise.all([
    getJson('api/accounts', signal),
    getJson('api/applied', signal),
    getJson('api/statuses', signal),
    getJson('api/replies', signal),
  ]);
  const model = resumeAnalytics({
    accounts: requireArray(accounts, 'accounts'),
    applied: requireArray(applied, 'applied'),
    statuses: requireObject(statuses, 'statuses'),
    replies: requireObject(replies, 'replies'),
    vacanciesById,
  });
  root.innerHTML = renderAnalyticsHtml(model);
  return model;
}
