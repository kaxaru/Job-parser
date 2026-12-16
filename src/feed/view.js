/* View — рендеринг DOM из состояния. Чистые билдеры разметки + императивные
   обновления (innerHTML, classList). Бизнес-логику не содержит — берёт из Model. */

import { coverLetter, coverTemplates } from './cover.js';
import { loadDescriptions } from './marks.js';
import {ageColor, cardPaint, chatAgeLabel, employmentLabel, esc, filterVacancies, fmtSalMulti, hashId, isBotInterview, isFrozenChat, matchColor, matchInk, portalSite,
  SCHED_LABELS, STATUS_BTNS, safeUrl, statusInfo, tagClr, tagInk,
} from './model.js';
import { resumeExplain, resumeMatch } from './resume.js';

/* Именованные интервалы (P2.6): одно число на назначение, а не литерал в месте вызова.
   Значения — действующие, менять их без замера нельзя. */
const THEME_ANIM_MS = 360;            /* снятие временного класса переливки темы */
const COPY_FEEDBACK_MS = 1600;        /* «✓ Скопировано» держится на кнопке */
const CARD_PREFETCH_ROOT_MARGIN = '800px';   /* догрузка карточек заранее, до низа */

/* Аккаунты hh.ru (RFC-004): код -> метка, и сколько их всего. Наполняется из /api/accounts
   (main.js::setAccounts). При одном аккаунте метку на карточке не рисуем — старый вид. */
let ACCOUNT_LABELS = {};
let ACCOUNT_COUNT = 1;
export function setAccounts(list) {
  ACCOUNT_LABELS = Object.fromEntries((list || []).map(a => [a.code, a.label || a.code]));
  ACCOUNT_COUNT = (list || []).length || 1;
}

/* Метка профиля на карточке отклика: от какого аккаунта ушёл отклик. Два аккаунта на одной
   вакансии — КОНФЛИКТ (оба откликнулись), показываем оба и красим иначе. Пусто при одном
   аккаунте (`ACCOUNT_COUNT < 2`) или если вакансия не из журнала. Экспорт — для теста. */
export function accountBadge(codes) {
  if (ACCOUNT_COUNT < 2 || !codes?.length) return '';
  const labels = codes.map(c => ACCOUNT_LABELS[c] || c);
  const conflict = codes.length > 1;
  const bg = conflict ? '#B45309' : '#3F5C8A';
  const title = conflict ? 'Отклик от нескольких аккаунтов на одну вакансию' : 'Аккаунт отклика';
  return `<span class="status-badge" style="background:${bg}"`
       + ` title="${esc(title)}">${conflict ? '⚠ ' : '👤 '}${esc(labels.join(' + '))}</span>`;
}

/* ── Билдеры разметки (чистые) ── */
/* Плавная смена темы: новая тема раскрывается кругом из кнопки-переключателя
   (View Transitions). Где API нет или пользователь просил меньше движения — переливаем
   цвета временным классом `.theme-anim`. Постоянные transition на всех узлах держать
   нельзя: они мешали бы собственным анимациям ховеров и грузили рендер списка.
   Компактный дубль этой логики есть в `src/dashboard.js` — тот файл намеренно без
   импортов и сборки (копируется как есть), поэтому переиспользовать отсюда не может. */
export function runThemeTransition(swap, origin) {
  const root = document.documentElement;
  const reduce = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
  if (reduce || !document.startViewTransition) {
    root.classList.add('theme-anim');
    swap();
    setTimeout(() => root.classList.remove('theme-anim'), THEME_ANIM_MS);
    return;
  }
  const r = origin?.getBoundingClientRect?.();
  const x = r ? r.left + r.width / 2 : window.innerWidth;
  const y = r ? r.top + r.height / 2 : 0;
  const radius = Math.hypot(Math.max(x, innerWidth - x), Math.max(y, innerHeight - y));
  root.classList.add('theme-swap');            /* см. .theme-swap в feed.css.j2 */
  const vt = document.startViewTransition(swap);
  vt.finished.finally(() => { root.classList.remove('theme-swap'); });
  vt.ready.then(() => {
    root.animate(
      { clipPath: [`circle(0px at ${x}px ${y}px)`, `circle(${radius}px at ${x}px ${y}px)`] },
      { duration: 480, easing: 'ease-in-out', pseudoElement: '::view-transition-new(root)' },
    );
  }).catch(() => { /* переход мог быть прерван вторым кликом — тема уже применена */ });
}

/* Подложка текущей темы: от неё зависят тона, которые считаются под контраст
   (`tagInk`, `ageColor`). Меняется из main.js при переключении темы. */
