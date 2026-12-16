/* Смысловые дубли (IDEA.9): группы приходят из DUPLICATE_GROUPS_PY, ручное разделение
   живёт в localStorage, панель не ходит в сеть и не строит DOM из строк.

   Проверяем:
   - duplicateGroup: состав, причины, предпочтительный первый ID, один объект на группу;
   - границу внешних данных: группы с одним ID и пересечением по ID пропускаются;
   - разделение/возврат, сохранение между сессиями, TTL, чужой состав группы;
   - ошибку localStorage: решение работает в памяти, панель предупреждает;
   - XSS: заголовок, работодатель, стек и причина остаются текстом, javascript: не ссылка;
   - неполный V_MAP: карточка без данных всё равно видна, числовой ID ведёт на hh;
   - поиск, страницы, открытие группы по vid и подсветку;
   - событие duplicates-changed и синхронизацию вкладок через storage. */
import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { FakeEl } from './helpers/feed-dom.js';

const STORAGE_KEY = 'hh_feed_duplicate_splits_v1';
const STORAGE_WARNING = 'Не удалось сохранить решение в браузере — после перезагрузки оно пропадёт.';
const SALARY_101 = '100\u00a0000\u00a0—\u00a0150\u00a0000\u00a0₽/мес';

const GROUPS = [
  { ids: ['101', 'hirify_2'], reasons: ['Похожее описание', 'Совпадает стек'] },
  { ids: ['201', '202', '203'], reasons: ['Тот же работодатель'] },
];

const VMAP = {
  101: {
    id: '101', name: 'Python-разработчик', employer: 'Ромашка', source: 'hh',
    url: 'https://hh.ru/vacancy/101', techs: ['Python', 'FastAPI'],
    sal_from: 100000, sal_to: 150000, currency: 'RUB',
  },
  hirify_2: {
    id: 'hirify_2', name: 'Python Developer', employer: 'Ромашка', source: 'hirify',
    url: 'https://hirify.me/jobs/2', techs: ['Python', 'Django'],
    sal_from: 120000, sal_to: 180000, currency: 'RUB',
  },
  201: {
    id: '201', name: 'Backend-разработчик', employer: 'Василёк', source: 'hh',
    url: 'https://hh.ru/vacancy/201', techs: ['Go'], sal_from: null, sal_to: null,
  },
  202: {
    id: '202', name: 'Python Backend', employer: 'Василёк', source: 'hirify',
    url: 'https://hirify.me/jobs/202', techs: ['Python'], sal_from: null, sal_to: null,
  },
  203: {
    id: '203', name: 'PHP-разработчик', employer: 'Василёк', source: 'hh',
    url: 'https://hh.ru/vacancy/203', techs: ['PHP'], sal_from: null, sal_to: null,
  },
};

class FakeEvent {
  constructor(type, options = {}) {
    this.type = type;
    this.bubbles = Boolean(options.bubbles);
  }
}

function fakeDocument(documentElement = null) {
  return {
    createElement: tag => new FakeEl(tag),
    documentElement,
  };
}

function storage(initial = {}) {
  const map = new Map(Object.entries(initial));
  return {
    map,
    getItem(key) { return map.has(key) ? map.get(key) : null; },
    setItem(key, value) { map.set(key, String(value)); },
    removeItem(key) { map.delete(key); },
  };
}

globalThis.Event = FakeEvent;
globalThis.document = fakeDocument();
globalThis.localStorage = storage();
globalThis.DUPLICATE_GROUPS_PY = GROUPS;

const { duplicateGroup, detachDuplicate, duplicateStorageAvailable, renderDuplicates, restoreDuplicate }
  = await import('../../src/feed/duplicates.js');

let loadSequence = 0;

/* Свежий экземпляр модуля: кэши групп и решений у него свои, как после перезагрузки
   страницы. Глобалы выставляются ДО первого обращения к модулю. */
async function load(groups, store, { window = null, document = null } = {}) {
  globalThis.DUPLICATE_GROUPS_PY = groups;
  globalThis.localStorage = store;
  globalThis.document = document || fakeDocument();
  if (window) globalThis.window = window;
  else delete globalThis.window;
  loadSequence += 1;
  return import(`../../src/feed/duplicates.js?case=${loadSequence}`);
}

