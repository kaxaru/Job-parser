/* Мини-заглушка DOM для импорта реального бутстрапа `src/feed/main.js` в node:test.
   Это не эмулятор браузера: узлы создаются по требованию, а `querySelectorAll` раздаёт
   заранее собранные наборы по селектору. Задача — дать настоящим обработчикам
   `addEventListener`/`change`/`click` и наблюдать DOM, который они меняют, вместо
   проверки текста шаблона. */

class FakeClassList {
  constructor() { this._set = new Set(); }
  add(...names) { names.forEach(n => this._set.add(n)); }
  remove(...names) { names.forEach(n => this._set.delete(n)); }
  contains(name) { return this._set.has(name); }
  toggle(name, force) {
    const on = force === undefined ? !this._set.has(name) : !!force;
    if (on) this._set.add(name); else this._set.delete(name);
    return on;
  }
}

export class FakeEl {
  constructor(tag = 'div', id = '') {
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.children = [];
    this.listeners = new Map();
    this.style = {};
    this.dataset = {};
    this.classList = new FakeClassList();
    this.attrs = new Map();
    this.textContent = '';
    this.title = '';
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.max = 0;
    this.parentElement = null;
    this.nextElementSibling = null;
    this.isConnected = true;
    this.activeElement = null;
    this._value = '';
    this._html = '';
  }

  get value() { return this._value; }
  set value(v) { this._value = String(v); }

  get innerHTML() { return this._html; }
  set innerHTML(v) { this._html = String(v); }

  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }

  removeEventListener(type, fn) {
    const list = this.listeners.get(type) || [];
    const i = list.indexOf(fn);
    if (i >= 0) list.splice(i, 1);
  }

  dispatch(type, event = {}) {
    for (const fn of this.listeners.get(type) || []) fn({ type, ...event });
  }

  setAttribute(name, value) { this.attrs.set(name, String(value)); if (name === 'value') this.value = value; }
  getAttribute(name) { return this.attrs.has(name) ? this.attrs.get(name) : null; }

  appendChild(node) { this.children.push(node); node.parentElement = this; return node; }
  replaceChildren(...nodes) {
    this.children = [];
    this._html = '';
    nodes.forEach(n => this.appendChild(n));
  }

  insertAdjacentHTML(_where, html) { this._html += String(html); }
  after() {}
  focus() {}
  getBoundingClientRect() { return { left: 0, top: 0, width: 0, height: 0 }; }

  querySelector() { return null; }
  querySelectorAll() { return []; }
  closest() { return null; }
}

/** Установить заглушки глобального DOM/окружения и вернуть управляемые узлы.
    `restored` имитирует состояние формы, которое браузер восстанавливает после reload:
    `{ source, schedule, countries, city }` (значения селектов/чекбоксов/поля). */