let _paper = '#1a1d27';
export function setThemePaper(paper) {
  if (!paper || paper === _paper) return;
  _paper = paper;
  _cardCache.clear();                    /* разметка карточек несёт цвета — пересобрать */
}

function tagsHTML(techs, limit) {
  /* контурный чип: цвет языка уходит в текст и рамку (см. .tag), заливки нет —
     иначе ряд ярких плашек перекрикивал заголовок вакансии */
  return techs.slice(0, limit ?? techs.length).map(t => {
    const ink = tagInk(tagClr(t)[0], _paper);
    return `<span class="tag" style="color:${ink}">${esc(t)}</span>`;
  }).join('');
}

/* Бейдж совпадения. В карточке это кнопка раскрытия расчёта (`aria-expanded`,
   `aria-controls`), в модалке — прежняя плашка-подсказка. Экспорт — ради теста разметки. */
export function matchBadge(v, expandable = false) {
  const m = resumeMatch(v);
  /* Множитель роли показываем ЯВНО: без него бейдж необъясним — вакансия с сильным стеком
     может стоять внизу только потому, что это Data Eng, куда владелец профиля не идёт. */
  const title = `Совпадение с резюме ${m.pct}% — стек ${m.stack}/60 · опыт ${m.exp}/25`
    + ` · удалёнка ${m.remote}/15 · язык ×${m.lang} · роль ×${m.role}`;
  const style = `background:${matchColor(m.pct)};color:${matchInk(m.pct)}`;
  if (!expandable) {
    return `<span class="match-badge" style="${style}" title="${esc(title)}">${m.pct}%</span>`;
  }
  const key = esc(encodeURIComponent(String(v.id)));
  const label = `Совпадение с резюме ${m.pct}% — раскрыть или скрыть расчёт`;
  return `<button type="button" class="match-badge match-badge-btn" id="match-badge-${key}"`
    + ` style="${style}" aria-expanded="false" aria-controls="match-explain-${key}"`
    + ` aria-label="${esc(label)}" title="${esc(title)}">${m.pct}%</button>`;
}

/* Пустая оболочка панели расчёта: содержимое собирается только при первом раскрытии,
   чтобы разметка десятков тысяч карточек не тащила объяснение для каждой. */
function matchExplainPanel(v) {
  const key = esc(encodeURIComponent(String(v.id)));
  return `<div class="match-explain" id="match-explain-${key}"`
    + ` role="region" aria-labelledby="match-badge-${key}" hidden></div>`;
}

/* Разметка раскрытия — из того же `resumeExplain`, что и бейдж/сортировка. Все имена
   (навыки, роль, язык, грейд) приходят из данных вакансии и экранируются. */