function panelRoot() {
  const root = new FakeEl('div');
  root.events = [];
  root.dispatchEvent = event => { root.events.push(event); };
  return root;
}

function signal() {
  return new AbortController().signal;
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
  return walk(item).filter(node => node.tagName === tag.toUpperCase());
}

function byClass(item, className) {
  return walk(item).filter(node => String(node.className).split(/\s+/).includes(className));
}

function cardIds(group) {
  return byClass(group, 'dup-card').map(card => card.dataset.id);
}

function alertFree(node) {
  assert.equal(node.innerHTML, '', 'модуль не должен собирать разметку строкой');
  for (const child of node.children) alertFree(child);
}

describe('duplicateGroup — состав группы', () => {
  it('возвращает ID в исходном порядке и причины; один объект на всех участников', () => {
    const first = duplicateGroup('201');
    assert.deepEqual(first, { ids: ['201', '202', '203'], reasons: ['Тот же работодатель'] });
    assert.equal(duplicateGroup('202'), first);
    assert.equal(duplicateGroup('203'), first);
    assert.deepEqual(duplicateGroup('101'), {
      ids: ['101', 'hirify_2'], reasons: ['Похожее описание', 'Совпадает стек'],
    });
  });

  it('неизвестный ID и пустое значение дают null', () => {
    assert.equal(duplicateGroup('999'), null);
    assert.equal(duplicateGroup(''), null);
    assert.equal(duplicateGroup(null), null);
  });
});

describe('граница DUPLICATE_GROUPS_PY', () => {
  it('пропускает одиночные группы и пересечение по ID, приводит ID к строкам', async () => {
    const groups = [
      { ids: ['1', '2'], reasons: ['первая'] },
      { ids: ['2', '3'], reasons: ['вторая'] },
      { ids: ['4'], reasons: ['одна'] },
      { ids: ['5', '6', '6'], reasons: ['третья', 'третья'] },
      { ids: [7, 8], reasons: [42, 'числа'] },
    ];
    const mod = await load(groups, storage());

    assert.deepEqual(mod.duplicateGroup('1'), { ids: ['1', '2'], reasons: ['первая'] });
    assert.equal(mod.duplicateGroup('3'), null);
    assert.deepEqual(mod.duplicateGroup('5'), { ids: ['5', '6'], reasons: ['третья'] });
    assert.deepEqual(mod.duplicateGroup(7), { ids: ['7', '8'], reasons: ['числа'] });

    const root = panelRoot();
    await mod.renderDuplicates(root, signal(), {});
    assert.equal(byClass(root, 'insight-warning')[0].textContent,
      'Пропущено групп: 2 — ID повторяется или в группе меньше двух карточек.');
  });
});

