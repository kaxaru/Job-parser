/* Смысловые дубли вакансий (IDEA.9) — панель «Обзор поиска → Дубли».

   Срез — уже загруженная карта `V_MAP`; сеть не используется вовсе. Группы приходят
   из глобального `DUPLICATE_GROUPS_PY` (инжектит Python; в node его может не быть):

       [{ ids: ['101', 'hirify_2'], reasons: ['Похожее описание'] }]

   `ids` — строки, первый ID предпочтительный (его первой показывает лента). Группы
   непересекающиеся; если данные всё же повторяют ID, вторая группа пропускается целиком,
   иначе одна карточка попала бы в два «дубля» и разделение стало бы неоднозначным.

   РЕШЕНИЕ ПОЛЬЗОВАТЕЛЯ. «Отделить» вынимает ОДИН ID из его исходной группы — попарно
   со всеми остальными участниками. Отделённая карточка становится одиночной, оставшиеся
   продолжают быть группой, если их две и больше. Решение хранится в localStorage
   (`hh_feed_duplicate_splits_v1`) только в этом браузере: на отклики, marks.json и
   серверные подборки оно не влияет.

   Ключ решения — ID карточки + подпись исходной группы (отсортированные ID). Один ID
   входит только в одну группу, поэтому ID достаточно; подпись отсекает решения,
   сделанные для ДРУГОГО состава (группа пересобрана после нового сбора). Записи старше
   `DECISION_TTL_MS` игнорируются. Повреждённый JSON и недоступный localStorage не
   бросают: решения теряются, панель предупреждает, лента продолжает работать.

    Чтение localStorage — один раз за жизнь модуля (первое обращение), дальше память.
   Другая вкладка синхронизируется событием `storage`: решение, сохранённое там,
   применяется здесь без перезагрузки, и `duplicates-changed` уходит из documentElement.
   `duplicateGroup` для всех участников одной активной группы возвращает ОДИН объект —
   main.js может сравнивать ссылки и брать `group.ids[0]` как предпочтительную карточку.
   После каждого реального изменения корень панели шлёт `duplicates-changed` (bubbles),
   чтобы main.js сбросил кэш бейджей и перерисовал ленту. DOM строится createElement/
   textContent: названия, работодатели и причины — чужие данные. Ссылка — только
   http(s)-URL или числовой hh-id. */

import { fmtSal, portalSite } from './model.js';

const STORAGE_KEY = 'hh_feed_duplicate_splits_v1';
const DECISION_TTL_MS = 180 * 24 * 60 * 60 * 1000;
const PAGE_SIZE = 10;
const TECH_LIMIT = 12;
const HH_VACANCY_ID_RX = /^\d{1,20}$/;
const SAFE_URL_RX = /^https?:\/\//i;
const TITLE = 'Дубли вакансий';
const INTRO = 'Похожие объявления сгруппированы по смыслу. Ссылки ведут на оригиналы; '
  + 'разделение хранится в этом браузере и не влияет на отклики.';
const STORAGE_WARNING = 'Не удалось сохранить решение в браузере — после перезагрузки оно пропадёт.';
const SEARCH_PLACEHOLDER = 'Название, работодатель, ID или причина';

function node(tag, className = '', content = null) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (content !== null) el.textContent = content;
  return el;
}

function button(className, label, onClick) {
  const el = node('button', className, label);
  el.type = 'button';
  el.addEventListener('click', onClick);
  return el;
}

function text(value) {
  return typeof value === 'string' ? value : '';
}

function idOf(value) {
  if (typeof value === 'string') return value.trim();
  if (typeof value === 'number' && Number.isFinite(value)) return String(value);
  return '';
}

function stringsOf(list) {
  const out = [];
  const seen = new Set();
  if (!Array.isArray(list)) return out;
  for (const item of list) {
    if (typeof item !== 'string') continue;
    const value = item.trim();
    if (value && !seen.has(value)) {
      seen.add(value);
      out.push(value);
    }
  }
  return out;
}

