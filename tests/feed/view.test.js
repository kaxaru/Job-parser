/* Тесты рендера бейджей (src/feed/view.js). View — единственный модуль ленты, который
   клеит чужой текст в HTML-атрибуты, поэтому его экранирование стоит проверять отдельно.

   view.js трогает DOM ещё на импорте (модалка ищет свои узлы и вешает Tab-ловушку), а в
   node:test документа нет — подставляем минимальную заглушку ДО динамического import. */
import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

const stubEl = () => ({
  addEventListener() {}, querySelector: () => null, querySelectorAll: () => [],
  classList: { add() {}, remove() {}, toggle() {} }, style: {}, innerHTML: '',
  focus() {}, after() {}, setAttribute() {},
});
globalThis.document = {
  getElementById: stubEl, querySelector: () => null, querySelectorAll: () => [],
  createElement: stubEl, documentElement: stubEl(), body: stubEl(), head: stubEl(),
};
globalThis.window = { matchMedia: () => ({ matches: false }) };

const { setStale, statusBadge, accountBadge, setAccounts, salLine, subLine,
  matchBadge, matchExplainHTML, toggleMatchPanel } =
  await import('../../src/feed/view.js');

const withChat = chat => ({
  id: '1', name: 'x', techs: [], status: null, needs_form: false, form_dead: false, chat,
});

/* Вывод сравнивается ЦЕЛИКОМ, а не подстрокой: `includes('title="…"')` ничего не говорил
   про остальную разметку, и вторая, НЕэкранированная копия чужого текста в теле бейджа
   тест бы не уронила — то есть единственный XSS-тест фронта дыру не закрывал
   (аудит 09.08.2026). Разметка полностью детерминирована: статуса HH нет (status: null),
   формы нет, контакта и отклика нет, метки времени у чата нет -> ни возраста, ни замка. */
describe('statusBadge — превью чата в подсказке бейджа', () => {
  /* Регрессия 08.08.2026: превью сперва вручную гнали через replace(/"/g,'&quot;'), а
     потом ещё раз через esc() при подстановке в title — в подсказке пользователь видел
     «&quot;Здравствуйте&quot;» вместо кавычек. Экранирование ровно одно. */
  it('кавычка экранируется РОВНО один раз', () => {
    const html = statusBadge(withChat({
      needs_reply: true, sender: 'human', label: 'ответ', preview: 'Скажите "да"',
    }));
    assert.equal(html, '<span class="status-badge" style="background:#D53F4B"'
                     + ' title="Скажите &quot;да&quot;">👤 ответ</span>');
  });

  it('угловые скобки и амперсанд из чужого текста экранируются', () => {
    const html = statusBadge(withChat({
      needs_reply: true, sender: 'human', label: 'ответ', preview: '<b>R&D</b>',
    }));
    assert.equal(html, '<span class="status-badge" style="background:#D53F4B"'
                     + ' title="&lt;b&gt;R&amp;D&lt;/b&gt;">👤 ответ</span>');
  });

  it('превью нет -> подсказка пустая, не «undefined»', () => {
    const html = statusBadge(withChat({ needs_reply: true, sender: 'bot', label: 'ответ' }));
    assert.equal(html, '<span class="status-badge" style="background:#6C7885"'
                     + ' title="">🤖 ответ</span>');
  });
  it('IDEA.2: впервые замеченная карточка несёт бейдж «новое»', () => {
    const html = statusBadge({ ...withChat(null), _new: true });
    assert.equal(html, '<span class="status-badge" style="background:#2D7D6E"'
                     + ' title="Впервые замечена после прошлого визита; перенос из кеша новой не считается">🆕 новое</span>');
  });
});


/* ── Баннер «данные устарели» ──
   Заглушка `document` выше отдаёт НОВЫЙ объект на каждый getElementById, поэтому записанное
   в него прочитать нельзя — на время теста подменяем геттер на свой узел. */