describe('разделение и возврат', () => {
  it('отделяет один ID, пишет решение в localStorage и шлёт событие', async () => {
    const store = storage();
    const mod = await load(GROUPS, store);
    const root = panelRoot();

    assert.deepEqual(mod.detachDuplicate('203', root), { changed: true, saved: true });
    assert.deepEqual(mod.duplicateGroup('201'),
      { ids: ['201', '202'], reasons: ['Тот же работодатель'] });
    assert.equal(mod.duplicateGroup('203'), null);
    assert.deepEqual(root.events.map(event => [event.type, event.bubbles]),
      [['duplicates-changed', true]]);

    const saved = JSON.parse(store.getItem(STORAGE_KEY));
    assert.deepEqual(Object.keys(saved), ['203']);
    assert.equal(typeof saved['203'].group, 'string');
    assert.equal(typeof saved['203'].at, 'number');

    assert.deepEqual(mod.detachDuplicate('203', root), { changed: false, saved: true });
    assert.equal(root.events.length, 1);

    assert.deepEqual(mod.restoreDuplicate('203', root), { changed: true, saved: true });
    assert.deepEqual(mod.duplicateGroup('203').ids, ['201', '202', '203']);
    assert.equal(root.events.length, 2);
    assert.deepEqual(JSON.parse(store.getItem(STORAGE_KEY)), {});
  });

  it('сохраняет решение между сессиями', async () => {
    const store = storage();
    const first = await load(GROUPS, store);
    first.detachDuplicate('203');

    const second = await load(GROUPS, store);
    assert.deepEqual(second.duplicateGroup('201').ids, ['201', '202']);
    assert.equal(second.duplicateGroup('203'), null);
  });

  it('игнорирует просроченное решение', async () => {
    const store = storage();
    const first = await load(GROUPS, store);
    first.detachDuplicate('203');
    const saved = JSON.parse(store.getItem(STORAGE_KEY));
    saved['203'].at = Date.now() - 181 * 24 * 60 * 60 * 1000;
    store.setItem(STORAGE_KEY, JSON.stringify(saved));

    const second = await load(GROUPS, store);
    assert.deepEqual(second.duplicateGroup('201').ids, ['201', '202', '203']);
  });

  it('игнорирует решение для другого состава группы', async () => {
    const store = storage();
    const first = await load(GROUPS, store);
    first.detachDuplicate('203');

    const changed = await load([
      { ids: ['201', '202', '204'], reasons: ['Тот же работодатель'] },
    ], store);
    assert.deepEqual(changed.duplicateGroup('201').ids, ['201', '202', '204']);
    assert.equal(changed.duplicateGroup('203'), null);

    const original = await load(GROUPS, store);
    assert.deepEqual(original.duplicateGroup('201').ids, ['201', '202']);
  });

  it('битое хранилище не бросает: решения нет, панель предупреждает', async () => {
    const store = storage({ [STORAGE_KEY]: '{"203":' });
    const mod = await load(GROUPS, store);

    assert.deepEqual(mod.duplicateGroup('201').ids, ['201', '202', '203']);
    assert.equal(mod.duplicateStorageAvailable(), false);
    const root = panelRoot();
    await mod.renderDuplicates(root, signal(), VMAP);
    assert.equal(byClass(root, 'dup-storage-warning')[0].textContent, STORAGE_WARNING);

    assert.deepEqual(mod.detachDuplicate('203'), { changed: true, saved: true });
    assert.equal(mod.duplicateStorageAvailable(), true);
    assert.deepEqual(Object.keys(JSON.parse(store.getItem(STORAGE_KEY))), ['203']);
  });

  it('ошибка записи: решение действует в памяти, панель предупреждает', async () => {
    const store = storage();
    store.setItem = () => { throw new Error('QuotaExceededError'); };
    const mod = await load(GROUPS, store);
    const root = panelRoot();
    await mod.renderDuplicates(root, signal(), VMAP);

    const groups = byClass(root, 'dup-group');
    byClass(groups[1], 'dup-detach')[2].dispatch('click');

    assert.deepEqual(mod.duplicateGroup('201').ids, ['201', '202']);
    assert.equal(mod.duplicateStorageAvailable(), false);
    assert.deepEqual(cardIds(byClass(root, 'dup-group')[1]), ['201', '202']);
    assert.deepEqual(byClass(root, 'dup-storage-warning').map(node => node.textContent),
      [STORAGE_WARNING]);
    assert.deepEqual(byClass(root, 'dup-detached-title').map(node => node.textContent),
      ['PHP-разработчик']);
  });
});

