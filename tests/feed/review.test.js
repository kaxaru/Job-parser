/* Панель сверки спорных откликов (IDEA.6): безопасный DOM, ссылка только из
   проверенного id, событие review-resolved только после успешного POST. */
import assert from 'node:assert/strict';
import { beforeEach, describe, it } from 'node:test';

if (typeof globalThis.Event === 'undefined') {
  globalThis.Event = class Event {
    constructor(type, options = {}) {
      this.type = type;
      this.bubbles = Boolean(options.bubbles);
    }
  };
}

class FakeNode {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.className = '';
    this.textContent = '';
    this.title = '';
    this.disabled = false;
    this.type = '';
    this.target = '';
    this.rel = '';
    this.listeners = new Map();
    this.attrs = new Map();
    this.events = [];
  }

  appendChild(child) {
    child.parentNode = this;
    this.children.push(child);
    return child;
  }

  replaceChildren(...children) {
    this.children = [];
    for (const child of children) this.appendChild(child);
  }

  addEventListener(type, handler) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(handler);
  }

  dispatchEvent(event) {
    this.events.push(event);
    if (event.bubbles !== false && this.parentNode) this.parentNode.dispatchEvent(event);
    return true;
  }

  async click() {
    if (this.disabled) return;
    const results = [];
    for (const handler of this.listeners.get('click') || []) results.push(handler({ target: this }));
    await Promise.all(results);
  }

  get href() { return this.attrs.get('href') ?? ''; }
  set href(value) { this.attrs.set('href', String(value)); }
  getAttribute(name) { return this.attrs.get(name) ?? null; }
  setAttribute(name, value) { this.attrs.set(name, String(value)); }
}

globalThis.document = { createElement: tag => new FakeNode(tag) };

const { renderReview } = await import('../../src/feed/review.js');

const UNCONFIRMED_LABEL = 'Подтверждения от HH нет. Отклик мог уйти.';
const INTERRUPTED_LABEL = 'Клик подтверждён, локальная запись прервана — завершите сверку';
const RELEASE_NOTE = '«Отклика нет» освободит слот: автоматика сможет снова рассмотреть '
  + 'вакансию и отправить отклик позже. Сама сверка ничего не отправляет.';

function item(overrides = {}) {
  return {
    id: '123',
    account: 'main',
    profile: { code: 'main', label: 'основной' },
    name: '',
    employer: '',
    url: '',
    ts: '2026-12-16T12:00:00+00:00',
    reason: 'unconfirmed',
    reason_label: UNCONFIRMED_LABEL,
    has_receipt: false,
    can_release: true,
    reserved_today: true,
    ...overrides,
  };
}