/* ID приходят строками по контракту, но на границе терпим и числа: Python мог отдать
   числовой ID из старого среза, и терять из-за этого целую группу незачем. */
function idsOf(list) {
  const out = [];
  const seen = new Set();
  if (!Array.isArray(list)) return out;
  for (const item of list) {
    const value = typeof item === 'number' && Number.isFinite(item) ? String(item) : idOf(item);
    if (value && !seen.has(value)) {
      seen.add(value);
      out.push(value);
    }
  }
  return out;
}

function safeUrl(value) {
  const url = text(value).trim();
  return SAFE_URL_RX.test(url) ? url : '';
}

function hhUrl(id) {
  return HH_VACANCY_ID_RX.test(id) ? `https://hh.ru/vacancy/${id}` : '';
}

function vacancyOf(id, vacanciesById) {
  if (!vacanciesById || typeof vacanciesById !== 'object') return null;
  if (!Object.hasOwn(vacanciesById, id)) return null;
  const vacancy = vacanciesById[id];
  return vacancy && typeof vacancy === 'object' ? vacancy : null;
}

function signatureOf(ids) {
  return JSON.stringify([...ids].sort());
}

/* Индекс исходных групп: порядок карточек сохраняется (первый ID — предпочтительный),
   `skipped` считает группы, отброшенные на границе внешних данных. */
let indexCache = null;

function index() {
  if (indexCache) return indexCache;
  const raw = typeof DUPLICATE_GROUPS_PY !== 'undefined' ? DUPLICATE_GROUPS_PY : null;
  const groups = [];
  const byId = new Map();
  let skipped = 0;
  if (Array.isArray(raw)) {
    for (const entry of raw) {
      const ids = idsOf(entry?.ids);
      if (ids.length < 2 || ids.some(id => byId.has(id))) {
        skipped += 1;
        continue;
      }
      const group = { ids, reasons: stringsOf(entry?.reasons), signature: signatureOf(ids) };
      groups.push(group);
      for (const id of ids) byId.set(id, group);
    }
  }
  indexCache = { groups, byId, skipped };
  return indexCache;
}

let decisionCache = null;
let storageOk = true;
/* Активная группа кэшируется по подписи исходной: `decisionCache` меняется только
   здесь и в storage-обработчике, там же кэш и сбрасывается. Один объект на всех
   участников — main.js может брать `group.ids[0]` без повторного поиска. */
const activeCache = new Map();

/* Запись с чужим составом группы или просроченная молча отбрасывается: лучше показать
   исходную группу, чем применить разделение к не тем карточкам. `ok=false` — это
   повреждённое хранилище, а не просто пустой список решений. */
function parseDecisions(raw) {
  const decisions = new Map();
  if (!raw) return { decisions, ok: true };
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return { decisions, ok: false };
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    return { decisions, ok: false };
  }
  const now = Date.now();
  for (const [id, entry] of Object.entries(parsed)) {
    if (!entry || typeof entry !== 'object') continue;
    const group = typeof entry.group === 'string' ? entry.group : '';
    const at = typeof entry.at === 'number' && Number.isFinite(entry.at) ? entry.at : NaN;
    if (!group || Number.isNaN(at)) continue;
    if (now - at > DECISION_TTL_MS || at - now > DECISION_TTL_MS) continue;
    const current = index().byId.get(id);
    if (!current || current.signature !== group) continue;
    decisions.set(id, { group, at });
  }
  return { decisions, ok: true };
}

/* Соседняя вкладка записала решение: применяем его здесь, не дожидаясь перезагрузки.
   Событие уходит из documentElement, чтобы его поймал тот же слушатель, что и
   `duplicates-changed` от панели (оно всплывает до документа). */
