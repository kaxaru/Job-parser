/* Wiring `main.js::setStatus`: под «Скрыть откликнутые» ручная метка обязана перерисовать
   список (карточка исчезает, счётчик совпадает), а с выключенным фильтром остаётся быстрый
   путь без полного ре-рендера (P2.4).

   Бутстрап импортируется один раз на файл: `main.js` — точка сборки с синглтоном Store.
   Node гоняет файлы тестов в отдельных процессах, поэтому заглушка DOM ставится ДО
   динамического import. */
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
  vacancies: [vacancy('a'), vacancy('b')],
  savedMarks: {},
});
await import('../../src/feed/main.js');
await new Promise(resolve => setTimeout(resolve, 10));   /* восстановление селектов тиком 0 */

/* Карточка и кнопка статуса для события клика по делегированному обработчику `#cards`. */
const statusClick = (id, act = 'applied') => {
  const card = {
    dataset: { id },
    classList: { add() {}, remove() {}, toggle() {} },
    querySelectorAll: () => [],
  };
  const btn = {
    dataset: { act },
    closest(selector) {
      if (selector === '.status-btn') return this;
      if (selector === '.card') return card;
      return null;
    },
  };
  return { target: btn };
};

describe('setStatus и «Скрыть откликнутые» (P2.4)', () => {
  it('с выключенным фильтром метка не рендерит список — карточка и счётчик на месте', () => {
    assert.equal(dom.counterText, 'Показано 2 из 2');
    const writes = dom.counterWrites;

    dom.cards.dispatch('click', statusClick('a'));

    assert.equal(dom.counterWrites, writes, 'полного ре-рендера быть не должно');
    assert.equal(dom.counterText, 'Показано 2 из 2');
    assert.match(dom.cards.innerHTML, /data-id="a"/, 'карточка не исчезает без фильтра');
  });

  it('с включённым фильтром метка applied убирает карточку и пересчитывает счётчик', () => {
    dom.element('hide-applied-toggle').dispatch('click');
    assert.equal(dom.counterText, 'Показано 1 из 2', 'метка «a» скрывается включённым фильтром');
    assert.doesNotMatch(dom.cards.innerHTML, /data-id="a"/);

    const writes = dom.counterWrites;
    dom.cards.dispatch('click', statusClick('b'));

    assert.equal(dom.counterWrites, writes + 1, 'ровно один ре-рендер, без двойного');
    assert.equal(dom.counterText, 'Показано 0 из 2', 'счётчик совпал с выдачей');
    assert.doesNotMatch(dom.cards.innerHTML, /data-id="b"/, 'карточка исчезла');

    /* Снятие метки возвращает карточку тем же уведомляемым путём. */
    dom.cards.dispatch('click', statusClick('b'));
    assert.equal(dom.counterText, 'Показано 1 из 2');
    assert.match(dom.cards.innerHTML, /data-id="b"/, 'карточка вернулась');
  });
});
