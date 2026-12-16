/* Канбан собеседований (IDEA.7): `GET/POST api/kanban` в пустом div общего диалога.

   Контракт сервера — `hrwork/application/kanban.py`: этапы и их подписи приходят в
   ответе (второго словаря в JS нет), карточка несёт снимок вакансии и `rev`.
   Правка формы НЕ автосохраняется: `root.dataset.dirty='1'` появляется на первом вводе
   и снимается только сохранением или отменой (main.js перехватывает закрытие диалога).
   Быстрый вызов из модалки ленты: четвёртый аргумент `focusVid` потребляется ОДИН раз —
   после внутренней перезагрузки доски он уже не открывает форму повторно.

   DOM — безопасный (createElement/textContent): названия и заметки приходят из чужих
   источников. Ссылка строится только из http(s)-URL или числового hh-id. */

const API = 'api/kanban';
const HH_VACANCY_ID_RX = /^\d{1,20}$/;
const SAFE_URL_RX = /^https?:\/\//i;
const SEARCH_LIMIT = 20;
const DASH = '—';
const INTRO = 'Карточка останется на доске, даже если вакансия исчезнет из ленты. Смена этапа не отправляет отклик.';
const DIRTY_CONFIRM = 'Есть несохранённые изменения карточки. Продолжить без сохранения?';
const DELETE_CONFIRM = 'Удалить карточку с доски? Заметки и контакты будут потеряны.';
const STALE_NOTE = 'Карточку изменили в другой вкладке. Проверьте поля и сохраните ещё раз.';
const FIELD_SPECS = [
  ['stage', 'Этап', 'select'],
  ['salary_expectation', 'Зарплатные ожидания', 'text'],
  ['next_step_at', 'Дата следующего шага', 'date'],
  ['next_step', 'Следующий шаг', 'text'],
  ['contacts', 'Контакты (имя, телефон, телеграм)', 'textarea'],
  ['notes', 'Заметки', 'textarea'],
];

function node(tag, className = '', text = null) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text !== null) el.textContent = text;
  return el;
}

function text(value) {
  return typeof value === 'string' ? value : '';
}

function safeUrl(value) {
  const url = text(value).trim();
  return SAFE_URL_RX.test(url) ? url : '';
}

function hhUrl(id) {
  const s = String(id ?? '');
  return HH_VACANCY_ID_RX.test(s) ? `https://hh.ru/vacancy/${s}` : '';
}

function vacancyOf(id, vacanciesById) {
  if (!vacanciesById || typeof vacanciesById !== 'object') return null;
  const v = vacanciesById[id];
  return v && typeof v === 'object' ? v : null;
}

function cardOf(data, id) {
  return Array.isArray(data?.cards) ? data.cards.find(c => c?.id === id) || null : null;
}

function stageOf(data, code) {
  return Array.isArray(data?.stages) ? data.stages.find(s => s?.code === code) || null : null;
}

function stageLabel(data, code) {
  return text(stageOf(data, code)?.label) || String(code ?? DASH);
}

function pad2(value) {
  return String(value).padStart(2, '0');
}

function todayIso() {
  const d = new Date();
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
}

function fmtDate(value) {
  const s = text(value);
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s);
  if (!m) return s || DASH;
  const d = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  return Number.isNaN(d.getTime()) ? s : d.toLocaleDateString('ru-RU');
}

function isOverdue(value) {
  return /^\d{4}-\d{2}-\d{2}$/.test(text(value)) && value < todayIso();
}

function fmtCount(value) {
  return typeof value === 'number' && Number.isFinite(value) ? String(value) : '0';
}

function vacancyTitle(id, card, vmap) {
  const known = vacancyOf(id, vmap);
  return text(card?.name) || text(known?.name) || `Вакансия ${id}`;
}

function vacancyEmployer(card, vmap) {
  const known = vacancyOf(card?.id, vmap);
  return text(card?.employer) || text(known?.employer);
}

function searchTerms(v, query) {
  return text(v.id).toLowerCase().includes(query) || text(v.name).toLowerCase().includes(query)
    || text(v.employer).toLowerCase().includes(query);
}

/** Поиск вакансий ленты без второго индекса: id, название, работодатель.
    Пустой запрос -> []; порядок — порядок `V_MAP`, поэтому стабилен. */