function onStorage(event) {
  if (!event || event.key !== STORAGE_KEY) return;
  const parsed = parseDecisions(event.newValue);
  decisionCache = parsed.decisions;
  storageOk = parsed.ok;
  activeCache.clear();
  emit(globalThis.document?.documentElement);
}

let storageListener = false;

function listenStorage() {
  if (storageListener) return;
  storageListener = true;
  try {
    globalThis.window?.addEventListener?.('storage', onStorage);
  } catch { /* окружение без window (node:test): синхронизация не нужна */ }
}

/* Прочитать решения один раз за жизнь модуля. */
function ensureDecisions() {
  if (decisionCache) return decisionCache;
  decisionCache = new Map();
  listenStorage();
  let raw = null;
  try {
    raw = typeof localStorage === 'undefined' ? null : localStorage.getItem(STORAGE_KEY);
  } catch {
    storageOk = false;
    return decisionCache;
  }
  if (!raw) return decisionCache;
  const parsed = parseDecisions(raw);
  decisionCache = parsed.decisions;
  if (!parsed.ok) storageOk = false;
  return decisionCache;
}

function decisionFor(id) {
  const decision = ensureDecisions().get(id);
  if (!decision) return null;
  const group = index().byId.get(id);
  return group && group.signature === decision.group ? decision : null;
}

function persist() {
  const plain = Object.create(null);
  for (const [id, decision] of ensureDecisions()) {
    plain[id] = { group: decision.group, at: decision.at };
  }
  try {
    if (typeof localStorage === 'undefined') {
      storageOk = false;
      return false;
    }
    localStorage.setItem(STORAGE_KEY, JSON.stringify(plain));
    storageOk = true;
    return true;
  } catch {
    storageOk = false;
    return false;
  }
}

function emit(target) {
  if (!target || typeof target.dispatchEvent !== 'function') return;
  const Ctor = globalThis.Event;
  const event = typeof Ctor === 'function'
    ? new Ctor('duplicates-changed', { bubbles: true })
    : { type: 'duplicates-changed', bubbles: true };
  target.dispatchEvent(event);
}

function activeIds(group) {
  return group.ids.filter(id => !decisionFor(id));
}

function detachedIds(group) {
  return group.ids.filter(id => decisionFor(id));
}

/** Текущая группа вакансии с учётом ручных разделений — `{ids, reasons}` или null.
    `ids` в порядке исходной группы (первый — предпочтительный) и только неотделённые;
    одна оставшаяся карточка дублем не считается. Для всех участников одной группы
    возвращается тот же объект; читает localStorage один раз. */
export function duplicateGroup(id) {
  const key = idOf(id);
  if (!key) return null;
  const group = index().byId.get(key);
  if (!group || decisionFor(key)) return null;
  const ids = activeIds(group);
  if (ids.length < 2) return null;
  const cached = activeCache.get(group.signature);
  if (cached) return cached;
  const value = { ids, reasons: [...group.reasons] };
  activeCache.set(group.signature, value);
  return value;
}

/** Отделить карточку от остальных в её исходной группе. `target` — корень панели:
    после изменения он получит `duplicates-changed`. Возвращает
    `{changed, saved}`; `saved=false` — localStorage недоступен, решение живёт до
    перезагрузки. */
export function detachDuplicate(id, target = null) {
  const key = idOf(id);
  const group = index().byId.get(key);
  if (!group || decisionFor(key)) return { changed: false, saved: true };
  ensureDecisions().set(key, { group: group.signature, at: Date.now() });
  activeCache.clear();
  const saved = persist();
  emit(target);
  return { changed: true, saved };
}

/** Вернуть ранее отделённую карточку в исходную группу. */
export function restoreDuplicate(id, target = null) {
  const key = idOf(id);
  if (!index().byId.get(key) || !decisionFor(key)) return { changed: false, saved: true };
  ensureDecisions().delete(key);
  activeCache.clear();
  const saved = persist();
  emit(target);
  return { changed: true, saved };
}