export function matchExplainHTML(v) {
  const e = resumeExplain(v);
  const one = n => String(Math.round(n * 10) / 10);
  const matched = e.matched.map(({ tech, weight }) => {
    const ink = tagInk(tagClr(tech)[0], _paper);
    const w = weight === 1 ? '' : `<span class="match-weight"> ×${weight}</span>`;
    return `<span class="tag match-hit" style="color:${ink}">${esc(tech)}${w}</span>`;
  }).join(' ');
  const gaps = e.gaps.map(t => `<span class="tag match-gap">${esc(t)}</span>`).join(' ');
  const none = '<span class="insight-note">нет</span>';
  const stackNote = e.matched.length || e.gaps.length
    ? `Покрыто требований ${Math.round(e.covered * 100)}% · ядро ${e.coreHits} из ${e.coreSat}`
    : 'стек вакансии не назван';

  const source = e.langSource === 'title' ? 'в названии'
    : e.langSource === 'techs' ? 'в стеке' : '';
  const sourceNote = source ? ` <span class="insight-note">(${source})</span>` : '';
  let lang;
  if (e.langOutcome === 'own') {
    lang = `<span class="insight-good">свой язык: ${e.langOwn.map(esc).join(', ')}</span>${sourceNote}`;
  } else if (e.langOutcome === 'foreign') {
    lang = `<span class="insight-warning">чужой язык: ${e.langFound.map(esc).join(', ')}</span>${sourceNote}`;
  } else {
    lang = '<span class="insight-note">язык не назван — нейтральный множитель</span>';
  }
  const role = e.roleKnown
    ? esc(e.roleName || 'не указана')
    : `${esc(e.roleName || 'не указана')} <span class="insight-note">— вне профиля, нейтральный множитель</span>`;
  const expLabel = esc(v.exp || v.exp_id || 'не указан');
  const exp = e.expKnown
    ? expLabel
    : `${expLabel} <span class="insight-note">— нейтральный множитель</span>`;

  return `<p class="insight-note match-explain-formula">(стек ${one(e.stackRaw)}`
    + ` + опыт ${one(e.expRaw)} + удалёнка ${e.remote}) × язык ${e.lang} × роль ${e.role}`
    + ` ≈ ${e.pct}%</p>`
    + '<div class="insight-grid match-explain-grid">'
    + '<div class="match-explain-block">'
    + '<p class="match-explain-line"><span class="match-explain-label">Стек</span>'
    + ` <strong>${one(e.stackRaw)}/60</strong>`
    + ` <span class="insight-note">${stackNote}</span></p>`
    + `<p class="match-explain-line"><span class="match-explain-label">Совпало</span>`
    + ` <span class="tags match-explain-tags">${matched || none}</span></p>`
    + `<p class="match-explain-line"><span class="match-explain-label">Пробелы</span>`
    + ` <span class="tags match-explain-tags">${gaps || none}</span></p>`
    + '</div>'
    + '<div class="match-explain-block">'
    + `<p class="match-explain-line"><span class="match-explain-label">Язык</span>`
    + ` <strong>×${e.lang}</strong> ${lang}</p>`
    + `<p class="match-explain-line"><span class="match-explain-label">Роль</span>`
    + ` <strong>×${e.role}</strong> ${role}</p>`
    + `<p class="match-explain-line"><span class="match-explain-label">Опыт</span>`
    + ` <strong>${one(e.expRaw)}/25</strong> ${exp}</p>`
    + `<p class="match-explain-line"><span class="match-explain-label">Удалёнка</span>`
    + ` <strong>${e.remote}/15</strong>`
    + ` <span class="insight-note">${e.remote ? 'удалённая работа' : 'не удалённая'}</span></p>`
    + '</div>'
    + '</div>';
}

/* Бейджи CRM: реальный статус отклика с HH (приоритет над ручной пометкой) + «форма».
   Пусто, если статуса нет (не синхронизировано / не откликались).
   Экспортируется ради теста (tests/feed/view.test.js): подстановка чужого текста чата
   в атрибут title — единственное место рендера, где легко получить двойное экранирование. */
