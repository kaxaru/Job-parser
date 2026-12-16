/* IDEA.10: пробелы в навыках. Проверяем:
   - критерий «доступна» = жёсткий фильтр профиля (удалёнка + ядро), «станет доступна» =
     та же вакансия без ядра, но с навыком-кандидатом;
   - «Не-IT» и карточки без роли не направления;
   - направление с нулевым пробелом в селектор не попадает;
   - вакансия учитывается один раз на навык (дубль в techs не удваивает) и один раз в union;
   - строки пересекаются, поэтому сумма count больше union — это закреплено литералом;
   - лимит показываемых навыков и признак «показаны первые N из M»;
   - профиль не меняется, сеть не используется;
   - рендер: селектор направлений, таблица, смена направления на месте, безопасный текст. */
import assert from 'node:assert/strict';
import { afterEach, describe, it } from 'node:test';

const PROFILE = ['Python', 'FastAPI'];

const card = (id, role, techs, over = {}) => ({
  id, role, techs, remote_any: true, ...over,
});
const slice = (...cards) => Object.fromEntries(cards.map(v => [v.id, v]));

const { SKILL_ROWS, skillDirections, skillGaps, renderSkills } = await import('../../src/feed/skills.js');

describe('skillDirections — направления с недоступными вакансиями', () => {
  it('оставляет IT-направления с пробелом и сортирует по числу доступных вакансий', () => {
    const data = slice(
      card('b1', 'Backend', ['Java']),
      card('b2', 'Backend', ['Python']),
      card('b3', 'Backend', ['Java'], { remote_any: false }),
      card('d1', 'Data Eng', ['Airflow']),
      card('d2', 'Data Eng', ['Python']),
      card('d3', 'Data Eng', ['FastAPI']),
      card('f1', 'Frontend', ['Python']),
      card('n1', 'Не-IT', ['Excel']),
      card('x1', '', ['Java']),
    );
    assert.deepEqual(skillDirections(data, { core: PROFILE, requireRemote: true }), [
      { role: 'Data Eng', total: 3, available: 2, gap: 1 },
      { role: 'Backend', total: 3, available: 1, gap: 1 },
    ]);
  });

  it('направление без пробела в список не попадает', () => {
    const data = slice(card('b1', 'Backend', ['Python']));
    assert.deepEqual(skillDirections(data, { core: PROFILE, requireRemote: true }), []);
  });

  it('карточка без роли не считается направлением', () => {
    const data = slice(card('x1', '', ['Java']));
    assert.deepEqual(skillDirections(data, { core: PROFILE, requireRemote: true }), []);
  });

  it('без требования удалёнки офисная вакансия входит в пробел', () => {
    const data = slice(card('b1', 'Backend', ['Java'], { remote_any: false }));
    assert.deepEqual(skillDirections(data, { core: PROFILE, requireRemote: false }), [
      { role: 'Backend', total: 1, available: 0, gap: 1 },
    ]);
  });
});