/** false — localStorage не прочитался (или последняя запись не удалась): панель
    предупредит, что разделение не переживёт перезагрузку. */
export function duplicateStorageAvailable() {
  ensureDecisions();
  return storageOk;
}

function cardTitle(id, vacancy) {
  return text(vacancy?.name) || `Вакансия ${id}`;
}

function cardSalary(vacancy) {
  if (!vacancy) return '';
  const from = vacancy.sal_from;
  const to = vacancy.sal_to;
  if (from == null && to == null) return '';
  return fmtSal(vacancy);
}

function cardTechs(vacancy) {
  if (!vacancy || !Array.isArray(vacancy.techs)) return [];
  return vacancy.techs.filter(tech => typeof tech === 'string' && tech.trim());
}

function cardSource(vacancy) {
  const source = text(vacancy?.source);
  return source ? portalSite(source) : '';
}

function titleNode(id, vacancy) {
  const href = safeUrl(vacancy?.url) || hhUrl(id);
  const title = cardTitle(id, vacancy);
  if (!href) return node('div', 'dup-title', title);
  const link = node('a', 'dup-title', title);
  link.href = href;
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
  return link;
}

function cardNode(id, vacancy, { preferred = false, onDetach = null } = {}) {
  const article = node('article', 'dup-card');
  article.dataset.id = id;
  if (preferred) article.dataset.preferred = '1';

  const head = node('div', 'dup-card-head');
  head.appendChild(titleNode(id, vacancy));
  if (preferred) head.appendChild(node('span', 'dup-preferred', 'основная'));
  article.appendChild(head);

  const meta = node('div', 'dup-meta');
  const employer = text(vacancy?.employer);
  meta.appendChild(node('span', employer ? 'dup-employer' : 'dup-employer dup-empty',
    employer || 'Работодатель не указан'));
  const source = cardSource(vacancy);
  meta.appendChild(node('span', source ? 'dup-source' : 'dup-source dup-empty',
    source || 'Источник не указан'));
  const salary = cardSalary(vacancy);
  meta.appendChild(node('span', salary ? 'dup-salary' : 'dup-salary dup-empty',
    salary || 'Зарплата не указана'));
  article.appendChild(meta);

  const techs = cardTechs(vacancy);
  if (techs.length) {
    const list = node('ul', 'dup-techs');
    for (const tech of techs.slice(0, TECH_LIMIT)) {
      list.appendChild(node('li', 'dup-tech', tech));
    }
    if (techs.length > TECH_LIMIT) {
      list.appendChild(node('li', 'dup-tech dup-more', `+${techs.length - TECH_LIMIT}`));
    }
    article.appendChild(list);
  } else {
    article.appendChild(node('p', 'dup-missing-tech', 'Стек не указан'));
  }

  if (!vacancy) {
     article.appendChild(node('p', 'dup-missing', 'Вакансии нет в текущем срезе.'));
  }

  if (onDetach) {
    const actions = node('div', 'dup-card-actions');
    actions.appendChild(button('dup-detach', 'Отделить', () => onDetach(id, cardTitle(id, vacancy))));
    article.appendChild(actions);
  }
  return article;
}

function detachedNode(id, vacancy, onRestore) {
  const item = node('li', 'dup-detached-item');
  item.dataset.id = id;
  const title = text(vacancy?.name) || `Вакансия ${id}`;
  item.appendChild(node('span', 'dup-detached-title', title));
  item.appendChild(button('dup-restore', 'Вернуть в группу', () => onRestore(id, title)));
  return item;
}

/** Панель «Дубли» в «Обзоре поиска». `focusVid` открывает группу конкретной вакансии:
    сбрасывает поиск, перелистывает на её страницу и подсвечивает. */