describe('setStale — баннер возраста среза', () => {
  const withBanner = fn => {
    const el = { hidden: false, textContent: '', style: {} };
    const prev = document.getElementById;
    document.getElementById = id => (id === 'stale-banner' ? el : prev(id));
    try { fn(el); } finally { document.getElementById = prev; }
  };
  const at = new Date('2026-08-16T17:53:00Z');

  it('без повода баннер гаснет и пустеет', () => {
    withBanner(el => {
      setStale(null);
      assert.equal(el.hidden, true);
      assert.equal(el.textContent, '');
    });
  });

  /* Гаснуть баннер обязан САМ: его перерисовывает пятиминутный тик, и после удачного сбора
     вкладка должна перестать пугать без F5. */
  it('после свежего сбора зажжённый баннер гаснет', () => {
    withBanner(el => {
      setStale({ hours: 79, at });
      setStale(null);
      assert.equal(el.hidden, true);
    });
  });

  it('до двух суток возраст показывается в часах', () => {
    withBanner(el => {
      setStale({ hours: 46.4, at });
      assert.equal(el.hidden, false);
      assert.match(el.textContent, /^⚠ Данные устарели/);
      assert.match(el.textContent, /это 46 ч назад/);
    });
  });

  it('дальше двух суток — в днях: «79 ч» глазом не читается', () => {
    withBanner(el => {
      setStale({ hours: 79, at });
      assert.match(el.textContent, /это 3 дн назад/);
    });
  });

  it('текст называет, куда смотреть', () => {
    withBanner(el => {
      setStale({ hours: 79, at });
      assert.match(el.textContent, /cron_collect\.log/);
      assert.match(el.textContent, /hh\.py collect/);
    });
  });

  /* Отчёта сбора нет (или он здоров) -> ровно прежний вид: одна строка про возраст.
     Это контракт совместимости: file://-сборка и кеш от версии без отчёта. */
  it('без источников текст прежний — одна строка про возраст', () => {
    withBanner(el => {
      setStale({ hours: 79, at, sources: [] });
      assert.equal(el.textContent.split('\n').length, 1);
      assert.doesNotMatch(el.textContent, /Сбор отработал неполно/);
    });
  });

  /* Деградация источника при СВЕЖЕМ кеше: возраста нет, но баннер обязан зажечься —
     иначе второй вид молчаливого отказа снова виден только в cron_collect.log. */
  it('деградировавший источник назван вместе со свежими, переносом и ошибкой', () => {
    withBanner(el => {
      setStale({ hours: null, at: null, status: 'degraded', sources: [
        { name: 'hh', status: 'degraded', fresh: 20976, carried: 0, error: 'Timeout 30s' },
      ] });
      assert.equal(el.hidden, false);
      assert.deepEqual(el.textContent.split('\n'), [
        '⚠ Сбор отработал неполно (degraded): проблемы у источников hh.',
        'hh: degraded — свежих 20976, перенесено 0, ошибка: Timeout 30s',
        'Подробности — /api/health и logs/cron_collect.log.',
      ]);
    });
  });

  it('старый срез и потерянный источник показываются вместе', () => {
    withBanner(el => {
      setStale({ hours: 79, at, status: 'degraded', sources: [
        { name: 'himalayas', status: 'failed', fresh: null, carried: 1913, error: '' },
      ] });
      const lines = el.textContent.split('\n');
      assert.match(lines[0], /^⚠ Данные устарели/);
      assert.equal(lines[1], 'himalayas: failed — свежих ?, перенесено 1913');
      assert.match(lines[2], /\/api\/health/);
    });
  });

  it('пустой fresh/carried не печатается как «undefined»', () => {
    withBanner(el => {
      setStale({ hours: null, at: null, status: 'failed', sources: [
        { name: 'web3', status: 'failed' },
      ] });
      assert.equal(el.textContent.split('\n')[1], 'web3: failed — свежих ?, перенесено ?');
    });
  });
});


describe('accountBadge — метка профиля отклика (RFC-004)', () => {
  it('при одном аккаунте метки нет', () => {
    setAccounts([{ code: 'main', label: 'основной' }]);
    assert.equal(accountBadge(['main']), '');
  });
  it('при двух аккаунтах показывает метку профиля', () => {
    setAccounts([{ code: 'main', label: 'основной' }, { code: 'acc2', label: 'Резюме B' }]);
    const html = accountBadge(['acc2']);
    assert.match(html, /Резюме B/);
    assert.match(html, /👤/);
  });
  it('два аккаунта на одной вакансии — конфликт, оба в метке', () => {
    setAccounts([{ code: 'main', label: 'основной' }, { code: 'acc2', label: 'Резюме B' }]);
    const html = accountBadge(['acc2', 'main']);
    assert.match(html, /основной \+ Резюме B|Резюме B \+ основной/);
    assert.match(html, /⚠/);
  });
  it('statusBadge вклеивает метку профиля applied.accounts', () => {
    setAccounts([{ code: 'main', label: 'основной' }, { code: 'acc2', label: 'Резюме B' }]);
    const html = statusBadge({ applied: { accounts: ['acc2'] } });
    assert.match(html, /Резюме B/);
    setAccounts([{ code: 'main', label: 'основной' }]);   /* вернуть один аккаунт для прочих тестов */
  });
});


