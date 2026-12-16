/* Канбан (IDEA.7): рендер доски, поиск по V_MAP, форма без автозаписи, dirty-флаг,
   смена этапа/удаление и восстановление после stale-конфликта. */
import assert from 'node:assert/strict';
import { beforeEach, describe, it } from 'node:test';

import { FakeEl } from './helpers/feed-dom.js';

globalThis.document = { createElement: tag => new FakeEl(tag) };
const { renderKanban, searchVacancies } = await import('../../src/feed/kanban.js');

const STAGES = [
  { code: 'saved', label: 'Сохранено' },
  { code: 'applied', label: 'Отклик отправлен' },
  { code: 'screening', label: 'Скрининг' },
  { code: 'interview', label: 'Собеседование' },
  { code: 'offer', label: 'Оффер' },
  { code: 'rejected', label: 'Отказ' },
];
const STALE_NOTE = 'Карточку изменили в другой вкладке. Проверьте поля и сохраните ещё раз.';

function card(overrides = {}) {
  return {
    id: '1',
    rev: 0,
    stage: 'saved',
    name: 'Python-разработчик',
    employer: 'Ромашка',
    url: 'https://hh.ru/vacancy/1',
    source: 'hh',
    notes: '',
    contacts: '',
    salary_expectation: '',
    next_step_at: '',
    next_step: '',
    created_at: '2026-12-16T10:00:00+00:00',
    updated_at: '2026-12-16T10:00:00+00:00',
    stage_changed_at: '2026-12-16T10:00:00+00:00',
    ...overrides,
  };
}

function board(cards = [], extra = {}) {
  return {
    version: 1,
    stages: STAGES,
    cards,
    updated_at: '2026-12-16T10:00:00+00:00',
    warnings: [],
    ...extra,
  };
}

const VMAP = {
  1: { id: '1', name: 'Из ленты', employer: 'ООО Лента', url: 'https://hh.ru/vacancy/1', source: 'hh' },
  2: { id: '2', name: 'Python Developer', employer: 'Кеш', url: 'https://hh.ru/vacancy/2', source: 'hh' },
  3: { id: '3', name: 'PyTorch Engineer', employer: 'Кеш', url: 'https://hh.ru/vacancy/3', source: 'hh' },
};

function root() {
  return new FakeEl('div');
}

function signal() {
  return new AbortController().signal;
}

function jsonResponse(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  };
}

function stubFetch(queue) {
  const calls = [];
  globalThis.fetch = async (url, options = {}) => {
    calls.push({ url, options });
    const next = queue.shift();
    if (!next) throw new Error(`unexpected fetch: ${url}`);
    if (next instanceof Error) throw next;
    return next;
  };
  return calls;
}

function settle() {
  return new Promise(resolve => setTimeout(resolve, 0));
}

function walk(item, out = []) {
  out.push(item);
  for (const child of item.children) walk(child, out);
  return out;
}

function textOf(item) {
  return (item.textContent || '') + item.children.map(textOf).join('');
}

function allByTag(item, tag) {
  return walk(item).filter(n => n.tagName === tag.toUpperCase());
}

function byClass(item, className) {
  return walk(item).filter(n => String(n.className).split(/\s+/).includes(className));
}

function findButton(item, label) {
  return allByTag(item, 'button').find(b => textOf(b) === label);
}

function control(item, field) {
  return walk(item).find(n => n.dataset?.field === field);
}

function click(item) {
  item.dispatch('click');
}

function submit(form) {
  form.dispatch('submit', { preventDefault() {} });
}

function bodyOf(call) {
  return JSON.parse(call.options.body);
}

beforeEach(() => {
  delete globalThis.confirm;
  globalThis.fetch = async () => { throw new Error('fetch not stubbed'); };
});