describe('renderDuplicates — карточки группы', () => {
  it('показывает заголовки, зарплату, стек, источники, причины и предпочтительную карточку', async () => {
    const root = panelRoot();
    await renderDuplicates(root, signal(), VMAP);

    assert.equal(allByTag(root, 'h3')[0].textContent, 'Дубли вакансий');
    const groups = byClass(root, 'dup-group');
    assert.equal(groups.length, 2);
    assert.equal(byClass(groups[0], 'dup-count')[0].textContent, 'Карточек: 2 из 2');
    assert.deepEqual(byClass(groups[0], 'dup-reason').map(node => node.textContent),
      ['Похожее описание', 'Совпадает стек']);

    const cards = byClass(groups[0], 'dup-card');
    assert.deepEqual(cardIds(groups[0]), ['101', 'hirify_2']);
    assert.equal(byClass(cards[0], 'dup-preferred')[0].textContent, 'основная');
    assert.equal(byClass(cards[0], 'dup-title')[0].textContent, 'Python-разработчик');
    assert.equal(byClass(cards[0], 'dup-title')[0].href, 'https://hh.ru/vacancy/101');
    assert.equal(byClass(cards[0], 'dup-employer')[0].textContent, 'Ромашка');
    assert.equal(byClass(cards[0], 'dup-source')[0].textContent, 'hh.ru');
    assert.equal(byClass(cards[0], 'dup-salary')[0].textContent, SALARY_101);
    assert.deepEqual(byClass(cards[0], 'dup-tech').map(node => node.textContent),
      ['Python', 'FastAPI']);
    assert.equal(byClass(cards[1], 'dup-source')[0].textContent, 'hirify.me');
    assert.equal(byClass(cards[1], 'dup-preferred').length, 0);
    assert.equal(byClass(groups[0], 'dup-detach').length, 2);
  });

  it('неполный V_MAP: карточка без данных видна, числовой ID ведёт на hh', async () => {
    const groups = [{ ids: ['998', '101', 'lost-77'], reasons: ['Похожее описание'] }];
    const mod = await load(groups, storage());
    const root = panelRoot();
    await mod.renderDuplicates(root, signal(), VMAP);

    const group = byClass(root, 'dup-group')[0];
    assert.deepEqual(cardIds(group), ['998', '101', 'lost-77']);
    const cards = byClass(group, 'dup-card');

    assert.equal(byClass(cards[0], 'dup-title')[0].textContent, 'Вакансия 998');
    assert.equal(byClass(cards[0], 'dup-title')[0].href, 'https://hh.ru/vacancy/998');
    assert.equal(byClass(cards[2], 'dup-title')[0].tagName, 'DIV');
    assert.equal(byClass(cards[2], 'dup-title')[0].textContent, 'Вакансия lost-77');
    assert.deepEqual(byClass(group, 'dup-missing').map(node => node.textContent),
      ['Вакансии нет в текущем срезе.', 'Вакансии нет в текущем срезе.']);
    assert.deepEqual(byClass(cards[2], 'dup-empty').map(node => node.textContent),
      ['Работодатель не указан', 'Источник не указан', 'Зарплата не указана']);
    assert.equal(byClass(cards[2], 'dup-missing-tech')[0].textContent, 'Стек не указан');
  });

  it('чужие строки остаются текстом, javascript: не становится ссылкой', async () => {
    const groups = [{ ids: ['x1', 'x2'], reasons: ['<svg onload=alert(1)>'] }];
    const vmap = {
      x1: {
        id: 'x1', name: '<img src=x onerror=alert(1)>', employer: '<b>ООО</b>',
        source: 'hh', url: 'javascript:alert(1)', techs: ['<script>alert(1)</script>'],
        sal_from: null, sal_to: null,
      },
      x2: {
        id: 'x2', name: 'Обычная', employer: 'Ромашка', source: 'hh',
        url: 'https://hh.ru/vacancy/x2', techs: [], sal_from: null, sal_to: null,
      },
    };
    const mod = await load(groups, storage());
    const root = panelRoot();
    await mod.renderDuplicates(root, signal(), vmap);

    alertFree(root);
    const cards = byClass(root, 'dup-card');
    const title = byClass(cards[0], 'dup-title')[0];
    assert.equal(title.textContent, '<img src=x onerror=alert(1)>');
    assert.equal(title.href, undefined);
    assert.equal(byClass(cards[0], 'dup-employer')[0].textContent, '<b>ООО</b>');
    assert.equal(byClass(cards[0], 'dup-tech')[0].textContent, '<script>alert(1)</script>');
    assert.deepEqual(byClass(root, 'dup-reason').map(node => node.textContent),
      ['<svg onload=alert(1)>']);
    for (const node of walk(root)) {
      assert.notEqual(node.href, 'javascript:alert(1)');
      assert.equal(node.tagName === 'IMG' || node.tagName === 'SVG' || node.tagName === 'SCRIPT', false);
    }
  });
});

