/* IDEA.2: «новые с прошлого визита». Снимок id прошлого визита — localStorage; запись,
   которая уже была в снимке (в том числе перенесённая из кеша), новой не считается. */
import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { installFeedDom } from './helpers/feed-dom.js';

const vacancy = id => ({
  id, name: `Вакансия ${id}`, employer: 'ООО Тест', city: 'Москва',
  url: `https://hh.ru/vacancy/${id}`, techs: [], role: 'Backend', exp_id: '',
  remote_any: false, source: 'hh', countries: [], status: null,
  needs_form: false, form_dead: false, chat: null, applied: null,
});

const dom = installFeedDom({
  vacancies: [vacancy('old'), vacancy('carried'), vacancy('fresh')],
  storage: { 'feed.seen.v1': JSON.stringify(['old', 'carried']) },
});
await import('../../src/feed/main.js');
await new Promise(resolve => setTimeout(resolve, 10));

describe('новые с прошлого визита (IDEA.2)', () => {
  it('новая — только запись, которой не было в прошлом снимке', () => {
    assert.equal(dom.newGroup.hidden, false);
    assert.equal(dom.element('new-count').textContent, '1');
    assert.match(dom.cards.innerHTML, /data-id="fresh"/);
    assert.match(dom.cards.innerHTML, /🆕 новое/);
    assert.equal((dom.cards.innerHTML.match(/🆕 новое/g) || []).length, 1,
      'бейдж только у новой карточки');
  });

  it('фильтр оставляет только новые и считает выдачу', () => {
    dom.newToggle.dispatch('click');
    assert.equal(dom.counterText, 'Показано 1 из 3');
    assert.match(dom.cards.innerHTML, /data-id="fresh"/);
    assert.doesNotMatch(dom.cards.innerHTML, /data-id="old"/);
    assert.doesNotMatch(dom.cards.innerHTML, /data-id="carried"/, 'перенос из кеша не новый');
  });

  it('снимок текущего визита сохранён для следующего запуска', () => {
    assert.deepEqual(
      JSON.parse(dom.storage.get('feed.seen.v1')).sort(),
      ['carried', 'fresh', 'old']);
  });
});