export function statusBadge(v) {
  let out = '';
  if (v._synthetic) {                         /* отклик на вакансию, выпавшую из выдачи — данных мало */
    out += '<span class="status-badge" style="background:#6b7280"'
         + ' title="Вакансия выпала из выдачи; сохранён отклик и чат">👻 вне выдачи</span>';
  }
  if (v._new) {
    out += '<span class="status-badge" style="background:#2D7D6E"'
         + ' title="Впервые замечена после прошлого визита; перенос из кеша новой не считается">🆕 новое</span>';
  }
  const st = statusInfo(v);
  if (st) {
    /* давность последнего сообщения чата и на статус-бейдже (отказ и т.п.), не только
       у «ждёт ответа»: видно, когда пришёл отказ, без открытия переписки */
    const stAge = v.chat?.needs_reply ? '' : chatAgeLabel(v.chat?.ts);
    out += `<span class="status-badge" style="background:${st.color}"`
         + ` title="Статус на HH: ${esc(st.label)}">${esc(st.label)}`
         + `${stAge ? ` · ${stAge}` : ''}</span>`;
  }
  if (v.needs_form) {
    out += '<span class="status-badge" style="background:#A35F90"'
         + ' title="Требует заполнения формы-опросника на HH">📝 форма</span>';
  }
  out += accountBadge(v.applied?.accounts);      /* метка профиля (RFC-004) — при ≥2 аккаунтах */
  if (v.form_dead) {                          /* свип форм не нашёл полей — вакансия снята/архив */
    out += '<span class="status-badge" style="background:#5c6068"'
         + ' title="Форма отклика недоступна — вакансия, скорее всего, снята с публикации">⌛ не актуальна</span>';
  }
  /* Чат ждёт ответа. Цвет = КТО написал: живой человек важнее шаблона и бота.
     `sender` считается по двум признакам — isBot из API + повтор текста по корпусу
     (шаблонную рассылку часто шлют от имени рекрутера, флаг API её не ловит). */
  if (v.chat?.needs_reply) {
    const c = v.chat;
    const frozen = isFrozenChat(c);                  /* тупик: заглушка «свяжемся» или бот-интервью */
    const botIv = isBotInterview(c);                 /* интервью у бота в Telegram/Max — полумёртвое */
    const who = frozen ? '' : c.sender === 'human' ? '👤' : c.sender === 'bot' ? '🤖' : '📋';
    const bg = botIv ? '#E8C11C'                     /* жёлтый — уводит во внешний мессенджер */
             : frozen ? '#4A7B9A'                    /* фриз — ледяной, отличать от живых вопросов */
             : c.sender === 'human' ? '#D53F4B'      /* личное — требует внимания */
             : c.sender === 'bot' ? '#6C7885'        /* бот — серый, фоновый */
             : '#2E7CB2';                            /* шаблонная рассылка */
    /* белый текст бейджа на жёлтом нечитаем — только для этого вида даём тёмный */
    const fg = botIv ? ';color:#1f2937' : '';
    /* esc() уже превращает " в &quot;; ручной replace до него давал ДВОЙНОЕ экранирование —
       в подсказке было видно «&quot;» вместо кавычек (08.08.2026) */
    const tip = c.preview || '';
    const locked = c.can_write === false ? ' 🔒' : '';
    const age = chatAgeLabel(c.ts);                  /* давность последнего сообщения работодателя */
    out += `<span class="status-badge" style="background:${bg}${fg}"`
         + ` title="${esc(tip)}">${who}${who ? ' ' : ''}${esc(c.label || 'ответ')}`
         + `${age ? ` · ${age}` : ''}`
         + `${c.manual_only ? ' · решай сам' : ''}${locked}</span>`;
  }
  if (v.chat?.contact) {                      /* рекрутёр оставил связь прямо в переписке */
    out += `<span class="status-badge" style="background:#AE6228"`
         + ` title="Контакт из переписки: ${esc(v.chat.contact)}">📞 ${esc(v.chat.contact.split(' · ')[0])}</span>`;
  }
  if (v.applied?.ts) {
    const [y, m, d] = v.applied.ts.slice(0, 10).split('-');
    const via = v.applied.via === 'cron' ? 'крон' : v.applied.via === 'feed' ? 'лента' : (v.applied.via || '');
    out += `<span class="status-badge" style="background:#4C78A8"`
         + ` title="Ты откликнулся ${esc(y)}-${esc(m)}-${esc(d)} (${esc(via)})">📮 ${esc(d)}.${esc(m)}</span>`;
  }
  return out;
}

/* Бейдж свежести: возраст с создания + метка гост-вакансии (>60 дн, переоткрыта).
   Пусто, если тайминга нет (старый кеш до пере-сбора). */
function freshBadge(v) {
  if (v.age == null) return '';
  const color = ageColor(v.age, _paper);      /* температура: свежая горячая -> старая холодная */
  const icon  = v.fresh === 'ghost' ? '👻 ' : (v.fresh === 'fresh' ? '🔥 ' : '');
  const gap   = (v.gap != null && v.gap > 7) ? ` · переопубл. +${v.gap}д` : '';
  const resp  = (v.resp != null) ? ` · ${v.resp} откл.` : '';
  const title = `Создана ${v.age} дн назад${gap}${resp}`;
  /* Тон и жирность — инлайном (цвет считается под контраст подложки): класса нет намеренно,
     правила в feed.css ему не было — только пустой хук (аудит 2026-09-22, §4). */
  return `<span style="color:${color};font-weight:600"`
       + ` title="${esc(title)}">${icon}${v.age}д${gap}</span>`;
}

/* Кнопки статуса — без активного состояния (одинаковы для всех карточек, поэтому
   константа). Активную подсветку ставит applyCardStatus уже после вставки в DOM. */
const STATUS_BTNS_HTML = STATUS_BTNS.map(s =>
  `<button class="status-btn st-${s.act}-btn" data-act="${s.act}" title="${s.title}">${s.label}</button>`,
).join('');

/* ── Общие строки карточки и модалки ──
   «работодатель · город» и «зарплата · грейд [· формат · оформление]» собирались ДВАЖДЫ
   (`cardHTML` и `showModal`) и по-разному — аудит 2026-09-22, §3.3. Возвращают УЖЕ
   экранированную разметку: карточка вставляет её как есть, модалка — без повторного `esc()`
   (двойное экранирование показывало бы «&quot;» — инцидент 08.08.2026). */
export function subLine(v) {
  return [v.employer, v.city].filter(Boolean).map(esc).join(' · ');
}

/* `extended` — модалка: там полей НАМЕРЕННО больше (формат работы и формы оформления).
   В карточке строка несёт только зарплату и грейд — форма названа лишь у части вакансий,
   а формат дублировал бы чип. Так текущее поведение обеих поверхностей и сохранено.
   Валют показа может быть несколько (мультивыбор 23.09.2026): вилка печатается в каждой —
   «от 150 000 ₽/мес · от 1 700 $/мес». */