/* ── Общие строки карточки и модалки (аудит 2026-09-22, §3.3-32) ──
   Собирались ДВАЖДЫ (`cardHTML` / `showModal`) и по-разному; теперь один билдер на обе
   поверхности. Ожидаемое — литералы по спеке: подписи берутся из офлайн-фолбэков
   `SCHED_LABELS`/`EMP_LABELS` (мост в этом процессе не инжектится), разряды суммы
   разделяет `toLocaleString('ru')` неразрывным пробелом (U+00A0, как его печатает Node). */
describe('subLine / salLine — общие строки двух поверхностей', () => {
  it('subLine: «работодатель · город», чужой текст экранирован', () => {
    assert.equal(subLine({ employer: 'ООО "Ромашка"', city: 'Москва' }),
      'ООО &quot;Ромашка&quot; · Москва');
  });

  it('subLine: пустые части отброшены, разделитель не висит', () => {
    assert.equal(subLine({ employer: 'Acme', city: '' }), 'Acme');
    assert.equal(subLine({ employer: '', city: '' }), '');
  });

  it('salLine (карточка): «зарплата · грейд», без формата и оформления', () => {
    /* `fmtSal` отбивает сумму неразрывным пробелом (U+00A0), как и разряды `toLocaleString('ru')`. */
    assert.equal(salLine({ sal_from: 100000, currency: 'RUR', exp: '1–3 года' }),
      'от\u00A0100\u00A0000\u00A0₽/мес · 1–3 года');
  });

  it('salLine extended (модалка): добавляет формат работы и оформление', () => {
    assert.equal(
      salLine({ sal_from: 100000, currency: 'RUR', exp: '1–3 года',
                schedule: 'remote', emp_ids: ['labor_code'] }, true),
      'от\u00A0100\u00A0000\u00A0₽/мес · 1–3 года · Удалённо · ТК РФ/РБ');
  });

  it('salLine: без суммы строка начинается с грейда, висящего разделителя нет', () => {
    assert.equal(salLine({ exp: '3–6 лет' }), '3–6 лет');
    assert.equal(salLine({ exp: '' }), '');
  });
});

/* ── Раскрытие «почему такой процент» (IDEA.3) ──
   Строки-литералы, а не сборка из тех же функций: тест обязан поймать сдвиг разметки
   и потерянное экранирование. Цвет тега (`tagInk`) зависит от темы и здесь не проверяется —
   в третьем тесте он снят регуляркой, чтобы сравнивать текст и веса навыков. */