describe('панель — разделение, возврат и открытие по vid', () => {
  it('отделяет карточку, отменяет действие и сохраняет доступ к группе по vid', async () => {
    const store = storage();
    const mod = await load(GROUPS, store);
    const root = panelRoot();
    await mod.renderDuplicates(root, signal(), VMAP);

    const secondGroup = () => byClass(root, 'dup-group')[1];
    byClass(secondGroup(), 'dup-detach')[2].dispatch('click');
    assert.deepEqual(cardIds(secondGroup()), ['201', '202']);
    assert.deepEqual(byClass(root, 'dup-undo-text').map(node => node.textContent),
      ['«PHP-разработчик» отделена от группы.']);
    assert.deepEqual(byClass(root, 'dup-detached-title').map(node => node.textContent),
      ['PHP-разработчик']);
    assert.equal(root.events.length, 1);

    byClass(root, 'dup-undo-btn')[0].dispatch('click');
    assert.deepEqual(cardIds(secondGroup()), ['201', '202', '203']);
    assert.equal(byClass(root, 'dup-undo-btn').length, 0);
    assert.deepEqual(JSON.parse(store.getItem(STORAGE_KEY)), {});
    assert.equal(root.events.length, 2);

    byClass(secondGroup(), 'dup-detach')[2].dispatch('click');
    const focused = panelRoot();
    await mod.renderDuplicates(focused, signal(), VMAP, '203');
    const focusedGroup = byClass(focused, 'dup-group')[1];
    assert.equal(focusedGroup.classList.contains('dup-group-focus'), true);
    assert.deepEqual(cardIds(focusedGroup), ['201', '202']);
    assert.deepEqual(byClass(focusedGroup, 'dup-detached-title').map(node => node.textContent),
      ['PHP-разработчик']);

    byClass(focusedGroup, 'dup-restore')[0].dispatch('click');
    assert.deepEqual(cardIds(byClass(focused, 'dup-group')[1]), ['201', '202', '203']);
    assert.equal(byClass(focused, 'dup-detached-item').length, 0);
    assert.equal(focused.events.length, 1);
  });

  it('подсвечивает группу по vid активной карточки и сообщает о неизвестном ID', async () => {
    const root = panelRoot();
    await renderDuplicates(root, signal(), VMAP, '202');
    const focused = byClass(root, 'dup-group').find(group => group.classList.contains('dup-group-focus'));
    assert.deepEqual(cardIds(focused), ['201', '202', '203']);

    const missing = panelRoot();
    await renderDuplicates(missing, signal(), VMAP, 'нет-такой');
    assert.equal(byClass(missing, 'insight-warning')[0].textContent,
      'Вакансия нет-такой не входит в группы дублей.');
  });

  it('пустой срез: сообщение без групп', async () => {
    const mod = await load([], storage());
    const root = panelRoot();
    await mod.renderDuplicates(root, signal(), VMAP);
    assert.equal(byClass(root, 'dup-group').length, 0);
    assert.equal(byClass(root, 'insight-note')[1].textContent, 'Похожих вакансий не нашлось.');
  });
});