describe('searchVacancies', () => {
  it('ищет по id, названию и работодателю без учёта регистра', () => {
    const found = searchVacancies({
      1: { id: '1', name: 'Python-разработчик', employer: 'Ромашка' },
      2: { id: '2', name: 'Go-разработчик', employer: 'Python Lab' },
      3: { id: '3', name: 'Аналитик', employer: 'Другая' },
    }, 'PYTHON');

    assert.deepEqual(found.map(v => v.id), ['1', '2']);
    assert.deepEqual(found[0], {
      id: '1', name: 'Python-разработчик', employer: 'Ромашка', url: '', source: '',
    });
  });

  it('пустой запрос и отсутствие карты дают пустой список', () => {
    assert.deepEqual(searchVacancies(VMAP, '  '), []);
    assert.deepEqual(searchVacancies(null, 'python'), []);
  });

  it('уважает limit', () => {
    assert.deepEqual(searchVacancies(VMAP, 'python', 1).map(v => v.id), ['2']);
  });
});

describe('renderKanban — доска', () => {
  it('рисует колонки, снимок вакансии без кеша, ожидания и следующий шаг', async () => {
    const wrapper = root();
    const sig = signal();
    const calls = stubFetch([jsonResponse(200, board([
      card({
        id: '1', notes: 'позвонить', contacts: 'Ирина, @irina',
        salary_expectation: '300 000 ₽', next_step_at: '2000-01-01', next_step: 'созвон',
      }),
      card({ id: 'lost-99', name: 'Пропавшая вакансия', url: '', next_step_at: '2999-01-01' }),
    ]))]);

    await renderKanban(wrapper, sig, VMAP);

    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, 'api/kanban');
    assert.equal(calls[0].options.cache, 'no-store');
    assert.equal(calls[0].options.signal, sig);
    assert.equal(wrapper.dataset.dirty, undefined);
    assert.equal(allByTag(wrapper, 'h3')[0].textContent, 'Канбан собеседований');

    const columns = allByTag(wrapper, 'section');
    assert.deepEqual(columns.map(c => c.dataset.stage), STAGES.map(s => s.code));
    assert.deepEqual(columns.map(c => c.children[0].children[1].textContent), ['2', '0', '0', '0', '0', '0']);
    assert.equal(columns[0].children[1].dataset.id, '1');
    assert.equal(columns[0].children[2].dataset.id, 'lost-99');

    const first = columns[0].children[1];
    assert.equal(allByTag(first, 'a')[0].textContent, 'Python-разработчик');
    assert.equal(allByTag(first, 'a')[0].href, 'https://hh.ru/vacancy/1');
    assert.equal(walk(first).some(n => n.textContent === 'Ожидания: 300 000 ₽'), true);
    assert.equal(walk(first).some(n => n.textContent === 'Контакты: Ирина, @irina'), true);
    assert.equal(walk(first).some(n => n.className === 'kanban-overdue'), true);
    assert.equal(walk(first).some(n => n.textContent === 'Заметки'), true);
    assert.equal(walk(first).some(n => n.textContent === 'позвонить'), true);

    const second = columns[0].children[2];
    assert.equal(walk(second).some(n => n.textContent
      === 'Вакансии нет в текущей ленте — карточка сохранена со снимком.'), true);
    assert.equal(allByTag(second, 'a').length, 0);
  });

  it('чужое имя остаётся текстом, javascript-url не попадает в href', async () => {
    const wrapper = root();
    stubFetch([jsonResponse(200, board([card({
      id: 'custom', name: '<b>X</b>', employer: 'A&B', url: 'javascript:alert(1)',
      notes: '<script>alert(1)</script>',
    })]))]);

    await renderKanban(wrapper, signal(), {});

    assert.equal(allByTag(wrapper, 'b').length, 0);
    assert.equal(allByTag(wrapper, 'script').length, 0);
    assert.equal(walk(wrapper).some(n => n.textContent === '<b>X</b>'), true);
    assert.equal(walk(wrapper).some(n => n.textContent === '<script>alert(1)</script>'), true);
    assert.equal(allByTag(wrapper, 'a').length, 0);
  });

  it('показывает ошибку повреждённого файла, но не прячет прочитанные карточки', async () => {
    const wrapper = root();
    stubFetch([jsonResponse(200, board([card()], { error: 'kanban.json: ожидался объект' }))]);

    await renderKanban(wrapper, signal(), VMAP);

    assert.equal(walk(wrapper).some(n => String(n.textContent).includes('Доска не прочитана целиком')), true);
    assert.equal(allByTag(wrapper, 'section')[0].children.length, 2);
  });
});