export function salLine(v, extended = false) {
  const parts = [fmtSalMulti(v, _displayCurs), v.exp];
  if (extended) parts.push(SCHED_LABELS[v.schedule] || v.schedule || '', employmentLabel(v));
  return parts.filter(Boolean).map(esc).join(' · ');
}

/* Разметка карточки БЕЗ статуса (статус — класс, навешивается после вставки),
   чтобы кэш HTML оставался валидным при тоггле отклика/отказа. */
function cardHTML(v) {
  const sal = salLine(v);
  const sub = subLine(v);
  return `<div class="card${v.form_dead ? ' st-dead' : ''}" data-id="${esc(v.id)}"
     tabindex="0" role="button" aria-label="${esc(v.name)} — открыть карточку">
  <div class="tags">${tagsHTML(v.techs, 8)}</div>
  <a class="card-title" href="${safeUrl(v.url)}" target="_blank" rel="noopener noreferrer"
     onclick="event.stopPropagation()">${esc(v.name)}</a>
  <div class="card-sub">${sub} ${freshBadge(v)}</div>
  <div class="card-status">${statusBadge(v)}</div>
  ${v._duplicate ? `<div><button class="hdr-btn duplicate-badge" data-overview="duplicates"
    data-id="${esc(v.id)}" aria-haspopup="dialog">Сравнить публикации · ${v._duplicate.ids.length}</button></div>` : ''}
  <div class="card-sal"><span>${sal}</span>${matchBadge(v, true)}</div>
  ${matchExplainPanel(v)}
  <div class="card-foot">${STATUS_BTNS_HTML}</div>
</div>`;
}

/* ── Кэш разметки карточек: данные иммутабельны -> строим HTML один раз на вакансию.
   На 34k это убирает повторный пересчёт fmtSal/resumeMatch/tagClr при каждом тоггле. ── */
const _cardCache = new Map();
let _displayCurs = ['RUB'];     /* валюты показа зарплат — прокидываются из state в render */
function cardHTMLCached(v) {
  let h = _cardCache.get(v.id);
  if (h === undefined) {
    h = cardHTML(v);
    _cardCache.set(v.id, h);
  }
  return h;
}

/* ── Инкрементальный рендер: НЕ вставляем десятки тысяч узлов разом (это и есть
   причина долгого отклика). Рисуем чанк, следующий догружаем, когда сторож у низа
   списка входит во вьюпорт (IntersectionObserver). Чинит и первый лоад, и тоггл-назад. ── */
const CHUNK = 80;
let _filtered = [];
let _rendered = 0;
let _marks = {};
let _sentinel = null;
let _io = null;
/* Подсветка статусов чанка сразу после вставки в DOM. Правило «ручная отметка против
   CRM-статуса» — одно на весь фронт: model.js::cardPaint (его же зовёт main.js::setStatus),
   поэтому клик ✓/✕ и рендер не могут разойтись. */
function applyStatuses(slice) {
  const root = document.getElementById('cards');
  for (const v of slice) {
    const mark = _marks[v.id];
    const { status, tone } = cardPaint(v, mark);
    if (!mark && !tone) continue;            /* marks разрежены — трогаем только нужные */
    const card = root.querySelector(`.card[data-id="${v.id}"]`);
    if (card) applyCardStatus(card, status, tone);
  }
}

function renderChunk() {
  const el = document.getElementById('cards');
  const slice = _filtered.slice(_rendered, _rendered + CHUNK);
  if (!slice.length) return;
  el.insertAdjacentHTML('beforeend', slice.map(cardHTMLCached).join(''));
  applyStatuses(slice);
  _rendered += slice.length;
  if (_rendered >= _filtered.length && _io) _io.unobserve(_sentinel);
}

function ensureSentinel(el) {
  if (_sentinel?.isConnected) return _sentinel;
  _sentinel = document.createElement('div');
  _sentinel.setAttribute('aria-hidden', 'true');
  _sentinel.style.height = '1px';
  el.after(_sentinel);                       /* сосед ПОСЛЕ грида — не ломает grid-раскладку */
  return _sentinel;
}

