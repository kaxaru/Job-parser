/* IDEA.1: сохранённые наборы фильтров. Проверяется реальный бутстрап `main.js` на DOM-заглушке:
   сохранение именованной подборки, восстановление её после «перезапуска» (значения из
   localStorage), обновление по тому же имени и удаление без потери соседних подборок. */
import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { installFeedDom } from './helpers/feed-dom.js';

const vacancy = (id, over = {}) => ({
  id, name: `Python ${id}`, employer: 'ООО Тест', city: 'Берлин',
  url: `https://hh.ru/vacancy/${id}`, techs: ['Python'], role: 'Backend', exp_id: '',
  remote_any: false, source: 'hh', countries: ['Германия'], status: null,
  needs_form: false, form_dead: false, chat: null, applied: null, ...over,
});

const dom = installFeedDom({
  vacancies: [vacancy('a'), vacancy('b', { source: 'hirify', city: 'Варшава',
                                          countries: ['Польша'], techs: ['SQL'] })],
});
await import('../../src/feed/main.js');
await new Promise(resolve => setTimeout(resolve, 10));

const country = value => dom.countryBoxes.find(cb => cb.value === value);
const presetsInStorage = () => JSON.parse(dom.storage.get('feed.presets.v1') || '[]');
const waitFilterDebounce = () => new Promise(resolve => setTimeout(resolve, 200));

async function setPythonFilters() {
  country('Германия').checked = true;
  country('Германия').dispatch('change');
  dom.cityInput.value = 'Берлин';
  dom.cityInput.dispatch('input');
  await waitFilterDebounce();
  dom.element('search-input').value = 'python';
  dom.element('search-input').dispatch('input');
  await waitFilterDebounce();
}

describe('сохранённые наборы фильтров (IDEA.1)', () => {
  it('сохраняет подборку с именем и восстанавливает её после сброса', async () => {
    await setPythonFilters();
    dom.presetName.value = 'Python';
    dom.presetSave.dispatch('click');

    const saved = presetsInStorage();
    assert.equal(saved.length, 1);
    assert.equal(saved[0].name, 'Python');
    assert.deepEqual(saved[0].filters.countries, ['Германия']);
    assert.equal(saved[0].filters.city, 'Берлин');
    assert.deepEqual(saved[0].filters.search, ['python']);
    assert.equal(dom.presetStatus.textContent, '«Python» сохранена');

    globalThis.window.resetFilters();
    assert.equal(country('Германия').checked, false);
    assert.equal(dom.cityInput.value, '');

    dom.presetSel.value = 'Python';
    dom.presetSel.dispatch('change');

    assert.equal(dom.sourceSel.value, 'all');
    assert.equal(country('Германия').checked, true);
    assert.equal(dom.countrySummary.textContent, 'Германия');
    assert.equal(dom.cityInput.value, 'Берлин');
    assert.equal(dom.element('search-input').value, 'python');
    assert.equal(dom.presetStatus.textContent, 'Применена подборка «Python»');
  });

  it('вторая подборка не затирает первую; удаление трогает только выбранную', () => {
    globalThis.window.resetFilters();
    dom.presetName.value = 'Все';
    dom.presetSave.dispatch('click');

    assert.deepEqual(presetsInStorage().map(p => p.name), ['Python', 'Все']);
    assert.equal(dom.presetSel.children.length, 3, 'placeholder + две подборки');

    dom.presetSel.value = 'Python';
    dom.presetDelete.dispatch('click');

    assert.deepEqual(presetsInStorage().map(p => p.name), ['Все']);
    assert.equal(dom.presetSel.children.length, 2, 'placeholder + оставшаяся подборка');
    assert.equal(dom.presetStatus.textContent,
      '«Python» удалена; остальные подборки сохранены');
  });

  it('сохранение под тем же именем обновляет ровно одну подборку', () => {
    dom.element('sal-min').value = '100000';
    dom.element('sal-min').dispatch('input');
    dom.presetName.value = 'Все';
    dom.presetSave.dispatch('click');

    const saved = presetsInStorage();
    assert.deepEqual(saved.map(p => p.name), ['Все']);
    assert.equal(saved[0].filters.minSal, 100_000);
    assert.equal(dom.presetStatus.textContent, '«Все» обновлена');
  });
  it('при отказе хранилища не сообщает об успехе и не добавляет подборку', () => {
    const write = localStorage.setItem;
    try {
      localStorage.setItem = () => { throw new Error('quota'); };
      dom.presetName.value = 'Проба';
      dom.presetSave.dispatch('click');
      assert.equal(dom.presetStatus.textContent, 'Не удалось сохранить изменения в браузере');
      assert.deepEqual(presetsInStorage().map(p => p.name), ['Все']);
      assert.equal(dom.presetSel.children.length, 2);
    } finally { localStorage.setItem = write; }
  });
});