describe('skillGaps — дополнительные вакансии по навыкам', () => {
  const DATA = slice(
    card('v1', 'Backend', ['Java', 'Java', 'AWS']),
    card('v2', 'Backend', ['Java', 'Kafka']),
    card('v3', 'Backend', ['Java'], { remote_any: false }),
    card('v4', 'Backend', ['Python', 'AWS']),
    card('v5', 'Data Eng', ['Java']),
  );

  it('учитывает технологии разных порталов, не складывая копии одной вакансии', () => {
    const _duplicate = { ids: ['1', 'habr_2'] };
    const data = slice(card('1', 'Backend', ['Rust'], { _duplicate }),
      card('habr_2', 'Backend', ['Rust', 'Tokio'], { _duplicate }));
    const model = skillGaps(data, { role: 'Backend', core: PROFILE });
    assert.deepEqual(model.skills, [{ skill: 'Rust', count: 1 }, { skill: 'Tokio', count: 1 }]);
    assert.equal(model.union, 1);
    assert.deepEqual(skillDirections(data, { core: ['Tokio'] }), []);
  });

  it('офисная копия не добавляет навыки в модель удалённых вакансий', () => {
    const _duplicate = { ids: ['1', 'habr_2'] };
    const data = slice(card('1', 'Backend', ['Python'], { _duplicate, remote_any: false }),
      card('habr_2', 'Backend', ['Rust'], { _duplicate }));
    assert.deepEqual(skillGaps(data, { role: 'Backend', core: PROFILE }).skills,
      [{ skill: 'Rust', count: 1 }]);
  });

  it('считает уникальные вакансии: дубль навыка и чужая роль не удваивают счёт', () => {
    const model = skillGaps(DATA, { role: 'Backend', core: PROFILE, requireRemote: true });
    assert.deepEqual(model, {
      role: 'Backend',
      total: 4,
      available: 1,
      gap: 2,
      considered: 3,
      truncated: false,
      limit: SKILL_ROWS,
      skills: [
        { skill: 'Java', count: 2 },
        { skill: 'AWS', count: 1 },
        { skill: 'Kafka', count: 1 },
      ],
      union: 2,
    });
  });

  it('одна вакансия с двумя навыками входит в обе строки, но в union один раз', () => {
    const data = slice(
      card('a1', 'Backend', ['Java', 'Kotlin']),
      card('a2', 'Backend', ['Kotlin', 'Scala']),
    );
    const model = skillGaps(data, { role: 'Backend', core: PROFILE, requireRemote: true });
    assert.deepEqual(model.skills, [
      { skill: 'Kotlin', count: 2 },
      { skill: 'Java', count: 1 },
      { skill: 'Scala', count: 1 },
    ]);
    assert.equal(model.union, 2);
    assert.equal(model.gap, 2);
  });

  it('лимит оставляет первые N навыков и помечает усечение', () => {
    const data = slice(
      card('c1', 'Backend', ['Skill1']),
      card('c2', 'Backend', ['Skill2']),
      card('c3', 'Backend', ['Skill3']),
      card('c4', 'Backend', ['Skill4']),
      card('c5', 'Backend', ['Skill5']),
    );
    const model = skillGaps(data, {
      role: 'Backend', core: PROFILE, requireRemote: true, limit: 3,
    });
    assert.deepEqual(model.skills, [
      { skill: 'Skill1', count: 1 },
      { skill: 'Skill2', count: 1 },
      { skill: 'Skill3', count: 1 },
    ]);
    assert.equal(model.considered, 5);
    assert.equal(model.truncated, true);
    assert.equal(model.limit, 3);
    assert.equal(model.union, 3);
  });

  it('при полном покрытии профилем пробела и навыков нет', () => {
    const data = slice(card('b1', 'Backend', ['Python']));
    const model = skillGaps(data, { role: 'Backend', core: PROFILE, requireRemote: true });
    assert.deepEqual(model, {
      role: 'Backend',
      total: 1,
      available: 1,
      gap: 0,
      considered: 0,
      truncated: false,
      limit: SKILL_ROWS,
      skills: [],
      union: 0,
    });
  });

  it('неизвестное направление даёт пустую модель, а не ошибку', () => {
    const model = skillGaps(DATA, { role: 'QA', core: PROFILE, requireRemote: true });
    assert.deepEqual(model, {
      role: 'QA',
      total: 0,
      available: 0,
      gap: 0,
      considered: 0,
      truncated: false,
      limit: SKILL_ROWS,
      skills: [],
      union: 0,
    });
  });

  it('ядро профиля не мутируется', () => {
    const core = ['Python'];
    skillGaps(DATA, { role: 'Backend', core, requireRemote: true });
    assert.deepEqual(core, ['Python']);
  });
});

/* ── Рендер: мини-DOM, как в review.test.js. Задача — проверить разметку и обработчик,
   а не эмулировать браузер. `innerHTML` намеренно бросает: панель обязана собираться
   безопасным DOM (createElement/textContent), чужие названия навыков идут как текст. ── */