export function installFeedDom({
  vacancies = [], salMax = 300000, restored = {}, savedMarks = {}, storage = {},
} = {}) {
  const byId = new Map();
  const element = id => {
    let el = byId.get(id);
    if (!el) { el = new FakeEl('div', id); byId.set(id, el); }
    return el;
  };

  /* Селекты: браузер мог восстановить значение до выполнения скрипта. */
  const sourceSel = element('source-sel');
  sourceSel.value = restored.source ?? 'all';
  const schedSel = element('sched-sel');
  schedSel.value = restored.schedule ?? 'all';

  /* Страны: чекбокс + ярлык-сосед (chip_grid), как в разметке feed.html.j2. */
  const countryDefs = [['Германия', 'Германия'], ['Польша', 'Польша'], ['', 'Не указано']];
  const restoredCountries = new Set(restored.countries || []);
  const countryBoxes = countryDefs.map(([value, text]) => {
    const cb = new FakeEl('input');
    cb.value = value;
    cb.checked = restoredCountries.has(value);
    const label = new FakeEl('label');
    label.classList.add('lang-label');
    label.textContent = text;
    cb.nextElementSibling = label;
    return cb;
  });
  const countrySummary = element('country-summary');
  countrySummary.textContent = 'все';

  /* Валюты показа: выбран рубль (дефолт разметки). */
  const curBoxes = [['RUB', '₽'], ['USD', '$']].map(([value, text]) => {
    const cb = new FakeEl('input');
    cb.value = value;
    cb.checked = value === 'RUB';
    const parent = new FakeEl('span');
    parent.textContent = text;
    cb.parentElement = parent;
    return cb;
  });

  /* Счётчик перерисовывается ТОЛЬКО из View.render: по числу присваиваний видно,
     случился ли полный ре-рендер (быстрый путь тоггла метки его не делает). */
  const counter = element('counter');
  let counterText = '';
  let counterWrites = 0;
  Object.defineProperty(counter, 'textContent', {
    configurable: true,
    get: () => counterText,
    set: v => { counterText = String(v); counterWrites += 1; },
  });

  const cards = element('cards');
  const cityInput = element('city-inp');
  cityInput.value = restored.city ?? '';
  const cityList = element('city-list');

  /* Подборки фильтров (IDEA.1) и «новые с прошлого визита» (IDEA.2): разметка каркаса,
     которую bootstrap находит при импорте. `new-group` в шаблоне hidden, пока новых нет. */
  const presetSel = element('preset-sel');
  presetSel.value = '';
  const presetName = element('preset-name');
  const presetSave = element('preset-save');
  const presetDelete = element('preset-delete');
  const presetStatus = element('preset-status');
  const newGroup = element('new-group');
  newGroup.hidden = true;
  const newToggle = element('new-toggle');
  element('new-count').textContent = '0';
  element('offline-note').hidden = true;
  element('search-input');       /* поле поиска живёт в разметке липкой полосы */
  element('filters-toggle');
  element('filter-bar');

  /* Значения ползунка зарплаты: из них считается «фильтр включён». */
  element('sal-min').value = '0';
  element('sal-max').value = String(salMax);
  element('sal-min-val').textContent = '0';
  element('sal-max-val').textContent = String(salMax);

  const qsa = new Map();
  qsa.set('.country-cb', countryBoxes);
  qsa.set('.cur-cb', curBoxes);
  qsa.set('.lang-cb:not(.exp-cb):not(.emp-cb)', []);
  qsa.set('.exp-cb', []);
  qsa.set('.emp-cb', []);
  qsa.set('.role-cb', []);
  qsa.set('.lang-cb, .role-cb, .country-cb', countryBoxes);
  qsa.set('[data-sort]', []);
  qsa.set('[data-status]', []);
  qsa.set('input[data-acc]', []);
  qsa.set('[data-preset]', []);
  qsa.set('.sched-btn', []);

  const winListeners = new Map();
  const window = {
    innerWidth: 1600,
    innerHeight: 900,
    addEventListener(type, fn) {
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push(fn);
    },
    matchMedia: () => ({ matches: false }),
  };

  const document = {
    getElementById: element,
    querySelector: () => null,
    querySelectorAll: selector => [...(qsa.get(selector) || [])],
    createElement: tag => new FakeEl(tag),
    addEventListener() {},
    documentElement: new FakeEl('html'),
    body: new FakeEl('body'),
    head: new FakeEl('head'),
    activeElement: null,
  };

  const storageMap = new Map(Object.entries(storage));
  const localStorage = {
    getItem: k => (storageMap.has(k) ? storageMap.get(k) : null),
    setItem: (k, v) => storageMap.set(k, String(v)),
    removeItem: k => storageMap.delete(k),
  };

  class IntersectionObserverStub {
    constructor(cb) { this.cb = cb; }
    observe() {}
    unobserve() {}
    disconnect() {}
  }

  const intervals = [];
  globalThis.document = document;
  globalThis.window = window;
  globalThis.localStorage = localStorage;
  globalThis.getComputedStyle = () => ({ getPropertyValue: () => '#1a1d27' });
  globalThis.IntersectionObserver = IntersectionObserverStub;
  globalThis.fetch = () => Promise.reject(new Error('offline в тесте'));
  globalThis.setInterval = (fn, ms) => { intervals.push({ fn, ms }); return 0; };
  globalThis.VACANCIES = vacancies;
  globalThis.SAL_MAX = salMax;
  globalThis.SAVED_MARKS = savedMarks;

  return {
    element,
    cards,
    counter,
    sourceSel,
    schedSel,
    countryBoxes,
    countrySummary,
    cityInput,
    cityList,
    presetSel,
    presetName,
    presetSave,
    presetDelete,
    presetStatus,
    newGroup,
    newToggle,
    storage: storageMap,
    get counterWrites() { return counterWrites; },
    get counterText() { return counterText; },
    fireWindow(type) {
      for (const fn of winListeners.get(type) || []) fn({ type });
    },
    intervals,
  };
}