export function searchVacancies(vacanciesById, query, limit = SEARCH_LIMIT) {
  const q = text(query).trim().toLowerCase();
  if (!q || !vacanciesById || typeof vacanciesById !== 'object') return [];
  const out = [];
  const cap = Number.isFinite(limit) && limit > 0 ? Math.floor(limit) : SEARCH_LIMIT;
  for (const id in vacanciesById) {
    if (!Object.hasOwn(vacanciesById, id)) continue;
    const raw = vacanciesById[id];
    if (!raw || typeof raw !== 'object' || !searchTerms(raw, q)) continue;
    out.push({
      id: String(raw.id ?? id),
      name: text(raw.name),
      employer: text(raw.employer),
      url: text(raw.url),
      source: text(raw.source),
    });
    if (out.length >= cap) break;
  }
  return out;
}

function requestJson(url, options, signal) {
  return fetch(url, { cache: 'no-store', ...options, signal }).then(async response => {
    let body = null;
    try {
      body = await response.json();
    } catch { /* не-JSON тело ошибки: покажем HTTP-статус */ }
    return { ok: response.ok, status: response.status, body };
  });
}

function responseDetail(body, fallback) {
  return body?.message || body?.error || body?.detail || fallback;
}

export async function renderKanban(root, signal, vacanciesById = {}, focusVid = null) {
  const vmap = vacanciesById && typeof vacanciesById === 'object' ? vacanciesById : {};
  if (root.dataset) delete root.dataset.dirty;
  const initial = await requestJson(API, {}, signal);
  if (signal?.aborted) return;
  if (!initial.ok) {
    throw new Error(`kanban: HTTP ${initial.status} — ${responseDetail(initial.body, 'ошибка')}`);
  }
  const data = initial.body;
  if (!data || !Array.isArray(data.stages) || !data.stages.length
      || !Array.isArray(data.cards)) {
    throw new Error('kanban: неверный формат ответа');
  }

  const state = {
    data,
    query: '',
    message: '',
    form: null,          // {id, isNew, rev, values, original, vacancy}
  };

  function setDirty(on) {
    if (!root.dataset) root.dataset = {};
    if (on) root.dataset.dirty = '1';
    else delete root.dataset.dirty;
  }

  function dirty() {
    return root.dataset?.dirty === '1';
  }

  function confirmDiscard() {
    if (!dirty()) return true;
    if (typeof globalThis.confirm !== 'function') return true;
    return globalThis.confirm(DIRTY_CONFIRM);
  }

  function closeForm() {
    state.form = null;
    setDirty(false);
    draw();
  }

  function openForm(id, { isNew = null } = {}) {
    const vid = String(id ?? '');
    if (!vid) return;
    if (!confirmDiscard()) return;
    const card = cardOf(state.data, vid);
    const known = vacancyOf(vid, vmap) || {};
    const create = isNew === null ? !card : Boolean(isNew);
    const values = {
      stage: card?.stage || state.data.stages[0].code,
      salary_expectation: text(card?.salary_expectation),
      next_step_at: text(card?.next_step_at),
      next_step: text(card?.next_step),
      contacts: text(card?.contacts),
      notes: text(card?.notes),
    };
    state.form = {
      id: vid,
      isNew: create,
      rev: Number.isFinite(card?.rev) ? card.rev : 0,
      values,
      original: create ? null : { ...values },
      vacancy: {
        id: vid,
        name: text(card?.name) || text(known.name),
        employer: text(card?.employer) || text(known.employer),
        url: safeUrl(card?.url) || safeUrl(known.url) || hhUrl(vid),
        source: text(card?.source) || text(known.source),
      },
    };
    state.message = '';
    setDirty(false);
    draw();
  }

  async function reload() {
    const result = await requestJson(API, {}, signal);
    if (signal?.aborted) return;
    if (!result.ok || !result.body || !Array.isArray(result.body.stages)
        || !result.body.stages.length || !Array.isArray(result.body.cards)) {
      throw new Error(responseDetail(result.body, `HTTP ${result.status}`));
    }
    state.data = result.body;
  }

  async function afterWrite(message) {
    state.message = message;
    try {
      await reload();
    } catch (error) {
      if (signal?.aborted) return;
      state.message = `${message} Доска не перезагрузилась: ${error?.message || error}`;
    }
    if (signal?.aborted) return;
    draw();
  }

  async function saveForm() {
    const form = state.form;
    if (!form || signal?.aborted || root.inert) return;
    root.inert = true;
    let result;
    try {
      if (form.isNew) {
        result = await requestJson(API, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            action: 'add',
            vacancy: form.vacancy,
            ...form.values,
          }),
        }, signal);
      } else {
        const patch = {};
        for (const key of Object.keys(form.values)) {
          if (form.values[key] !== form.original?.[key]) patch[key] = form.values[key];
        }
        if (!Object.keys(patch).length) {
          closeForm();
          return;
        }
        result = await requestJson(API, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ action: 'update', id: form.id, rev: form.rev, patch }),
        }, signal);
      }
      if (signal?.aborted) return;
      if (!result.ok) {
        if (result.status === 409 && result.body?.card) {
          const latest = result.body.card;
          form.rev = latest.rev;
          form.conflict = latest;
          state.message = STALE_NOTE;
          draw();
          return;
        }
        throw new Error(responseDetail(result.body, `HTTP ${result.status}`));
      }
      if (form.isNew && result.body.created === false) {
        state.message = 'Вакансия уже на доске. Ваш черновик не записан. Скопируйте нужные поля и откройте сохранённую карточку.';
        await afterWrite(state.message);
        return;
      }
      setDirty(false);
      state.form = null;
      state.query = '';
      await afterWrite(form.isNew ? 'Карточка добавлена.' : 'Карточка сохранена.');
    } catch (error) {
      if (signal?.aborted) return;
      state.message = `Не удалось сохранить: ${error?.message || error}`;
      draw();
    } finally {
      root.inert = false;
    }
  }

  async function moveCard(card, stage) {
    if (!card || stage === card.stage || signal?.aborted) return;
    const result = await requestJson(API, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        action: 'update', id: card.id, rev: card.rev, patch: { stage },
      }),
    }, signal).catch(error => ({ ok: false, status: 0, body: { detail: String(error) } }));
    if (signal?.aborted) return;
    if (!result.ok) {
      state.message = `Не удалось сменить этап: ${responseDetail(result.body, `HTTP ${result.status}`)}`;
      await afterWrite(state.message);
      return;
    }
    const title = vacancyTitle(card.id, card, vmap);
    await afterWrite(`«${title}» → ${stageLabel(state.data, stage)}.`);
  }

  async function removeCard(card) {
    if (!card || signal?.aborted) return;
    if (typeof globalThis.confirm === 'function' && !globalThis.confirm(DELETE_CONFIRM)) return;
    const result = await requestJson(API, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: 'remove', id: card.id, rev: card.rev }),
    }, signal).catch(error => ({ ok: false, status: 0, body: { detail: String(error) } }));
    if (signal?.aborted) return;
    if (!result.ok) {
      state.message = `Не удалось удалить: ${responseDetail(result.body, `HTTP ${result.status}`)}`;
      await afterWrite(state.message);
      return;
    }
    if (state.form?.id === card.id) {
      state.form = null;
      setDirty(false);
    }
    await afterWrite('Карточка удалена.');
  }

  function fieldControl(spec, value, form) {
    const control = node(spec[2] === 'textarea' ? 'textarea' : spec[2] === 'select' ? 'select' : 'input');
    control.className = 'kanban-input';
    control.dataset.field = spec[0];
    if (spec[2] === 'select') {
      for (const stage of state.data.stages) {
        const option = node('option', '', text(stage.label) || stage.code);
        option.value = stage.code;
        if (value === stage.code) option.selected = true;
        control.appendChild(option);
      }
      control.value = value;
    } else {
      if (spec[2] === 'date') control.type = 'date';
      control.value = value;
    }
    const remember = () => {
      form.values[spec[0]] = control.value;
      setDirty(true);
    };
    control.addEventListener('input', remember);
    control.addEventListener('change', remember);
    return control;
  }

  function formNode() {
    const form = state.form;
    const box = node('form', 'kanban-form');
    box.dataset.id = form.id;
    box.dataset.isNew = form.isNew ? '1' : '0';
    box.addEventListener('submit', event => {
      if (event?.preventDefault) event.preventDefault();
      saveForm();
    });
    const head = node('div', 'kanban-form-head');
    const title = vacancyTitle(form.id, form.isNew ? null : { ...form.vacancy }, vmap);
    head.appendChild(node('h4', '', form.isNew ? `Новая карточка: ${title}` : `Карточка: ${title}`));
    box.appendChild(head);

    const employer = vacancyEmployer({ ...form.vacancy, id: form.id }, vmap);
    if (employer) box.appendChild(node('p', 'insight-note', employer));
    const href = safeUrl(form.vacancy.url) || hhUrl(form.id);
    if (href) {
      const link = node('a', 'kanban-link', 'Открыть вакансию');
      link.href = href;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      box.appendChild(link);
    }

    for (const spec of FIELD_SPECS) {
      const label = node('label', 'kanban-field');
      label.appendChild(node('span', '', spec[1]));
      const key = spec[0];
      if (form.conflict && form.conflict[key] !== form.original[key]) {
        const value = form.conflict[key];
        const shown = key === 'stage' ? stageLabel(state.data, value) : value;
        label.appendChild(node('span', 'insight-warning', `На доске: ${shown || 'пусто'}`));
      }
      label.appendChild(fieldControl(spec, form.values[spec[0]] ?? '', form));
      box.appendChild(label);
    }

    const actions = node('div', 'insight-actions');
    const save = node('button', '', 'Сохранить');
    save.type = 'submit';
    actions.appendChild(save);
    const cancel = node('button', '', 'Отмена');
    cancel.type = 'button';
    cancel.addEventListener('click', closeForm);
    actions.appendChild(cancel);
    if (!form.isNew) {
      const remove = node('button', 'kanban-danger', 'Удалить');
      remove.type = 'button';
      remove.addEventListener('click', () => {
        const card = cardOf(state.data, form.id);
        if (card) removeCard({ ...card, rev: form.rev });
      });
      actions.appendChild(remove);
    }
    box.appendChild(actions);
    return box;
  }

  function resultButton(id, name, employer, fromBoard) {
    const button = node('button', 'kanban-result');
    button.type = 'button';
    button.dataset.id = id;
    const title = node('strong', '', name || `Вакансия ${id}`);
    button.appendChild(title);
    if (employer) button.appendChild(node('span', 'insight-note', employer));
    button.appendChild(node('span', fromBoard ? 'kanban-on-board' : 'kanban-from-feed',
      fromBoard ? 'на доске' : 'из ленты'));
    button.addEventListener('click', () => openForm(id, { isNew: !fromBoard }));
    return button;
  }

  function renderResultsInto(container) {
    container.replaceChildren();
    const query = state.query.trim().toLowerCase();
    if (!query) return;
    if (query.length < 2) {
      container.appendChild(node('p', 'insight-note', 'Нужно минимум 2 символа.'));
      return;
    }
    const found = [];
    const seen = new Set();
    for (const card of state.data.cards) {
      const haystack = [card.id, card.name, card.employer, card.notes]
        .map(text).join(' ').toLowerCase();
      if (!haystack.includes(query)) continue;
      seen.add(card.id);
      found.push(resultButton(card.id, vacancyTitle(card.id, card, vmap),
        vacancyEmployer(card, vmap), true));
      if (found.length >= SEARCH_LIMIT) break;
    }
    if (found.length < SEARCH_LIMIT) {
      for (const v of searchVacancies(vmap, query, SEARCH_LIMIT - found.length)) {
        if (seen.has(v.id)) continue;
        found.push(resultButton(v.id, v.name, v.employer, false));
        if (found.length >= SEARCH_LIMIT) break;
      }
    }
    if (!found.length) {
      container.appendChild(node('p', 'insight-note', 'Ничего не найдено.'));
      return;
    }
    for (const item of found) container.appendChild(item);
  }

  function searchNode() {
    const box = node('div', 'kanban-search');
    const label = node('label', 'kanban-field');
    label.appendChild(node('span', '', 'Найти вакансию в ленте или на доске'));
    const input = node('input', 'kanban-input');
    input.type = 'search';
    input.placeholder = 'Название, работодатель или id';
    input.value = state.query;
    input.dataset.field = 'search';
    label.appendChild(input);
    box.appendChild(label);
    const results = node('div', 'kanban-results');
    input.addEventListener('input', () => {
      state.query = input.value;
      renderResultsInto(results);
    });
    box.appendChild(results);
    renderResultsInto(results);
    return box;
  }

  function cardNode(card) {
    const article = node('article', `kanban-card kanban-stage-${card.stage}`);
    article.dataset.id = card.id;
    article.dataset.stage = card.stage;
    const known = vacancyOf(card.id, vmap);
    const title = vacancyTitle(card.id, card, vmap);
    const href = safeUrl(card.url) || hhUrl(card.id);
    if (href) {
      const link = node('a', 'kanban-title', title);
      link.href = href;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      article.appendChild(link);
    } else {
      article.appendChild(node('div', 'kanban-title', title));
    }
    const employer = vacancyEmployer(card, vmap);
    if (employer) article.appendChild(node('div', 'kanban-employer', employer));
    if (!known) {
      article.appendChild(node('div', 'kanban-missing',
        'Вакансии нет в текущей ленте — карточка сохранена со снимком.'));
    }

    if (card.salary_expectation) {
      article.appendChild(node('div', 'kanban-salary',
        `Ожидания: ${card.salary_expectation}`));
    }
    if (card.next_step_at || card.next_step) {
      const next = node('div', 'kanban-next');
      if (card.next_step_at) {
        const date = node('span', isOverdue(card.next_step_at) ? 'kanban-overdue' : '',
          fmtDate(card.next_step_at));
        next.appendChild(date);
        if (isOverdue(card.next_step_at)) next.appendChild(node('span', 'kanban-overdue', ' — просрочено'));
      }
      if (card.next_step) {
        next.appendChild(node('span', '', `${card.next_step_at ? ': ' : ''}${card.next_step}`));
      }
      article.appendChild(next);
    }
    if (card.contacts) {
      article.appendChild(node('p', 'kanban-contact', `Контакты: ${card.contacts}`));
    }
    if (card.notes) {
      const details = node('details', 'kanban-notes');
      details.appendChild(node('summary', '', 'Заметки'));
      details.appendChild(node('p', '', card.notes));
      article.appendChild(details);
    }

    const manage = node('div', 'kanban-card-actions');
    const stage = node('select', 'kanban-input');
    stage.dataset.role = 'stage';
    stage.title = 'Этап карточки';
    for (const item of state.data.stages) {
      const option = node('option', '', text(item.label) || item.code);
      option.value = item.code;
      if (item.code === card.stage) option.selected = true;
      stage.appendChild(option);
    }
    stage.value = card.stage;
    stage.addEventListener('change', () => moveCard(card, stage.value));
    manage.appendChild(stage);
    const edit = node('button', '', 'Изменить');
    edit.type = 'button';
    edit.addEventListener('click', () => openForm(card.id, { isNew: false }));
    manage.appendChild(edit);
    const remove = node('button', 'kanban-danger', 'Удалить');
    remove.type = 'button';
    remove.addEventListener('click', () => removeCard(card));
    manage.appendChild(remove);
    article.appendChild(manage);
    return article;
  }

  function boardNode() {
    const board = node('div', 'kanban-board');
    for (const stage of state.data.stages) {
      const column = node('section', 'kanban-col');
      column.dataset.stage = stage.code;
      const cards = state.data.cards.filter(card => card.stage === stage.code);
      const head = node('div', 'kanban-col-head');
      head.appendChild(node('h4', '', text(stage.label) || stage.code));
      head.appendChild(node('span', 'kanban-count', fmtCount(cards.length)));
      column.appendChild(head);
      if (!cards.length) {
        column.appendChild(node('p', 'insight-note', 'Пусто'));
      } else {
        for (const card of cards) column.appendChild(cardNode(card));
      }
      board.appendChild(column);
    }
    return board;
  }

  function draw() {
    const nodes = [];
    nodes.push(node('h3', '', 'Канбан собеседований'));
    nodes.push(node('p', 'insight-note', INTRO));
    if (state.data.error) {
      nodes.push(node('p', 'insight-warning',
        `Доска не прочитана целиком: ${state.data.error}. Записи заблокированы до исправления файла.`));
    }
    if (Array.isArray(state.data.warnings) && state.data.warnings.length) {
      nodes.push(node('p', 'insight-warning',
        `Пропущены записи: ${state.data.warnings.join('; ')}`));
    }
    if (!state.form) nodes.push(searchNode());
    const message = node('p', 'insight-warning kanban-message', state.message);
    message.hidden = !state.message;
    nodes.push(message);
    if (state.form) nodes.push(formNode());
    nodes.push(boardNode());
    root.replaceChildren(...nodes);
  }

  if (focusVid) openForm(focusVid);
  else draw();
}