class FakeEl {
  constructor(tag = 'div') {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.id = '';
    this.className = '';
    this.textContent = '';
    this.value = '';
    this.selected = false;
    this.htmlFor = '';
    this.listeners = new Map();
  }

  append(...nodes) {
    for (const child of nodes) this.appendChild(child);
  }

  appendChild(child) {
    child.parentNode = this;
    this.children.push(child);
    return child;
  }

  replaceChildren(...nodes) {
    this.children = [];
    for (const child of nodes) this.appendChild(child);
  }

  addEventListener(type, handler) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(handler);
  }

  dispatch(type) {
    for (const handler of this.listeners.get(type) || []) handler({ type, target: this });
  }

  set innerHTML(_value) {
    throw new Error('skills: разметка через innerHTML запрещена');
  }

  get innerHTML() {
    return '';
  }
}

globalThis.document = { createElement: tag => new FakeEl(tag) };

const originalFetch = globalThis.fetch;
afterEach(() => {
  globalThis.fetch = originalFetch;
});

function walk(el, out = []) {
  out.push(el);
  for (const child of el.children) walk(child, out);
  return out;
}

function nodesByClass(root, className) {
  return walk(root).filter(node => String(node.className).split(' ').includes(className));
}

const RENDER_DATA = slice(
  card('b1', 'Backend', ['Java']),
  card('b2', 'Backend', ['Python']),
  card('d1', 'Data Eng', ['Airflow']),
);

describe('renderSkills — панель без сети и без innerHTML', () => {
  it('рисует селектор направлений и таблицу, смена направления не пересоздаёт селектор', async () => {
    let fetched = 0;
    globalThis.fetch = () => {
      fetched += 1;
      throw new Error('skills: fetch запрещён');
    };
    const root = new FakeEl();

    const model = await renderSkills(root, { aborted: false }, RENDER_DATA);

    assert.equal(model.role, 'Backend');
    const select = walk(root).find(node => node.id === 'skills-role');
    assert.deepEqual(select.children.map(option => option.value), ['Backend', 'Data Eng']);
    assert.deepEqual(select.children.map(option => option.textContent), [
      'Backend · доступно 1, недоступно 1',
      'Data Eng · доступно 0, недоступно 1',
    ]);
    assert.deepEqual(nodesByClass(root, 'skills-skill').map(node => node.textContent), ['Java']);
    assert.deepEqual(nodesByClass(root, 'skills-count').map(node => node.textContent), ['1']);
    assert.deepEqual(nodesByClass(root, 'skills-share').map(node => node.textContent), ['100%']);

    select.value = 'Data Eng';
    select.dispatch('change');

    assert.equal(walk(root).find(node => node.id === 'skills-role'), select);
    assert.deepEqual(nodesByClass(root, 'skills-skill').map(node => node.textContent), ['Airflow']);
    assert.equal(fetched, 0);
  });

  it('навык из данных попадает в textContent, а не в разметку', async () => {
    const evil = '<img src=x onerror=alert(1)>';
    const data = slice(
      card('b1', 'Backend', [evil]),
      card('b2', 'Backend', ['Python']),
    );
    const root = new FakeEl();
    await renderSkills(root, { aborted: false }, data);
    assert.deepEqual(nodesByClass(root, 'skills-skill').map(node => node.textContent), [evil]);
  });

  it('отменённый сигнал не рисует и не считает', async () => {
    const root = new FakeEl();
    const model = await renderSkills(root, { aborted: true }, RENDER_DATA);
    assert.equal(model, null);
    assert.deepEqual(root.children, []);
  });

  it('без направлений с пробелом показывает пояснение', async () => {
    const data = slice(card('b1', 'Backend', ['Python']));
    const root = new FakeEl();
    const model = await renderSkills(root, { aborted: false }, data);
    assert.equal(model, null);
    assert.deepEqual(nodesByClass(root, 'skills-empty').map(node => node.tagName), ['P']);
    assert.equal(walk(root).some(node => node.id === 'skills-role'), false);
  });
});