describe('renderKanban — поиск и форма', () => {
  it('находит вакансию ленты и открывает форму добавления без автозаписи', async () => {
    const wrapper = root();
    const calls = stubFetch([jsonResponse(200, board())]);

    await renderKanban(wrapper, signal(), VMAP);

    const search = control(wrapper, 'search');
    search.value = 'python';
    search.dispatch('input');
    const result = byClass(wrapper, 'kanban-result')[0];
    assert.equal(textOf(result).includes('Python Developer'), true);
    click(result);

    assert.equal(calls.length, 1, 'открытие формы не пишет на диск');
    assert.equal(wrapper.dataset.dirty, undefined);
    assert.equal(allByTag(wrapper, 'h4').some(h => textOf(h) === 'Новая карточка: Python Developer'), true);

    const notes = control(wrapper, 'notes');
    notes.value = 'позвонить';
    notes.dispatch('input');
    assert.equal(wrapper.dataset.dirty, '1');

    const cancel = findButton(wrapper, 'Отмена');
    click(cancel);
    assert.equal(allByTag(wrapper, 'form').length, 0);
    assert.equal(wrapper.dataset.dirty, undefined);
    assert.equal(calls.length, 1);
  });

  it('add сохраняет форму одним POST и перезагружает доску', async () => {
    const wrapper = root();
    const created = card({ notes: 'позвонить' });
    const calls = stubFetch([
      jsonResponse(200, board()),
      jsonResponse(200, { created: true, card: created }),
      jsonResponse(200, board([created])),
    ]);

    await renderKanban(wrapper, signal(), VMAP);
    const search = control(wrapper, 'search');
    search.value = 'PyTorch';
    search.dispatch('input');
    click(byClass(wrapper, 'kanban-result')[0]);

    const notes = control(wrapper, 'notes');
    notes.value = 'позвонить';
    notes.dispatch('input');
    const stage = control(wrapper, 'stage');
    stage.value = 'applied';
    stage.dispatch('change');
    submit(allByTag(wrapper, 'form')[0]);
    await settle();

    assert.equal(calls.length, 3);
    assert.deepEqual(bodyOf(calls[1]), {
      action: 'add',
      vacancy: {
        id: '3', name: 'PyTorch Engineer', employer: 'Кеш',
        url: 'https://hh.ru/vacancy/3', source: 'hh',
      },
      stage: 'applied',
      salary_expectation: '',
      next_step_at: '',
      next_step: '',
      contacts: '',
      notes: 'позвонить',
    });
    assert.equal(calls[2].options.method, undefined);
    assert.equal(allByTag(wrapper, 'form').length, 0);
    assert.equal(wrapper.dataset.dirty, undefined);
    assert.equal(walk(wrapper).some(n => n.textContent === 'Карточка добавлена.'), true);
    assert.equal(byClass(wrapper, 'kanban-card').length, 1);
  });

  it('при одновременном добавлении из другой вкладки черновик остаётся доступен', async () => {
    const wrapper = root();
    stubFetch([
      jsonResponse(200, board()),
      jsonResponse(200, { created: false, card: card() }),
      jsonResponse(200, board([card()])),
    ]);
    await renderKanban(wrapper, signal(), VMAP, '1');
    const notes = control(wrapper, 'notes');
    notes.value = 'второй контакт';
    notes.dispatch('input');
    submit(allByTag(wrapper, 'form')[0]);
    await settle();
    assert.equal(control(wrapper, 'notes').value, 'второй контакт');
    assert.equal(wrapper.dataset.dirty, '1');
    assert.match(byClass(wrapper, 'kanban-message')[0].textContent, /черновик не записан/);
  });

  it('быстрый vid открывается один раз и не пишет без нажатия «Сохранить»', async () => {
    const wrapper = root();
    const calls = stubFetch([jsonResponse(200, board())]);

    await renderKanban(wrapper, signal(), VMAP, '2');

    assert.equal(calls.length, 1);
    assert.equal(wrapper.dataset.dirty, undefined);
    assert.equal(allByTag(wrapper, 'h4').some(h => textOf(h) === 'Новая карточка: Python Developer'), true);
    assert.equal(control(wrapper, 'stage').value, 'saved');

    const notes = control(wrapper, 'notes');
    notes.value = 'черновик';
    notes.dispatch('input');
    assert.equal(wrapper.dataset.dirty, '1');

    click(findButton(wrapper, 'Отмена'));
    assert.equal(allByTag(wrapper, 'form').length, 0);
    assert.equal(wrapper.dataset.dirty, undefined);
    assert.equal(calls.length, 1);
  });

  it('редактирование отправляет только изменённые поля и переживает stale-конфликт', async () => {
    const wrapper = root();
    const initial = card({ rev: 3, notes: 'старое' });
    const calls = stubFetch([
      jsonResponse(200, board([initial])),
      jsonResponse(409, { error: 'stale', card: card({ rev: 4, notes: 'чужая правка' }) }),
      jsonResponse(200, { card: card({ rev: 5, notes: 'новое' }) }),
      jsonResponse(200, board([card({ rev: 5, notes: 'новое' })])),
    ]);

    await renderKanban(wrapper, signal(), VMAP);
    click(findButton(wrapper, 'Изменить'));
    assert.equal(allByTag(wrapper, 'h4').some(h => textOf(h) === 'Карточка: Python-разработчик'), true);

    const notes = control(wrapper, 'notes');
    notes.value = 'новое';
    notes.dispatch('input');
    submit(allByTag(wrapper, 'form')[0]);
    await settle();

    assert.deepEqual(bodyOf(calls[1]), {
      action: 'update', id: '1', rev: 3, patch: { notes: 'новое' },
    });
    assert.equal(wrapper.dataset.dirty, '1');
    assert.equal(walk(wrapper).some(n => n.textContent === STALE_NOTE), true);
    assert.equal(control(wrapper, 'notes').value, 'новое', 'введённое не стирается');
    assert.equal(walk(wrapper).some(n => n.textContent === 'На доске: чужая правка'), true);
    assert.equal(allByTag(wrapper, 'form').length, 1);

    submit(allByTag(wrapper, 'form')[0]);
    await settle();

    assert.deepEqual(bodyOf(calls[2]), {
      action: 'update', id: '1', rev: 4, patch: { notes: 'новое' },
    });
    assert.equal(calls.length, 4);
    assert.equal(allByTag(wrapper, 'form').length, 0);
    assert.equal(wrapper.dataset.dirty, undefined);
    assert.equal(byClass(wrapper, 'kanban-card')[0].dataset.stage, 'saved');
  });
});