describe('панель — поиск и страницы', () => {
  const groups = Array.from({ length: 12 }, (_, i) => ({
    ids: [`${i + 1}a`, `${i + 1}b`],
    reasons: [`Причина ${i + 1}`],
  }));
  const vmap = Object.fromEntries(groups.flatMap(group => group.ids.map(id => [id, {
    id, name: `Вакансия ${id}`, employer: 'Ромашка', source: 'hh',
    url: `https://hh.ru/vacancy/${id}`, techs: ['Python'], sal_from: null, sal_to: null,
  }])));

  it('делит группы на страницы и ищет по ID, названию и причине', async () => {
    const mod = await load(groups, storage());
    const root = panelRoot();
    await mod.renderDuplicates(root, signal(), vmap);

    assert.equal(byClass(root, 'dup-group').length, 10);
    assert.equal(byClass(root, 'dup-page')[0].textContent, 'Страница 1 из 2');
    assert.equal(byClass(root, 'dup-total')[0].textContent, 'Всего групп: 12');
    assert.equal(byClass(root, 'dup-prev')[0].disabled, true);
    assert.equal(byClass(root, 'dup-next')[0].disabled, false);

    byClass(root, 'dup-next')[0].dispatch('click');
    assert.equal(byClass(root, 'dup-group').length, 2);
    assert.equal(byClass(root, 'dup-page')[0].textContent, 'Страница 2 из 2');
    assert.equal(byClass(root, 'dup-prev')[0].disabled, false);
    assert.equal(byClass(root, 'dup-next')[0].disabled, true);
    assert.deepEqual(cardIds(byClass(root, 'dup-group')[1]), ['12a', '12b']);

    const input = walk(root).find(node => node.dataset?.field === 'duplicates-search');
    input.value = '12b';
    input.dispatch('input');
    assert.equal(byClass(root, 'dup-group').length, 1);
    assert.equal(byClass(root, 'dup-page')[0].textContent, 'Страница 1 из 1');
    assert.deepEqual(cardIds(byClass(root, 'dup-group')[0]), ['12a', '12b']);

    input.value = 'Причина 7';
    input.dispatch('input');
    assert.deepEqual(cardIds(byClass(root, 'dup-group')[0]), ['7a', '7b']);

    input.value = 'нет такого';
    input.dispatch('input');
    assert.equal(byClass(root, 'dup-group').length, 0);
    assert.equal(byClass(root, 'insight-note').at(-1).textContent, 'Ничего не найдено.');
  });

  it('открытие по vid перелистывает на страницу группы и сбрасывает поиск', async () => {
    const mod = await load(groups, storage());
    const root = panelRoot();
    await mod.renderDuplicates(root, signal(), vmap, '12b');

    assert.equal(byClass(root, 'dup-page')[0].textContent, 'Страница 2 из 2');
    assert.equal(byClass(root, 'dup-group').length, 2);
    const focused = byClass(root, 'dup-group').find(group => group.classList.contains('dup-group-focus'));
    assert.deepEqual(cardIds(focused), ['12a', '12b']);
    const input = walk(root).find(node => node.dataset?.field === 'duplicates-search');
    assert.equal(input.value, '');
  });
});

describe('синхронизация вкладок и живость решения', () => {
  it('применяет storage-событие соседней вкладки и шлёт duplicates-changed', async () => {
    const listeners = new Map();
    const window = {
      addEventListener(type, fn) {
        if (!listeners.has(type)) listeners.set(type, []);
        listeners.get(type).push(fn);
      },
    };
    const documentElement = {
      events: [],
      dispatchEvent(event) { this.events.push(event); },
    };
    const store = storage();
    const doc = fakeDocument(documentElement);
    const mod = await load(GROUPS, store, { window, document: doc });
    assert.deepEqual(mod.duplicateGroup('201').ids, ['201', '202', '203']);

    const onStorage = listeners.get('storage')[0];
    const first = mod.duplicateGroup('201');

    const writer = await load(GROUPS, store, { document: doc });
    writer.detachDuplicate('203');
    onStorage({ key: STORAGE_KEY, newValue: store.getItem(STORAGE_KEY) });

    assert.deepEqual(mod.duplicateGroup('201').ids, ['201', '202']);
    assert.equal(mod.duplicateGroup('203'), null);
    assert.notEqual(mod.duplicateGroup('201'), first);
    assert.deepEqual(documentElement.events.map(event => event.type), ['duplicates-changed']);

    onStorage({ key: 'чужой-ключ', newValue: null });
    assert.deepEqual(documentElement.events.map(event => event.type), ['duplicates-changed']);
    assert.deepEqual(mod.duplicateGroup('201').ids, ['201', '202']);

    mod.restoreDuplicate('203');
    assert.deepEqual(mod.duplicateGroup('201').ids, ['201', '202', '203']);
  });

  it('прерванный сигнал не меняет панель и решения', async () => {
    const store = storage();
    const mod = await load(GROUPS, store);
    const root = panelRoot();
    const controller = new AbortController();
    await mod.renderDuplicates(root, controller.signal, VMAP);
    const before = root.children.length;
    controller.abort();
    byClass(root, 'dup-detach')[0].dispatch('click');
    assert.equal(root.events.length, 0);
    assert.deepEqual(mod.duplicateGroup('101').ids, ['101', 'hirify_2']);
    assert.equal(root.children.length, before);
  });
});