/* ── Главный рендер списка: state -> счётчик + первый чанк (остальное лениво) ── */
export function render(state) {
  if ((state.displayCurs || ['RUB']).join() !== _displayCurs.join()) {   /* сменился НАБОР валют -> зарплаты в кэше устарели */
    _displayCurs = state.displayCurs || ['RUB'];
    _cardCache.clear();
  }
  _filtered = filterVacancies(state.vacancies, state);
  _marks = state.marks;
  _serverMode = state.serverMode;
  _rendered = 0;
  document.getElementById('counter').textContent =
    `Показано ${_filtered.length.toLocaleString('ru')} из ${state.vacancies.length.toLocaleString('ru')}`;
  const el = document.getElementById('cards');
  el.innerHTML = '';
  const sentinel = ensureSentinel(el);
  if (!_filtered.length) {
    if (_io) _io.disconnect();
    sentinel.style.display = 'none';
    el.innerHTML = '<div class="no-results">Вакансий не найдено — попробуйте изменить фильтры</div>';
    return;
  }
  sentinel.style.display = '';
  if (_io) {
    _io.disconnect();                        /* сбросить наблюдение прошлого рендера */
  } else {
    _io = new IntersectionObserver(
      entries => { if (entries.some(e => e.isIntersecting)) renderChunk(); },
      { rootMargin: CARD_PREFETCH_ROOT_MARGIN },   /* догружать заранее, до достижения низа */
    );
  }
  _io.observe(sentinel);
  renderChunk();                             /* первый чанк — синхронно, мгновенный first paint */
}

/* ── Раскрытие «почему такой процент» в карточке (IDEA.3) ──
   Экспортируется для делегации из main.js: клик по `.match-badge-btn` в карточке зовёт
   `toggleMatchPanel(btn, card, V_MAP[id])`. Содержимое панели собирается при ПЕРВОМ
   открытии и переиспользуется при повторных: массовая сортировка 34k вакансий считает
   только короткую запись, объяснение строится по клику один раз. */
export function toggleMatchPanel(btn, card, v) {
  const panel = card.querySelector('.match-explain');
  if (!panel || !v) return;
  const open = btn.getAttribute('aria-expanded') !== 'true';
  if (open && panel.dataset.filled !== '1') {
    panel.innerHTML = matchExplainHTML(v);
    panel.dataset.filled = '1';
  }
  panel.hidden = !open;
  btn.setAttribute('aria-expanded', String(open));
}

/* Точечно подсветить статус карточки без полного ре-рендера: цвет тела + активная кнопка ✓/✕.
   Пара приходит готовая из model.js::cardPaint, поэтому дефолта `tone = st` больше нет: он
   склеивал две роли (цвет РАМКИ, который бывает жёлтым от бот-интервью, и активную КНОПКУ,
   которая всегда по отклику/отказу) и на бот-интервью давал зелёную рамку. */
export function applyCardStatus(card, st, tone) {
  card.classList.remove('st-applied', 'st-rejected', 'st-botiv', 'st-frozen');
  if (tone) card.classList.add(`st-${tone}`);
  card.querySelectorAll('.status-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.act === st);
  });
}

/* Инвалидация кэша HTML карточки: после живого изменения данных (форма/статус)
   след. рендер соберёт разметку заново. */
export function bustCard(id) {
  _cardCache.delete(id);
}

/* Живой апдейт CRM-бейджей (форма/статус) одной карточки: бастим кэш + перерисовываем
   ячейку .card-status на месте, если карточка сейчас в DOM (модалку не трогаем). */
export function refreshCardStatus(v) {
  bustCard(v.id);
  const cell = document.querySelector(`#cards .card[data-id="${v.id}"] .card-status`);
  if (cell) cell.innerHTML = statusBadge(v);
}

/* ── Индикатор синхронизации отметок ── */
export function setSync(syncState) {
  const el = document.getElementById('sync-status');
  if (!el) return;
  const map = {
    ok:    ['✓ синхронизировано', 'ok'],
    busy:  ['● сохраняю…', 'busy'],
    err:   ['⚠ ошибка сохранения', 'err'],
    local: ['⬇ локально — «Экспорт» в marks.json', 'local'],
  };
  const [txt, cls] = map[syncState] || ['', ''];
  el.textContent = txt;
  el.className = `sync-status ${cls}`;
}

/* ── Баннер «данные устарели» (model.js::collectNotice) ──
   Текст, а не иконка в углу: молчаливый отказ сбора уже один раз прожил трое суток
   незамеченным, и сигнал должен читаться, не требуя догадки. null -> прячем: баннер
   обязан уметь ГАСНУТЬ, его перерисовывает тот же пятиминутный цикл, что и оверлей.

   Два повода, и они НЕ взаимозаменяемы: возраст среза («данные старые») и отчёт сбора
   («данные неполные» — источник деградировал, а его вакансии перенесены из прошлого
   среза; кеш при этом свежий). Без `sources` текст ровно прежний — отчёта сбора может
   не быть вовсе, и это нормальное состояние, а не повод менять формат. */