describe('matchExplainHTML — раскрытие расчёта совпадения', () => {
  it('экранирует пробелы, роль, грейд и язык; чужие техи — в «Пробелах»', () => {
    const html = matchExplainHTML({
      id: '42', techs: ['Java', '<img src=x onerror=1>'], title_langs: ['C++<x>'],
      role: '<b>роль</b>', exp_id: 'unknown-grade', exp: '<b>опыт</b>', remote_any: false,
    });
    assert.equal(html,
      '<p class="insight-note match-explain-formula">(стек 0 + опыт 12.5 + удалёнка 0)'
      + ' × язык 0.1 × роль 0.5 ≈ 1%</p>'
      + '<div class="insight-grid match-explain-grid">'
      + '<div class="match-explain-block">'
      + '<p class="match-explain-line"><span class="match-explain-label">Стек</span>'
      + ' <strong>0/60</strong> <span class="insight-note">Покрыто требований 0% · ядро 0 из 3</span></p>'
      + '<p class="match-explain-line"><span class="match-explain-label">Совпало</span>'
      + ' <span class="tags match-explain-tags"><span class="insight-note">нет</span></span></p>'
      + '<p class="match-explain-line"><span class="match-explain-label">Пробелы</span>'
      + ' <span class="tags match-explain-tags"><span class="tag match-gap">Java</span>'
      + ' <span class="tag match-gap">&lt;img src=x onerror=1&gt;</span></span></p>'
      + '</div>'
      + '<div class="match-explain-block">'
      + '<p class="match-explain-line"><span class="match-explain-label">Язык</span>'
      + ' <strong>×0.1</strong> <span class="insight-warning">чужой язык: C++&lt;x&gt;</span>'
      + ' <span class="insight-note">(в названии)</span></p>'
      + '<p class="match-explain-line"><span class="match-explain-label">Роль</span>'
      + ' <strong>×0.5</strong> &lt;b&gt;роль&lt;/b&gt;'
      + ' <span class="insight-note">— вне профиля, нейтральный множитель</span></p>'
      + '<p class="match-explain-line"><span class="match-explain-label">Опыт</span>'
      + ' <strong>12.5/25</strong> &lt;b&gt;опыт&lt;/b&gt;'
      + ' <span class="insight-note">— нейтральный множитель</span></p>'
      + '<p class="match-explain-line"><span class="match-explain-label">Удалёнка</span>'
      + ' <strong>0/15</strong> <span class="insight-note">не удалённая</span></p>'
      + '</div></div>');
  });

  it('свой язык из названия показан зелёным и с источником', () => {
    const html = matchExplainHTML({
      id: '7', techs: ['Java'], title_langs: ['Python'], role: 'Backend',
      exp_id: 'between1And3', exp: '1–3 года', remote_any: true,
    });
    assert.equal(html,
      '<p class="insight-note match-explain-formula">(стек 0 + опыт 25 + удалёнка 15)'
      + ' × язык 1 × роль 1 ≈ 40%</p>'
      + '<div class="insight-grid match-explain-grid">'
      + '<div class="match-explain-block">'
      + '<p class="match-explain-line"><span class="match-explain-label">Стек</span>'
      + ' <strong>0/60</strong> <span class="insight-note">Покрыто требований 0% · ядро 0 из 3</span></p>'
      + '<p class="match-explain-line"><span class="match-explain-label">Совпало</span>'
      + ' <span class="tags match-explain-tags"><span class="insight-note">нет</span></span></p>'
      + '<p class="match-explain-line"><span class="match-explain-label">Пробелы</span>'
      + ' <span class="tags match-explain-tags"><span class="tag match-gap">Java</span></span></p>'
      + '</div>'
      + '<div class="match-explain-block">'
      + '<p class="match-explain-line"><span class="match-explain-label">Язык</span>'
      + ' <strong>×1</strong> <span class="insight-good">свой язык: Python</span>'
      + ' <span class="insight-note">(в названии)</span></p>'
      + '<p class="match-explain-line"><span class="match-explain-label">Роль</span>'
      + ' <strong>×1</strong> Backend</p>'
      + '<p class="match-explain-line"><span class="match-explain-label">Опыт</span>'
      + ' <strong>25/25</strong> 1–3 года</p>'
      + '<p class="match-explain-line"><span class="match-explain-label">Удалёнка</span>'
      + ' <strong>15/15</strong> <span class="insight-note">удалённая работа</span></p>'
      + '</div></div>');
  });

  it('смежный навык показывает свой вес, ядро — без веса', () => {
    const html = matchExplainHTML({
      id: '9', techs: ['Docker', 'Python'], title_langs: [], role: 'Backend',
      exp_id: 'between1And3', exp: '1–3 года', remote_any: true,
    }).replace(/ style="color:#[0-9a-f]{6}"/g, '');
    assert.equal(html,
      '<p class="insight-note match-explain-formula">(стек 25.7 + опыт 25 + удалёнка 15)'
      + ' × язык 1 × роль 1 ≈ 66%</p>'
      + '<div class="insight-grid match-explain-grid">'
      + '<div class="match-explain-block">'
      + '<p class="match-explain-line"><span class="match-explain-label">Стек</span>'
      + ' <strong>25.7/60</strong>'
      + ' <span class="insight-note">Покрыто требований 60% · ядро 1 из 3</span></p>'
      + '<p class="match-explain-line"><span class="match-explain-label">Совпало</span>'
      + ' <span class="tags match-explain-tags">'
      + '<span class="tag match-hit">Docker<span class="match-weight"> ×0.2</span></span>'
      + ' <span class="tag match-hit">Python</span></span></p>'
      + '<p class="match-explain-line"><span class="match-explain-label">Пробелы</span>'
      + ' <span class="tags match-explain-tags"><span class="insight-note">нет</span></span></p>'
      + '</div>'
      + '<div class="match-explain-block">'
      + '<p class="match-explain-line"><span class="match-explain-label">Язык</span>'
      + ' <strong>×1</strong> <span class="insight-good">свой язык: Python</span>'
      + ' <span class="insight-note">(в стеке)</span></p>'
      + '<p class="match-explain-line"><span class="match-explain-label">Роль</span>'
      + ' <strong>×1</strong> Backend</p>'
      + '<p class="match-explain-line"><span class="match-explain-label">Опыт</span>'
      + ' <strong>25/25</strong> 1–3 года</p>'
      + '<p class="match-explain-line"><span class="match-explain-label">Удалёнка</span>'
      + ' <strong>15/15</strong> <span class="insight-note">удалённая работа</span></p>'
      + '</div></div>');
  });
});