function payload(items, extra = {}) {
  return {
    items,
    count: items.length,
    reserved_today: items.filter(x => x.reserved_today).length,
    errors: [],
    ...extra,
  };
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

function walk(node, out = []) {
  out.push(node);
  for (const child of node.children) walk(child, out);
  return out;
}

function allByTag(node, tag) {
  return walk(node).filter(n => n.tagName === tag.toUpperCase());
}

function textOf(node) {
  return (node.textContent || '') + node.children.map(textOf).join('');
}

function findButton(root, label) {
  return allByTag(root, 'button').find(b => textOf(b) === label);
}

function makeRoot() {
  const wrapper = new FakeNode('div');
  const root = new FakeNode('div');
  wrapper.appendChild(root);
  return { wrapper, root };
}

const signal = () => new AbortController().signal;

beforeEach(() => {
  globalThis.fetch = async () => { throw new Error('fetch not stubbed'); };
  delete globalThis.confirm;
});

describe('renderReview — список спорных откликов', () => {
  it('показывает профиль, вакансию из V_MAP, время, причину и обе кнопки', async () => {
    const { root } = makeRoot();
    const sig = signal();
    const calls = stubFetch([jsonResponse(200, payload([item()]))]);
    const vmap = { 123: { name: 'Python-разработчик', employer: 'ООО Ромашка' } };

    await renderReview(root, sig, vmap);

    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, 'api/review');
    assert.equal(calls[0].options.cache, 'no-store');
    assert.equal(calls[0].options.signal, sig);
    assert.equal(textOf(allByTag(root, 'h3')[0]), 'Сверка спорных откликов');
    const strongs = allByTag(root, 'strong').map(textOf);
    assert.deepEqual(strongs, ['1', '1']);
    const link = allByTag(root, 'a')[0];
    assert.equal(link.href, 'https://hh.ru/vacancy/123');
    assert.equal(link.textContent, 'Python-разработчик');
    assert.equal(link.target, '_blank');
    assert.equal(link.rel, 'noopener noreferrer');
    const spans = allByTag(root, 'span');
    assert.equal(spans.some(s => s.textContent === 'основной (main)'), true);
    assert.equal(walk(root).some(n => n.textContent === 'ООО Ромашка'), true);
    assert.equal(spans.find(s => s.textContent === UNCONFIRMED_LABEL).className, 'insight-warning');
    const timeSpan = spans.find(s => s.title === '2026-12-16T12:00:00+00:00');
    assert.equal(typeof timeSpan.textContent, 'string');
    assert.notEqual(timeSpan.textContent, '');
    assert.equal(walk(root).some(n => n.textContent === 'Слот дня зарезервирован'), true);
    assert.equal(walk(root).some(n => n.textContent === RELEASE_NOTE), true);
    assert.deepEqual(allByTag(root, 'button').map(textOf), ['Отклик есть', 'Отклика нет']);
  });

  it('имя и работодатель с сервера важнее V_MAP', async () => {
    const { root } = makeRoot();
    stubFetch([jsonResponse(200, payload([item({ name: 'Сервер', employer: 'Сервер-раб' })]))]);
    const vmap = { 123: { name: 'Кеш', employer: 'Кеш-раб' } };

    await renderReview(root, signal(), vmap);

    assert.equal(allByTag(root, 'a')[0].textContent, 'Сервер');
    assert.equal(walk(root).some(n => n.textContent === 'Сервер-раб'), true);
  });

  it('безопасный DOM: чужое имя остаётся текстом, а не разметкой', async () => {
    const { root } = makeRoot();
    stubFetch([jsonResponse(200, payload([item()]))]);
    const vmap = { 123: { name: '<b>X</b>', employer: 'A&B' } };

    await renderReview(root, signal(), vmap);

    const link = allByTag(root, 'a')[0];
    assert.equal(link.textContent, '<b>X</b>');
    assert.equal(link.children.length, 0);
    assert.equal(allByTag(root, 'b').length, 0);
    assert.equal(walk(root).some(n => n.textContent === 'A&B'), true);
  });

  it('ссылку строит только из проверенного числового id', async () => {
    const { root } = makeRoot();
    stubFetch([jsonResponse(200, payload([item({ id: '12/evil?x=1', name: '<img>' })]))]);

    await renderReview(root, signal(), {});

    assert.equal(allByTag(root, 'a').length, 0);
    assert.equal(allByTag(root, 'span').some(s => s.textContent === '<img>'), true);
    assert.deepEqual(allByTag(root, 'button').map(textOf), ['Отклик есть', 'Отклика нет']);
  });

  it('скрывает «отклика нет» для подтверждённой квитанции', async () => {
    const { root } = makeRoot();
    const confirmed = item({
      has_receipt: true, can_release: false, reason: 'interrupted_commit',
      reason_label: INTERRUPTED_LABEL, reserved_today: false,
    });
    stubFetch([jsonResponse(200, payload([confirmed]))]);

    await renderReview(root, signal(), {});

    assert.deepEqual(allByTag(root, 'button').map(textOf), ['Отклик есть']);
    assert.equal(allByTag(root, 'span').some(s => s.textContent === INTERRUPTED_LABEL), true);
    assert.equal(allByTag(root, 'strong').map(textOf).join(','), '1,0');
  });

  it('пустая очередь и ошибка чтения одного профиля показываются текстом', async () => {
    const { root } = makeRoot();
    stubFetch([jsonResponse(200, payload([], {
      errors: [{ account: 'acc2', error: 'резерв не читается' }],
    }))]);

    await renderReview(root, signal(), {});

    const texts = walk(root).map(n => n.textContent);
    assert.equal(texts.includes('Спорных откликов нет.'), false);
    assert.equal(texts.includes('Часть состояния не прочитана — Профиль acc2: резерв не читается'), true);
  });
});