export async function renderDuplicates(root, signal, vacanciesById = {}, focusVid = null) {
  const vmap = vacanciesById && typeof vacanciesById === 'object' ? vacanciesById : {};
  await Promise.resolve();
  if (signal?.aborted) return;

  const { groups, skipped, byId } = index();
  ensureDecisions();

  const focusKey = idOf(focusVid);
  const focusGroup = focusKey ? byId.get(focusKey) : null;
  const state = {
    query: '',
    page: 1,
    focus: focusGroup?.signature || '',
    focusJump: Boolean(focusGroup),
    focusNode: null,
    scrolled: false,
    message: '',
    last: null,
    storageWarning: false,
    focusError: focusKey && !focusGroup ? `Вакансия ${focusKey} не входит в группы дублей.` : '',
  };
  let listHost = null;

  function searchText(group) {
    const parts = [...group.reasons];
    for (const id of group.ids) {
      const vacancy = vacancyOf(id, vmap);
      parts.push(id, text(vacancy?.name), text(vacancy?.employer), text(vacancy?.source));
      parts.push(...cardTechs(vacancy));
    }
    return parts.map(text).join(' ').toLowerCase();
  }

  function groupMatches(group, query) {
    return !query || searchText(group).includes(query);
  }

  function detach(id, title) {
    if (signal?.aborted) return;
    const result = detachDuplicate(id, root);
    if (!result.changed) return;
    state.last = { id, op: 'detach', title };
    state.message = `«${title}» отделена от группы.`;
    state.storageWarning = !result.saved;
    draw();
  }

  function restore(id, title) {
    if (signal?.aborted) return;
    const result = restoreDuplicate(id, root);
    if (!result.changed) return;
    state.last = { id, op: 'restore', title };
    state.message = `«${title}» возвращена в группу.`;
    state.storageWarning = !result.saved;
    draw();
  }

  function undo() {
    if (signal?.aborted) return;
    const last = state.last;
    if (!last) return;
    const result = last.op === 'detach'
      ? restoreDuplicate(last.id, root)
      : detachDuplicate(last.id, root);
    if (!result.changed) return;
    state.last = null;
    state.message = 'Действие отменено.';
    state.storageWarning = !result.saved;
    draw();
  }

  function groupNode(group, number, total) {
    const active = activeIds(group);
    const detached = detachedIds(group);
    const section = node('section', 'dup-group');
    section.dataset.group = group.signature;
    section.dataset.total = String(total);
    if (group.signature === state.focus) {
      section.classList.add('dup-group-focus');
      if (!state.scrolled) state.focusNode = section;
    }

    const head = node('div', 'dup-group-head');
    head.appendChild(node('h4', '', `Группа ${number} из ${total}`));
    head.appendChild(node('span', 'dup-count',
      `Карточек: ${active.length} из ${group.ids.length}`));
    section.appendChild(head);

    if (group.reasons.length) {
      const reasons = node('div', 'dup-reasons');
      reasons.appendChild(node('span', 'dup-reasons-label', 'Почему считаем дублями:'));
      for (const reason of group.reasons) reasons.appendChild(node('span', 'dup-reason', reason));
      section.appendChild(reasons);
    } else {
      section.appendChild(node('p', 'dup-no-reason', 'Причина не указана.'));
    }

    if (active.length) {
      const cards = node('div', 'dup-cards');
      active.forEach((id, position) => {
        cards.appendChild(cardNode(id, vacancyOf(id, vmap), {
          preferred: position === 0,
          onDetach: detach,
        }));
      });
      section.appendChild(cards);
    }
    if (active.length < 2) {
      section.appendChild(node('p', 'insight-note dup-split-note',
        active.length
          ? 'Дублей не осталось — карточка отделена от остальных.'
          : 'Все карточки разделены вручную.'));
    }

    if (detached.length) {
      const box = node('div', 'dup-detached');
      box.appendChild(node('h5', '', 'Разделены вручную'));
      const list = node('ul', 'dup-detached-list');
      for (const id of detached) {
        list.appendChild(detachedNode(id, vacancyOf(id, vmap), restore));
      }
      box.appendChild(list);
      section.appendChild(box);
    }
    return section;
  }

  function pagerNode(page, pages, total) {
    const pager = node('div', 'dup-pager');
    const prev = button('dup-prev', 'Назад', () => {
      if (state.page <= 1) return;
      state.page -= 1;
      renderList();
    });
    prev.disabled = page <= 1;
    pager.appendChild(prev);
    pager.appendChild(node('span', 'dup-page', `Страница ${page} из ${pages}`));
    const next = button('dup-next', 'Вперёд', () => {
      if (state.page >= pages) return;
      state.page += 1;
      renderList();
    });
    next.disabled = page >= pages;
    pager.appendChild(next);
    pager.appendChild(node('span', 'dup-total', `Всего групп: ${total}`));
    return pager;
  }

  function renderList() {
    if (!listHost) return;
    const query = state.query.trim().toLowerCase();
    const filtered = groups.filter(group => groupMatches(group, query));
    const pages = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
    if (state.focusJump) {
      const position = filtered.findIndex(group => group.signature === state.focus);
      if (position >= 0) state.page = Math.floor(position / PAGE_SIZE) + 1;
      state.focusJump = false;
    }
    const page = Math.min(Math.max(state.page, 1), pages);
    state.page = page;
    const start = (page - 1) * PAGE_SIZE;
    const shown = filtered.slice(start, start + PAGE_SIZE);
    const nodes = [];
    if (!groups.length) {
      nodes.push(node('p', 'insight-note', 'Похожих вакансий не нашлось.'));
    } else if (!filtered.length) {
      nodes.push(node('p', 'insight-note', 'Ничего не найдено.'));
    } else {
      shown.forEach((group, position) => {
        nodes.push(groupNode(group, start + position + 1, filtered.length));
      });
      nodes.push(pagerNode(page, pages, filtered.length));
    }
    listHost.replaceChildren(...nodes);
  }

  function searchNode() {
    const box = node('div', 'dup-search');
    const label = node('label', 'dup-search-label');
    label.appendChild(node('span', 'dup-search-caption', 'Поиск по дублям'));
    const input = node('input', 'dup-input');
    input.type = 'search';
    input.placeholder = SEARCH_PLACEHOLDER;
    input.value = state.query;
    input.dataset.field = 'duplicates-search';
    input.addEventListener('input', () => {
      state.query = input.value;
      state.page = 1;
      state.focusJump = false;
      renderList();
    });
    label.appendChild(input);
    box.appendChild(label);
    return box;
  }

  function undoBar() {
    const bar = node('div', 'dup-undo');
    bar.appendChild(node('span', 'dup-undo-text', state.message));
    bar.appendChild(button('dup-undo-btn', 'Отменить', undo));
    return bar;
  }

  function draw() {
    const nodes = [];
    nodes.push(node('h3', '', TITLE));
    nodes.push(node('p', 'insight-note', INTRO));
    if (state.focusError) nodes.push(node('p', 'insight-warning', state.focusError));
    if (skipped) {
      nodes.push(node('p', 'insight-warning',
        `Пропущено групп: ${skipped} — ID повторяется или в группе меньше двух карточек.`));
    }
    if (!duplicateStorageAvailable() || state.storageWarning) {
      nodes.push(node('p', 'insight-warning dup-storage-warning', STORAGE_WARNING));
    }
    nodes.push(searchNode());
    if (state.last) nodes.push(undoBar());
    else if (state.message) nodes.push(node('p', 'insight-note dup-message', state.message));
    listHost = node('div', 'dup-list');
    nodes.push(listHost);
    root.replaceChildren(...nodes);
    renderList();
    if (!state.scrolled && state.focusNode
        && typeof state.focusNode.scrollIntoView === 'function') {
      state.scrolled = true;
      state.focusNode.scrollIntoView({ block: 'start' });
    }
  }

  if (signal?.aborted) return;
  draw();
}