export function setStale(notice) {
  const el = document.getElementById('stale-banner');
  if (!el) return;
  if (!notice) { el.hidden = true; el.textContent = ''; return; }
  const lines = [];
  if (Number.isFinite(notice.hours) && notice.at) {
    /* До двух суток счёт в часах (виден масштаб «проспали один прогон»), дальше в днях —
       «79 ч» глазом не читается, а «3 дня» читается. */
    const age = notice.hours < 48
      ? `${Math.round(notice.hours)} ч` : `${Math.floor(notice.hours / 24)} дн`;
    const when = notice.at.toLocaleString('ru-RU',
      { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
    lines.push(`⚠ Данные устарели: срез от ${when}, это ${age} назад. `
      + 'Сбор не доезжает до кеша — проверь logs/cron_collect.log (санити-гейт?) '
      + 'и прогони python hh.py collect.');
  }
  const src = Array.isArray(notice.sources) ? notice.sources : [];
  if (src.length) {
    if (!lines.length) {
      lines.push(`⚠ Сбор отработал неполно (${notice.status || 'unknown'}): `
        + `проблемы у источников ${src.map(s => s.name).join(', ')}.`);
    }
    for (const s of src) {
      const parts = [`свежих ${s.fresh ?? '?'}`, `перенесено ${s.carried ?? '?'}`];
      if (s.error) parts.push(`ошибка: ${s.error}`);
      lines.push(`${s.name}: ${s.status} — ${parts.join(', ')}`);
    }
    lines.push('Подробности — /api/health и logs/cron_collect.log.');
  }
  /* Уведомление без повода (ни возраста, ни источников) не должно занять пустую полосу:
     `collectNotice` такого не отдаёт, но `setStale` — публичная точка, и пустой баннер
     хуже отсутствующего. */
  if (!lines.length) { el.hidden = true; el.textContent = ''; return; }
  el.textContent = lines.join('\n');
  /* pre-line: собранное из строк перечисление источников должно читаться столбиком, а не
     одной простынёй. Инлайн, потому что класс баннера живёт в шаблоне CSS и правки
     presentation-слоя не должны требовать правки темы. */
  el.style.whiteSpace = 'pre-line';
  el.hidden = false;
}

/* ── Модалка ── */
const overlay  = document.getElementById('modal-overlay');
const modalBox = document.getElementById('modal-box');
let   activeId = null;   /* guard против устаревших загрузок описаний */
let   coverIdx = 0;
/* Ловушка фокуса модалки: список фокусируемых + элемент, куда вернуть фокус. */
const FOCUSABLE = 'a[href], button:not([disabled]), input, select, textarea, [tabindex]';
let   _returnFocusTo = null;
let   _serverMode = false;   /* кнопка «Откликнуться в фоне» — только под hh.py serve */

export function showModal(v) {
  activeId = v.id;
  /* Строка «зарплата · грейд · формат · оформление» — РАСШИРЕННАЯ (в карточке полей меньше):
     форма оформления и формат работы уместны только здесь. Общий билдер — `salLine`. */
  const sal    = salLine(v, true);
  const sub    = subLine(v);
  const portal = portalSite(v.source);
  /* автоклик (Playwright) — только HH; у прочих порталов лишь прямая ссылка */
  const canBg    = _serverMode && (v.source || 'hh') === 'hh';

  modalBox.innerHTML = `
    <div class="modal-head">
      <button class="modal-close" aria-label="Закрыть">&times;</button>
      <div class="modal-tags">${tagsHTML(v.techs)}</div>
      <a class="modal-title" href="${safeUrl(v.url)}" target="_blank" rel="noopener noreferrer">${esc(v.name)}</a>
      <div class="modal-meta">${sub}</div>
      <div class="modal-sal"><span>${sal}</span>${matchBadge(v)}</div>
      ${_serverMode ? `<div class="insight-actions modal-tools">
        <button class="hdr-btn" data-overview="history" data-id="${esc(v.id)}">История вакансии</button>
        <button class="hdr-btn" data-overview="kanban" data-id="${esc(v.id)}">На доску собеседований</button>
      </div>` : ''}
    </div>
    <div class="modal-body">
      <div class="cover" id="m-cover"></div>
      <div id="m-desc"><div class="m-loading">Загрузка описания…</div></div>
    </div>
    <div class="modal-foot">
      <span class="apply-label">Откликнуться:</span>
      <a class="modal-hh-btn" href="${safeUrl(v.url)}" target="_blank" rel="noopener noreferrer"
         title="Открыть вакансию на ${esc(portal)} и откликнуться вручную">🌐 на ${esc(portal)}</a>
      ${canBg ? `<button class="modal-apply-btn" id="m-apply" data-id="${esc(v.id)}"
        data-url="${esc(v.url)}" title="Откликнуться в фоне через локальный сервер (Playwright) + письмо из ленты">
        🚀 в фоне (авто)</button><span class="m-apply-status" id="m-apply-status"></span>` : ''}
    </div>`;
  modalBox.querySelector('.modal-close').addEventListener('click', closeModal);

  overlay.classList.add('open');
  document.body.style.overflow = 'hidden';
  /* Клавиатура: запоминаем, откуда пришли, уводим фокус внутрь и не выпускаем его наружу —
     иначе Tab уходил в карточки под затемнением, а после закрытия фокус терялся вовсе. */
  _returnFocusTo = document.activeElement;
  modalBox.querySelector('.modal-close')?.focus();
  coverIdx = hashId(v.id) % coverTemplates().length;   /* стабильный вариант на вакансию */
  renderCover(v);
  renderDesc(v);
}

overlay.addEventListener('keydown', e => {
  if (e.key !== 'Tab') return;
  const items = [...modalBox.querySelectorAll(FOCUSABLE)].filter(el => el.offsetParent !== null);
  if (!items.length) return;
  const first = items[0];
  const last = items[items.length - 1];
  if (e.shiftKey && document.activeElement === first) {
    e.preventDefault();
    last.focus();
  } else if (!e.shiftKey && document.activeElement === last) {
    e.preventDefault();
    first.focus();
  }
});

export function closeModal() {
  overlay.classList.remove('open');
  document.body.style.overflow = '';
  _returnFocusTo?.focus?.();                        /* вернуть фокус на карточку, с которой открыли */
  _returnFocusTo = null;
}

function renderCover(v) {
  const el = document.getElementById('m-cover');
  if (!el) return;
  el.innerHTML = `
    <div class="cover-head">
      <span class="cover-title">✉️ Сопроводительное письмо</span>
      <span class="cover-actions">
        <button class="cover-btn" id="cover-reroll">🔄 Другой вариант</button>
        <button class="cover-btn cover-copy" id="cover-copy">📋 Скопировать</button>
      </span>
    </div>
    <textarea class="cover-text" id="cover-text" spellcheck="false"></textarea>
    <div class="cover-hint">Вариант <span id="cover-idx"></span> из ${coverTemplates().length} — отредактируйте под себя перед отправкой</div>`;
  fillCover(v);
  document.getElementById('cover-reroll').addEventListener('click', () => {
    coverIdx = (coverIdx + 1) % coverTemplates().length;
    fillCover(v);
  });
  document.getElementById('cover-copy').addEventListener('click', copyCover);
}

function fillCover(v) {
  document.getElementById('cover-text').value = coverLetter(v, coverIdx);
  document.getElementById('cover-idx').textContent = coverIdx + 1;
}

function copyCover() {
  const ta = document.getElementById('cover-text');
  ta.focus(); ta.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch { /* fallthrough */ }
  if (!ok && navigator.clipboard) {
    try { navigator.clipboard.writeText(ta.value); ok = true; } catch { /* noop */ }
  }
  if (window.getSelection) window.getSelection().removeAllRanges();
  const btn = document.getElementById('cover-copy');
  const orig = btn.textContent;
  btn.textContent = ok ? '✓ Скопировано' : '⚠ Выдели и Ctrl+C';
  setTimeout(() => { btn.textContent = orig; }, COPY_FEEDBACK_MS);
}

function renderDesc(v) {
  const el = document.getElementById('m-desc');
  if (!el) return;
  const show = (raw) => {
    const html = (raw || '').trim();
    el.innerHTML = html
      ? `<div class="vacancy-desc">${html}</div>`
      : '<div class="m-error">Описание не собрано для этой вакансии</div>';
  };
  if (window.__DESC) { show(window.__DESC[v.id]); return; }
  el.innerHTML = '<div class="m-loading">Загрузка описания…</div>';
  loadDescriptions()
    .then(d => { if (activeId === v.id) show(d[v.id]); })
    .catch(() => { if (activeId === v.id) el.innerHTML = '<div class="m-error">Не удалось загрузить описание</div>'; });
}