describe('renderKanban — управление карточками', () => {
  it('смена этапа отправляет patch stage и перерисовывает колонку', async () => {
    const wrapper = root();
    const before = card({ rev: 0 });
    const after = card({ rev: 1, stage: 'interview' });
    const calls = stubFetch([
      jsonResponse(200, board([before])),
      jsonResponse(200, { card: after }),
      jsonResponse(200, board([after])),
    ]);

    await renderKanban(wrapper, signal(), VMAP);
    const stage = walk(wrapper).find(n => n.dataset?.role === 'stage');
    stage.value = 'interview';
    stage.dispatch('change');
    await settle();

    assert.deepEqual(bodyOf(calls[1]), {
      action: 'update', id: '1', rev: 0, patch: { stage: 'interview' },
    });
    assert.equal(calls.length, 3);
    const columns = allByTag(wrapper, 'section');
    assert.equal(columns[3].children.length, 2);
    assert.equal(columns[3].children[1].dataset.id, '1');
  });

  it('удаление требует подтверждения и отправляет rev', async () => {
    const wrapper = root();
    const calls = stubFetch([
      jsonResponse(200, board([card({ rev: 2 })])),
      jsonResponse(200, { removed: '1' }),
      jsonResponse(200, board()),
    ]);
    globalThis.confirm = () => true;

    await renderKanban(wrapper, signal(), VMAP);
    click(findButton(wrapper, 'Удалить'));
    await settle();

    assert.deepEqual(bodyOf(calls[1]), { action: 'remove', id: '1', rev: 2 });
    assert.equal(calls.length, 3);
    assert.equal(byClass(wrapper, 'kanban-card').length, 0);
  });
});