describe('renderReview — резолюция', () => {
  it('успешное подтверждение шлёт JSON, review-resolved и перезагружает список', async () => {
    const { root, wrapper } = makeRoot();
    const sig = signal();
    const calls = stubFetch([
      jsonResponse(200, payload([item({ id: '77' })])),
      jsonResponse(200, { ok: true, account: 'main', id: '77', action: 'applied',
                          changed: true, already_applied: false }),
      jsonResponse(200, payload([])),
    ]);

    await renderReview(root, sig, {});
    const button = findButton(root, 'Отклик есть');
    const clicking = button.click();
    assert.equal(button.disabled, true);
    await clicking;

    assert.equal(calls.length, 3);
    assert.equal(calls[0].url, 'api/review');
    assert.equal(calls[1].url, 'api/review');
    assert.equal(calls[1].options.method, 'POST');
    assert.equal(calls[1].options.headers['Content-Type'], 'application/json');
    assert.equal(calls[1].options.body, '{"id":"77","account":"main","action":"applied",'
      + '"ts":"2026-12-16T12:00:00+00:00"}');
    assert.equal(calls[1].options.signal, sig);
    assert.equal(calls[2].options.method, undefined);
    const resolved = wrapper.events.filter(e => e.type === 'review-resolved');
    assert.equal(resolved.length, 1);
    assert.equal(resolved[0].bubbles, true);
    assert.equal(allByTag(root, 'button').length, 0);
    assert.equal(walk(root).some(n => n.textContent === 'Спорных откликов нет.'), true);
  });

  it('успешный отказ снимает резерв после подтверждения и тоже шлёт событие', async () => {
    const { root, wrapper } = makeRoot();
    const confirmations = [];
    globalThis.confirm = message => { confirmations.push(message); return true; };
    const calls = stubFetch([
      jsonResponse(200, payload([item({ id: '88' })])),
      jsonResponse(200, { ok: true, account: 'main', id: '88', action: 'not_applied',
                          changed: true, already_applied: false }),
      jsonResponse(200, payload([])),
    ]);

    await renderReview(root, signal(), {});
    await findButton(root, 'Отклика нет').click();

    assert.equal(confirmations.length, 1);
    assert.equal(confirmations[0].includes('Автоматика снова сможет рассмотреть'), true);
    assert.equal(calls[1].options.body, '{"id":"88","account":"main","action":"not_applied",'
      + '"ts":"2026-12-16T12:00:00+00:00"}');
    assert.equal(wrapper.events.filter(e => e.type === 'review-resolved').length, 1);
  });

  it('отказ пользователя в подтверждении не отправляет not_applied', async () => {
    const { root, wrapper } = makeRoot();
    globalThis.confirm = () => false;
    const calls = stubFetch([jsonResponse(200, payload([item({ id: '88' })]))]);

    await renderReview(root, signal(), {});
    const button = findButton(root, 'Отклика нет');
    await button.click();

    assert.equal(calls.length, 1);
    assert.equal(wrapper.events.length, 0);
    assert.equal(button.disabled, false);
  });

  it('отказ сервера не шлёт событие, показывает причину и возвращает кнопку', async () => {
    const { root, wrapper } = makeRoot();
    const calls = stubFetch([
      jsonResponse(200, payload([item({ id: '77' })])),
      jsonResponse(409, { ok: false, error: 'locked',
                          message: 'Профиль занят другим прогоном — повторите позже' }),
    ]);

    await renderReview(root, signal(), {});
    const button = findButton(root, 'Отклик есть');
    await button.click();

    assert.equal(calls.length, 2);
    assert.equal(wrapper.events.length, 0);
    assert.equal(button.disabled, false);
    const message = walk(root).find(n => n.className.includes('review-message'));
    assert.equal(message.textContent, 'Не удалось: Профиль занят другим прогоном — повторите позже');
    assert.equal(findButton(root, 'Отклик есть') !== undefined, true);
  });

  it('сигнал AbortSignal отменён — POST не уходит', async () => {
    const { root, wrapper } = makeRoot();
    const controller = new AbortController();
    const calls = stubFetch([jsonResponse(200, payload([item({ id: '77' })]))]);

    await renderReview(root, controller.signal, {});
    controller.abort();
    await findButton(root, 'Отклик есть').click();

    assert.equal(calls.length, 1);
    assert.equal(wrapper.events.length, 0);
  });

  it('ошибка загрузки списка пробрасывается Error с HTTP-статусом', async () => {
    const { root } = makeRoot();
    stubFetch([jsonResponse(503, { error: 'down', message: 'сервер недоступен' })]);

    await assert.rejects(renderReview(root, signal(), {}),
      /review: HTTP 503 — сервер недоступен/);
    assert.equal(root.children.length, 0);
  });
});
