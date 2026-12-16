/* Wiring `main.js` для фасетов, зависящих от портала (P2.20, P2.26, P3.1):
   - `syncRestoredSelects` берёт ОБЕ группы из `SELECT_GROUPS` (стор получает и портал,
     и формат после reload, хотя change-события не было);
   - страна/город после reload сверяются со стором: браузерное `checked`/значение поля
     не оставляет зажжённых пилюль при подписи «все»;
   - смена `source` снимает выбранные страну и город, которых у нового портала нет,
     пересобирает datalist и подпись фасета.

   Заглушка DOM ставится ДО динамического import: `main.js` — бутстрап и на импорте
   обходит реальную разметку. */
import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { installFeedDom } from './helpers/feed-dom.js';

const vacancy = (id, source, city, countries) => ({
  id, name: `Вакансия ${id}`, employer: 'ООО Тест', city,
  url: `https://hh.ru/vacancy/${id}`, techs: [], role: 'Backend', exp_id: '',
  remote_any: false, source, countries, status: null,
  needs_form: false, form_dead: false, chat: null, applied: null,
});

/* Браузер восстановил форму до выполнения бандла: выбран hh, формат «day», отмечены
   страны, набран город. Стор при этом стартует с дефолтами — расхождение и чиним. */
const dom = installFeedDom({
  vacancies: [
    vacancy('hh1', 'hh', 'Берлин', []),
    vacancy('tal1', 'talanto', 'Берлин', ['Германия']),
    vacancy('hf1', 'hirify', 'Варшава', ['Польша']),
  ],
  restored: { source: 'hh', schedule: 'day', countries: ['Германия', ''], city: 'Берлин' },
});
await import('../../src/feed/main.js');
await new Promise(resolve => setTimeout(resolve, 10));   /* тик восстановления селектов */

const box = value => dom.countryBoxes.find(cb => cb.value === value);
const cityOptions = () => dom.cityList.children.map(option => option.value);

describe('восстановление формы после reload и фасеты портала', () => {
  it('восстановленные селекты доезжают до стора через SELECT_GROUPS', () => {
    /* Счётчик активных групп: портал hh + формат day = 2. Если хоть одна группа выпала
       из таблицы, значение будет меньше. */
    assert.equal(dom.element('filters-count').textContent, '2');
    assert.equal(dom.element('filters-count').hidden, false);
  });

  it('страна и город сверяются со стором: пилюли не зажжены при подписи «все»', () => {
    assert.equal(box('Германия').checked, false, 'браузерное checked снято');
    assert.equal(box('').checked, false);
    assert.equal(dom.countrySummary.textContent, 'все');
    assert.equal(dom.countrySummary.classList.contains('active'), false);
    assert.equal(dom.element('country-group').hidden, true, 'у hh стран нет — группа скрыта');
    assert.equal(dom.cityInput.value, '', 'восстановленный город не участвует в фильтре');
    assert.deepEqual(cityOptions(), ['Берлин'], 'datalist собран по восстановленному порталу');
  });

  it('смена портала пересобирает фасет, снимает чужое и обновляет подпись', async () => {
    dom.sourceSel.value = 'all';
    dom.sourceSel.dispatch('change');
    assert.equal(dom.element('country-group').hidden, false);
    assert.equal(box('Германия').hidden, false);
    assert.deepEqual(cityOptions(), ['Берлин', 'Варшава']);

    box('Германия').checked = true;
    box('Германия').dispatch('change');
    assert.equal(dom.countrySummary.textContent, 'Германия');
    assert.equal(dom.countrySummary.classList.contains('active'), true);

    /* Браузер/другой код разошёлся со стором — pageshow возвращает DOM к источнику правды. */
    box('Германия').checked = false;
    dom.fireWindow('pageshow');
    assert.equal(box('Германия').checked, true);
    assert.equal(dom.countrySummary.textContent, 'Германия');

    dom.cityInput.value = 'Берлин';
    dom.cityInput.dispatch('input');
    await new Promise(resolve => setTimeout(resolve, 200));   /* дебаунс ввода города */

    /* R2-P2.2: источник, недоступная страна и точный город меняются ОДНИМ обновлением.
       Счётчик перерисовывается только View.render — по числу его записей видно, что
       промежуточных рендеров (сначала новый портал со старым городом/страной) нет. */
    const writes = dom.counterWrites;
    dom.sourceSel.value = 'hirify';
    dom.sourceSel.dispatch('change');
    assert.equal(dom.counterWrites, writes + 1, 'ровно один ре-рендер на смену портала');

    assert.equal(box('Германия').checked, false, 'страны нет у нового портала — снята');
    assert.equal(box('Германия').hidden, true);
    assert.equal(dom.countrySummary.textContent, 'все');
    assert.equal(dom.countrySummary.classList.contains('active'), false);
    assert.equal(dom.cityInput.value, '', 'точный город чужого портала снят');
    assert.deepEqual(cityOptions(), ['Варшава']);
    /* 2 группы: портал hirify + восстановленный формат day (его тест не сбрасывал). */
    assert.equal(dom.element('filters-count').textContent, '2');
    assert.equal(dom.counterText, 'Показано 1 из 3', 'счётчик увидел итоговое состояние сразу');
  });
});