describe('matchBadge — кнопка раскрытия в карточке', () => {
  it('карточка получает кнопку с aria-expanded/aria-controls, модалка — прежнюю плашку', () => {
    const v = {
      id: '42', techs: ['Python', 'FastAPI', 'Docker', 'PostgreSQL'], title_langs: [],
      role: 'Backend', exp_id: 'between1And3', remote_any: true,
    };
    assert.equal(matchBadge(v, true),
      '<button type="button" class="match-badge match-badge-btn" id="match-badge-42"'
      + ' style="background:hsl(135, 74%, 44%);color:#07080b"'
      + ' aria-expanded="false" aria-controls="match-explain-42"'
      + ' aria-label="Совпадение с резюме 93% — раскрыть или скрыть расчёт"'
      + ' title="Совпадение с резюме 93% — стек 53/60 · опыт 25/25 · удалёнка 15/15'
      + ' · язык ×1 · роль ×1">93%</button>');
    assert.equal(matchBadge(v),
      '<span class="match-badge" style="background:hsl(135, 74%, 44%);color:#07080b"'
      + ' title="Совпадение с резюме 93% — стек 53/60 · опыт 25/25 · удалёнка 15/15'
      + ' · язык ×1 · роль ×1">93%</span>');
  });
});

describe('toggleMatchPanel — раскрытие по нажатию', () => {
  const panel = () => ({ hidden: true, dataset: {}, innerHTML: '' });
  const button = () => {
    const attrs = new Map([['aria-expanded', 'false']]);
    return {
      getAttribute: k => (attrs.has(k) ? attrs.get(k) : null),
      setAttribute: (k, value) => attrs.set(k, String(value)),
    };
  };
  const card = p => ({ querySelector: selector => (selector === '.match-explain' ? p : null) });
  const v = {
    id: '5', techs: [], title_langs: [], role: 'Backend',
    exp_id: 'between1And3', exp: '1–3 года', remote_any: true,
  };

  it('открывает панель, ставит aria-expanded и строит текст расчёта', () => {
    const p = panel(); const b = button();
    toggleMatchPanel(b, card(p), v);
    assert.equal(p.hidden, false);
    assert.equal(b.getAttribute('aria-expanded'), 'true');
    assert.equal(p.innerHTML,
      '<p class="insight-note match-explain-formula">(стек 0 + опыт 25 + удалёнка 15)'
      + ' × язык 0.5 × роль 1 ≈ 20%</p>'
      + '<div class="insight-grid match-explain-grid">'
      + '<div class="match-explain-block">'
      + '<p class="match-explain-line"><span class="match-explain-label">Стек</span>'
      + ' <strong>0/60</strong> <span class="insight-note">стек вакансии не назван</span></p>'
      + '<p class="match-explain-line"><span class="match-explain-label">Совпало</span>'
      + ' <span class="tags match-explain-tags"><span class="insight-note">нет</span></span></p>'
      + '<p class="match-explain-line"><span class="match-explain-label">Пробелы</span>'
      + ' <span class="tags match-explain-tags"><span class="insight-note">нет</span></span></p>'
      + '</div>'
      + '<div class="match-explain-block">'
      + '<p class="match-explain-line"><span class="match-explain-label">Язык</span>'
      + ' <strong>×0.5</strong>'
      + ' <span class="insight-note">язык не назван — нейтральный множитель</span></p>'
      + '<p class="match-explain-line"><span class="match-explain-label">Роль</span>'
      + ' <strong>×1</strong> Backend</p>'
      + '<p class="match-explain-line"><span class="match-explain-label">Опыт</span>'
      + ' <strong>25/25</strong> 1–3 года</p>'
      + '<p class="match-explain-line"><span class="match-explain-label">Удалёнка</span>'
      + ' <strong>15/15</strong> <span class="insight-note">удалённая работа</span></p>'
      + '</div></div>');
  });

  it('повторное нажатие закрывает, содержимое не пересобирается заново', () => {
    const p = panel(); const b = button(); const c = card(p);
    toggleMatchPanel(b, c, v);
    const built = p.innerHTML;
    toggleMatchPanel(b, c, v);
    assert.equal(p.hidden, true);
    assert.equal(b.getAttribute('aria-expanded'), 'false');
    assert.equal(p.innerHTML, built);
    p.innerHTML = 'CACHED';
    toggleMatchPanel(b, c, v);
    assert.equal(p.hidden, false);
    assert.equal(p.innerHTML, 'CACHED');
  });

  it('без вакансии панель не открывается', () => {
    const p = panel(); const b = button();
    toggleMatchPanel(b, card(p), null);
    assert.equal(p.hidden, true);
    assert.equal(b.getAttribute('aria-expanded'), 'false');
    assert.equal(p.innerHTML, '');
  });
});
