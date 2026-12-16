/* Model — чистая доменная логика ленты: форматирование, фильтрация/сортировка.
   БЕЗ DOM и IO (тестируемо). Профиль резюме — в resume.js, письма — в cover.js. */
import { matchesResume, resumeMatch } from './resume.js';

export function esc(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;').replace(/</g, '&lt;')
    .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

/* URL для href. `esc()` экранирует кавычки и скобки, но СХЕМУ не трогает: `javascript:…`
   пережил бы его целиком и сработал по клику. Ссылки в карточках приходят из выдачи
   порталов как есть (`web3career.py`: `url=str(it.get("apply_url") or "")`, и так у пяти
   адаптеров), то есть это чужие данные. Пускаем только http(s), остальное -> '#'. */
export function safeUrl(u) {
  const s = String(u ?? '').trim();
  return /^https?:\/\//i.test(s) ? esc(s) : '#';
}

/* ── Валюты: курсы (per-USD) и алиасы приходят из feed-data.js (FX_RATES/FX_ALIAS).
   В тестах их нет — читаем через guard, базовые алиасы вшиты. ── */
const CUR_SYMBOL = { RUB: '₽', USD: '$', EUR: '€', BYN: 'Br' };
const BASE_ALIAS = { RUR: 'RUB', USDT: 'USD', BYR: 'BYN' };
const fxRates = () => (typeof FX_RATES !== 'undefined' && FX_RATES) || {};
const fxAlias = () => ({ ...BASE_ALIAS, ...((typeof FX_ALIAS !== 'undefined' && FX_ALIAS) || {}) });

/** Код валюты -> канонический (RUR->RUB, USDT->USD, BYR->BYN). */
export function resolveCur(code) {
  const c = String(code || '').toUpperCase();
  return fxAlias()[c] || c;
}

/** Конвертация суммы между валютами через базу USD (курсы per-USD). Нет курса -> как есть. */
export function convert(amount, from, to) {
  if (amount == null) return null;
  const f = resolveCur(from), t = resolveCur(to);
  if (f === t) return amount;
  const r = fxRates(), rf = r[f], rt = r[t];
  if (!rf || !rt) return amount;               /* неизвестная валюта -> без конверсии */
  return amount / rf * rt;                      /* amount(f) -> USD -> t */
}

/** Вилка записи в валюте `cur` для СРАВНЕНИЯ (фильтр, сортировка) — или null, если сравнить
    нельзя: зарплаты нет вовсе либо валюта не названа/без курса.

    Тот же контракт, что у `net/rates.py::to_rub` на бэкенде, и заведён он ровно потому, что
    `convert` для показа возвращает число КАК ЕСТЬ, когда курса нет. Для отрисовки это честно
    (рядом не будет чужого символа), а для сравнения — нет: 08.08.2026 в срезе нашлось 169
    вилок без валюты (talanto 27, web3 142) с суммами вида 1300 и 10000, очевидно долларовыми.
    Сравнивать их с рублёвым ползунком значит считать $10 000/мес десятью тысячами рублей. */
export function comparableSalary(v, cur = 'RUB') {
  if (v.sal_mid == null) return null;
  const from = resolveCur(v.currency), to = resolveCur(cur);
  if (from === to) return v.sal_mid;
  const r = fxRates();
  if (!r[from] || !r[to]) return null;         /* единица измерения неизвестна — не сравниваем */
  return convert(v.sal_mid, v.currency, cur);
}

/** Зарплата (уже месячная на этапе сборки) в валюте `cur`, суффикс «/мес». Валюта записи
    без курса -> показываем в её оригинальной валюте. */
export function fmtSal(v, cur = 'RUB') {
  if (v.sal_from == null && v.sal_to == null) return '';
  const from = resolveCur(v.currency);
  const canConv = from === cur || (fxRates()[from] && fxRates()[cur]);
  const outCur = canConv ? cur : from;
  const sym = CUR_SYMBOL[outCur] || outCur;
  const conv = n => (n == null ? null : Math.round(canConv ? convert(n, v.currency, cur) : n));
  const fmt = n => (n != null ? n.toLocaleString('ru') : null);
  const f = fmt(conv(v.sal_from)), t = fmt(conv(v.sal_to));
  const unit = `${sym}/мес`;
  if (f && t) return `${f} — ${t} ${unit}`;
  if (f)      return `от ${f} ${unit}`;
  if (t)      return `до ${t} ${unit}`;
  return '';
}

export function fmtK(n) { return n >= 1000 ? `${n / 1000 | 0}к` : String(n); }

/* Зарплата в НЕСКОЛЬКИХ валютах показа (мультивыбор, решение владельца 23.09.2026):
   «от 150 000 ₽/мес · от 1 700 $/мес». Порядок — как валюты идут в наборе (в разметке это
   порядок чекбоксов, то есть RUB, USD, EUR, BYN), пустой набор — дефолт вызывающего.
   Отдельная функция, а не флаг у `fmtSal`: у одиночной валюты своя цена вызова (её зовут
   фильтр и сортировка), и склейка внутри неё заставила бы их разбирать строку обратно. */
export function fmtSalMulti(v, curs = ['RUB']) {
  return curs.map(c => fmtSal(v, c)).filter(Boolean).join(' · ');
}

/* Давность последнего сообщения работодателя для чат-бейджа: «сегодня»/«вчера»/«N дн».
   now инъектируется в тестах; битая/пустая метка -> '' (бейдж без хвоста, не NaN). */
export function chatAgeLabel(ts, now = Date.now()) {
  if (!ts) return '';
  const t = new Date(ts).getTime();
  if (Number.isNaN(t)) return '';
  const days = Math.floor((now - t) / 86400000);
  if (days < 0) return '';
  if (days === 0) return 'сегодня';
  if (days === 1) return 'вчера';
  return `${days} дн`;
}

export function hashId(s) {
  let h = 0; s = String(s);
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) | 0;
  return Math.abs(h);
}

/* ── Цвета технологий [bg, fg] и подписи графика ── */
const TC = {
  'Python':       ['#3572A5', '#fff'], 'JavaScript':      ['#f1e05a', '#222'],
  'TypeScript':   ['#2b7489', '#fff'], 'Java':            ['#b07219', '#fff'],
  'Go':           ['#00ADD8', '#fff'], 'C++':             ['#f34b7d', '#fff'],
  'C#':           ['#178600', '#fff'], 'PHP':             ['#4F5D95', '#fff'],
  'Kotlin':       ['#7F52FF', '#fff'], 'Swift':           ['#F05138', '#fff'],
  'Rust':         ['#DEA584', '#222'], 'Ruby':            ['#701516', '#fff'],
  'Scala':        ['#c22d40', '#fff'], '1С':              ['#cc3300', '#fff'],
  'React':        ['#61dafb', '#222'], 'Vue':             ['#41b883', '#fff'],
  'Angular':      ['#dd1b16', '#fff'], 'Next.js':         ['#000', '#fff'],
  'Django':       ['#092E20', '#fff'], 'FastAPI':         ['#009688', '#fff'],
  'Flask':        ['#444', '#fff'],    'Spring':          ['#6db33f', '#fff'],
  'Node.js':      ['#339933', '#fff'], 'NestJS':          ['#e0234e', '#fff'],
  'Docker':       ['#2496ED', '#fff'], 'Kubernetes':      ['#326CE5', '#fff'],
  'PostgreSQL':   ['#336791', '#fff'], 'MySQL':           ['#4479A1', '#fff'],
  'MongoDB':      ['#47A248', '#fff'], 'Redis':           ['#DC382D', '#fff'],
  'Kafka':        ['#231F20', '#fff'], 'AWS':             ['#FF9900', '#222'],
  'ML/AI':        ['#FF6F00', '#fff'], 'Web3/Blockchain': ['#F7931A', '#222'],
};
export function tagClr(t) { return TC[t] || ['#3a3d4a', '#bbb']; }

/* Подписи формата работы. Единый источник — Python (domain/schedule.py::Schedule.label),
   инжектится как SCHED_LABELS_PY; хардкод ниже — ДОСЛОВНЫЙ фолбэк для офлайна/тестов
   (страж «фолбэк == инжект» — tests/backend/presentation/test_feed_bridge.py).
   Раньше моста не было вовсе: из трёх кодов подписи совпадали в одном, а коды shift и
   flyInFlyOut были мёртвыми — домен их не производит (в Schedule три члена). */
export const SCHED_LABELS = (typeof SCHED_LABELS_PY !== 'undefined' && SCHED_LABELS_PY) || {
  remote: 'Удалённо', flexible: 'Гибрид', fullDay: 'Офис',
};

/* Подписи форм оформления. Единый источник — Python (domain/employment.py::Employment.label),
   инжектится как EMP_LABELS_PY; хардкод ниже — ДОСЛОВНЫЙ фолбэк для офлайна/тестов
   (страж «фолбэк == инжект» — tests/backend/presentation/test_feed_bridge.py). */
const EMP_LABELS = (typeof EMP_LABELS_PY !== 'undefined' && EMP_LABELS_PY) || {
  labor_code: 'ТК РФ/РБ', self_employed: 'Самозанятый',
  sole_trader: 'ИП', civil_contract: 'ГПХ',
};

/* Подписи исхода отклика (кнопка «Откликнуться в фоне» в модалке). Единый источник — Python
   (apply/outcome.py::APPLY_LABELS: коды `ApplyOutcome` + транспортные статусы), инжектится как
   APPLY_LABELS_PY; хардкод ниже — ДОСЛОВНЫЙ фолбэк для офлайна/тестов (страж «фолбэк == инжект»
   — tests/backend/presentation/test_feed_bridge.py; офлайн-литерал — tests/feed/model.test.js).
   Раньше словарь жил в main.js без моста и уже разъехался: сервер отдавал `taken`
   («вакансию взял другой аккаунт»), а метки для него не было — пользователь видел сырое
   английское слово (аудит 2026-09-22, §3.2). `captcha` тоже не был размечен. */
export const APPLY_LABELS = (typeof APPLY_LABELS_PY !== 'undefined' && APPLY_LABELS_PY) || {
  applied: '✅ Отклик отправлен', already: 'уже откликались',
  form: '📝 нужна форма — в очереди', skip: '✖ пропущено (внешний/архив/опросник)',
  unconfirmed: '⚠ не подтвердилось — клик ушёл, ответа HH нет',
  captcha: '⛔ капча HH — нужен вход руками', queued: '➕ в очереди крона',
  busy: '⏳ занято — идёт крон-отклик, попробуйте через пару минут',
  'no-session': '⚠ нет сессии — hh.py autoclick --login',
  taken: '🚫 вакансию уже взял другой аккаунт', error: '⚠ ошибка',
  pending: '⏳ в очереди воркера — отклик ещё не отправлен',
  running: '⏳ отклик выполняется — результат ещё неизвестен',
  unknown: '⚠ исход неизвестен — повтор не отправит второй отклик',
};

/* Подпись формы для карточки: «ТК РФ/РБ · Самозанятый». Пусто, если форма в тексте
   вакансии не названа — подставлять «ТК» по умолчанию нельзя (домен об этом молчит). */
export function employmentLabel(v) {
  return (v.emp_ids || []).map(c => EMP_LABELS[c] || c).join(' · ');
}

/* Что считается удалёнкой. Единый источник — Python (schedule.py::REMOTE_LIKE_CODES),
   инжектится как REMOTE_LIKE_PY; хардкод — дословный фолбэк.
   Решение 08.08.2026: remote-like = remote + гибрид. До него ответов было два — кнопка
   «Офис» пропускала flexible в офисный бакет, а analyzer.py::_REMOTE считал его удалёнкой;
   16 857 вакансий были одновременно «офис» в ленте и «удалёнка» в отчётах и графиках. */
const REMOTE_LIKE = new Set(
  (typeof REMOTE_LIKE_PY !== 'undefined' && REMOTE_LIKE_PY) || ['remote', 'flexible']);
export const isRemoteLike = code => REMOTE_LIKE.has(code);

/* Словарь пометок — единый источник в Python (marks.py::MARK_VALUES), инжектится через
   feed-data.js (MARK_VALUES_PY). Хардкод — фолбэк для офлайна/тестов. Дублировать значения
   нельзя: так уже разъезжались словари (инцидент "discard" 2026-07-22). */
const MARK_VALUES = (typeof MARK_VALUES_PY !== 'undefined' && MARK_VALUES_PY)
  || ['applied', 'rejected'];
const MARK_BTN_META = {
  applied:  { label: '✓ Отклик', title: 'Отметить/снять «откликнулся»' },
  rejected: { label: '✕ Отказ',  title: 'Отметить/снять «отказ»' },
};
export const STATUS_BTNS = MARK_VALUES.map(
  v => ({ act: v, ...(MARK_BTN_META[v] || { label: v, title: v }) }));

/* Совпадение с резюме — светофор: 0% красный -> 50% янтарь/лайм -> 100% зелёный.
   Две правки одного бейджа, обе по делу:
   1) Направление. Раньше шкала была ТЕМПЕРАТУРНОЙ (210 -> 15) и читалась наоборот: 100%
      выходил тревожно-красным, а посредственные 25% — приятно-зелёными. Рядом с зелёным
      «✓ Отклик» и красным «✕ Отказ» побеждает светофорная логика, а не температурная.
   2) Сочность. Первый вариант разворота был узким (210 -> 145) и блёклым: 10% от 46%
      на глаз не отличались. Вернули полный размах и насыщенность 74% — значение снова
      читается по цвету, не только по цифре.
   Контраст держит НЕ подложка, а подбор чернил (`matchInk`): при яркой заливке белый текст
   проваливался до 2.17:1 в жёлто-зелёной зоне — это и была скрытая беда старой шкалы. */
export function matchColor(pct) {
  const t = Math.max(0, Math.min(100, pct)) / 100;
  return `hsl(${(145 * t).toFixed(0)}, 74%, 44%)`;
}

/* Цвет ТЕКСТА для бейджа совпадения: тот из двух, что даёт больший контраст с заливкой.
   По всей шкале худшая точка — 4.51:1 (на 14%, где белый и тёмный почти равны). */
export function matchInk(pct) {
  const t = Math.max(0, Math.min(100, pct)) / 100;
  const rgb = _hsl2rgb(145 * t, 0.74, 0.44);
  return _contrast(rgb, [1, 1, 1]) >= _contrast(rgb, INK_RGB) ? '#fff' : '#07080b';
}

/* ── Цветовая арифметика: один набор помощников на весь модуль ──
   Нужна и тегам (осветлить тон до читаемого), и бейджу совпадения (выбрать чернила). */
const INK_RGB = [0x07 / 255, 0x08 / 255, 0x0b / 255];

function _hex2rgb(hex) {
  const s = String(hex || '').replace('#', '');
  const f = s.length === 3 ? s.split('').map(c => c + c).join('') : s;
  return [0, 2, 4].map(i => parseInt(f.slice(i, i + 2), 16) / 255);
}

function _hsl2rgb(h, s, l) {
  const c = (1 - Math.abs(2 * l - 1)) * s;
  const x = c * (1 - Math.abs(((h / 60) % 2) - 1));
  const m = l - c / 2;
  const [r, g, b] = h < 60 ? [c, x, 0] : h < 120 ? [x, c, 0] : h < 180 ? [0, c, x]
    : h < 240 ? [0, x, c] : h < 300 ? [x, 0, c] : [c, 0, x];
  return [r + m, g + m, b + m];
}

function _contrast(a, b) {
  const lin = c => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
  const lum = c => 0.2126 * lin(c[0]) + 0.7152 * lin(c[1]) + 0.0722 * lin(c[2]);
  const [hi, lo] = [lum(a), lum(b)].sort((p, q) => q - p);
  return (hi + 0.05) / (lo + 0.05);
}

/* Подобрать светлоту тона так, чтобы он читался КАК ТЕКСТ на данной подложке (>=4.5:1).
   Направление зависит от темы: на тёмной карточке цвет осветляем, на светлой — затемняем.
   Общая для `ageColor` и `tagInk` — обе решают одну задачу «сохранить тон, вернуть контраст». */
function _fitLightness(hue, sat, paper, start = 0.5) {
  const paperRgb = _hex2rgb(paper);
  const dark = _contrast(paperRgb, [0, 0, 0]) < _contrast(paperRgb, [1, 1, 1]);
  const step = dark ? 0.02 : -0.02;             /* тёмная подложка -> вверх, светлая -> вниз */
  let l = start;
  for (let i = 0; i < 45; i++) {
    if (_contrast(_hsl2rgb(hue, sat, l), paperRgb) >= 4.5) return l;
    l += step;
    if (l <= 0.05 || l >= 0.95) break;
  }
  return dark ? 0.9 : 0.12;                     /* предел — заведомо читаемый край */
}

/* Цвет технологии как ТЕКСТ на тёмной карточке. Исходные значения (`tagClr`) — заливочные,
   из палитры языков GitHub, и часть из них тёмная (Ruby #701516, PHP #4F5D95): как текст на
   #1a1d27 они нечитаемы. Поднимаем светлоту, пока контраст не дойдёт до 4.5:1 — тон
   сохраняется, поэтому язык по-прежнему узнаётся по цвету. */
export function tagInk(hex, paper = '#1a1d27') {
  const [r, g, b] = _hex2rgb(hex);
  const max = Math.max(r, g, b);
  const min = Math.min(r, g, b);
  const l0 = (max + min) / 2;
  const d = max - min;
  const s = d === 0 ? 0 : d / (1 - Math.abs(2 * l0 - 1));
  let h = 0;
  if (d !== 0) {
    if (max === r) h = ((g - b) / d) % 6;
    else if (max === g) h = (b - r) / d + 2;
    else h = (r - g) / d + 4;
    h = (h * 60 + 360) % 360;
  }
  const cand = _hsl2rgb(h, s, _fitLightness(h, s, paper, l0));
  return `#${cand.map(c => Math.round(c * 255).toString(16).padStart(2, '0')).join('')}`;
}

/* Температура возраста вакансии: свежая (0 дн) → горячий красный,
   старая/гост (90+ дн) → холодный синий. null → серый (нет даты). */
export function ageColor(age, paper = '#1a1d27') {
  if (age == null) return '#9096a0';
  const t   = Math.max(0, Math.min(age, 90)) / 90;   /* 0..1 */
  const hue = 10 + 200 * t;                            /* 10 красный → 210 синий */
  /* Светлота не фиксированная, а подобранная под подложку: при жёстких 50% жёлто-зелёная
     часть шкалы давала 3.87:1 на тёмной карточке и всего 1.48:1 на светлой — то есть
     в светлой теме бейдж возраста просто исчезал бы. Тон при этом не меняется. */
  return `hsl(${hue.toFixed(0)}, 72%, ${(_fitLightness(hue, 0.72, paper) * 100).toFixed(0)}%)`;
}

/* ── Статус отклика из API HH (v.status = currentApplicantState) ──
   Подписи приходят из Python (chat.STATE_LABELS) через feed-data.js — единый источник.
   Хардкод ниже — фолбэк для офлайна/тестов (feed-data.js не подгружен). */
const STATE_LABELS = (typeof STATE_LABELS_PY !== 'undefined' && STATE_LABELS_PY) || {
  RESPONSE: 'Отклик', INVITATION: 'Приглашение', CONSIDER: 'Рассматривается',
  PHONE_INTERVIEW: 'Телефон-интервью', INTERVIEW: 'Интервью', ASSESSMENT: 'Тестовое',
  HIRED: 'Оффер', DISCARD: 'Отказ', DISCARD_BY_EMPLOYER: 'Отказ',
  DISCARD_BY_APPLICANT: 'Вы отказались', DISCARD_VACANCY_CLOSED: 'Вакансия закрыта',
};
/* Тупиковые виды чата («фриз»): заглушка «резюме получено, свяжемся» и интервью с ботом
   в чужом мессенджере — висят неделями и ответа по существу не ждут. Единый источник —
   Python (chat_class.FROZEN_KINDS), инжектится как CHAT_FROZEN_PY; хардкод — фолбэк
   для офлайна/тестов. Раньше код 'ack' был захардкожен в трёх местах ленты. */
const FROZEN_CHAT_KINDS = new Set(
  (typeof CHAT_FROZEN_PY !== 'undefined' && CHAT_FROZEN_PY) || ['ack', 'bot_interview']);
export const isFrozenChat = c => !!c && FROZEN_CHAT_KINDS.has(c.kind);

/* «Личный» чат — реальный список дел: живой человек, чат открыт для ответа и это не фриз
   (в заглушке «резюме получено, свяжемся» и бот-интервью отвечать нечего). Правило живёт
   здесь, а не в `filterVacancies`: тем же условием `main.js::chatCounts` считает бейдж группы
   «Переписка», и вторая копия разъехалась бы с первой при любой правке. */
export function isPersonalChat(chat) {
  return !!chat?.needs_reply && chat.sender === 'human'
    && chat.can_write !== false && !isFrozenChat(chat);
}

/* Код «интервью с ботом» — единственный фриз, который УВОДИТ во внешний мессенджер, и потому
   единственный, что красится ЖЁЛТЫМ (остальной фриз — ледяной синий). Литерал, а не вывод из
   набора: набор отвечает лишь «тупик», а какой из кодов жёлтый — отдельный факт. Единый
   источник — Python (`chat_class.ChatKind.BOT_INTERVIEW`), инжектится как CHAT_BOT_INTERVIEW_PY;
   хардкод — фолбэк для офлайна/тестов. Раньше код стоял литералом в `cardTone` и в
   `view.js::chatBadge`: переименование в Python чинило набор (страж CHAT_FROZEN_PY проходил),
   а жёлтый тон пропадал молча (аудит 2026-09-22, §3.2). */
const BOT_INTERVIEW = (typeof CHAT_BOT_INTERVIEW_PY !== 'undefined' && CHAT_BOT_INTERVIEW_PY)
  || 'bot_interview';
export const isBotInterview = c => !!c && c.kind === BOT_INTERVIEW;

/* Подпись портала в модалке. Единый источник — Python (config.PORTAL_SITES), инжектится
   как PORTAL_SITES_PY; хардкод ниже — фолбэк для офлайна/тестов.
   Раньше здесь стояло `v.source === 'hirify' ? 'hirify.me' : 'hh.ru'` — тернарник на два
   портала, из-за которого talanto и getmatch подписывались как «hh.ru» (01.08.2026).
   Неизвестный портал отдаёт своё имя как есть, а не чужую подпись. */
const PORTAL_SITES = (typeof PORTAL_SITES_PY !== 'undefined' && PORTAL_SITES_PY) || {
  hh: 'hh.ru', hirify: 'hirify.me', talanto: 'talanto.work', getmatch: 'getmatch.ru',
  arbeitnow: 'arbeitnow.com', himalayas: 'himalayas.app', web3: 'web3.career',
  jobicy: 'jobicy.com',
  greenhouse: 'greenhouse.io', ashby: 'ashbyhq.com', devitjobs: 'devitjobs.com',
  habr: 'career.habr.com', djinni: 'djinni.co', weworkremotely: 'weworkremotely.com',
  lever: 'lever.co', smartrecruiters: 'smartrecruiters.com',
};
export function portalSite(source) {
  const s = source || 'hh';
  return PORTAL_SITES[s] || s;
}

/* Наборы состояний отклика. Единый источник — Python (chat.DISCARD_STATES / INVITED_STATES),
   инжектится как DISCARD_STATES_PY / INVITED_STATES_PY; хардкод ниже — фолбэк для офлайна
   и тестов.

   Раньше отказ определялся как `s.startsWith('DISCARD')`, и это НЕ то же самое, что в
   Python: `DISCARD_BY_APPLICANT` — НАШ отказ, а не работодателя, и Python исключает его из
   DISCARD_STATES намеренно. Карточка красилась красным «Отказ», хотя подпись рядом честно
   говорила «Вы отказались», а воронка ту же вакансию относила в «без исхода» (найдено
   аудитом 07.08.2026; дефект был латентным — таких откликов тогда ещё не набралось).
   «Приглашение» — работодатель проявил активность (не просто RESPONSE и не отказ). */
const DISCARD = new Set(
  (typeof DISCARD_STATES_PY !== 'undefined' && DISCARD_STATES_PY)
  || ['DISCARD', 'DISCARD_BY_EMPLOYER', 'DISCARD_VACANCY_CLOSED'],
);
const INVITED = new Set(
  (typeof INVITED_STATES_PY !== 'undefined' && INVITED_STATES_PY)
  || ['INVITATION', 'PHONE_INTERVIEW', 'INTERVIEW', 'ASSESSMENT', 'HIRED', 'CONSIDER'],
);

export const isDiscard = s => DISCARD.has(s);
export const isInvited = s => INVITED.has(s);

/* Троичное разбиение состояния отклика: приглашение / отказ / прочее. Одно на два места —
   `effectiveStatus` (какой из статусов двух аккаунтов показать) и `crmStats` (в какой счётчик
   воронки положить отклик): правило было выписано дважды и разъезжалось бы при правке. */
function stateKind(s) {
  return isInvited(s) ? 'invited' : isDiscard(s) ? 'rejected' : 'other';
}

/* ── Возраст среза ──────────────────────────────────────────────────────────────
   Сбор умеет отказывать МОЛЧА: санити-гейт (`hh.py::_degraded_source`) отменяет запись
   кеша целиком, если хоть один портал просел вдвое, — и это правильно, иначе блок одного
   источника затирал бы полный срез огрызком. Но отменённая запись видна только строкой
   ERROR в логе: лента и дашборд назавтра пересобираются из ЗАМОРОЖЕННОГО кеша и выглядят
   живыми. 16-19.08.2026 так простояло трое суток (himalayas 1913 против 26148 в базе);
   отклики встали на второй день, потому что пул кандидатов строится из того же кеша,
   и заметили это только вручную, по остановившемуся applied_log.jsonl.

   Возраст считается ЗДЕСЬ, от Date.now(), а не печётся при сборке: вкладка ленты живёт
   открытой сутками, и запечённое число врало бы ровно в том сценарии, ради которого всё
   затевается. Метка сбора и порог приезжают мостом из Python (COLLECTED_AT_PY —
   cache_meta.json::collected_at, STALE_HOURS_PY — config.STALE_CACHE_HOURS). */
const COLLECTED_AT = (typeof COLLECTED_AT_PY !== 'undefined') ? COLLECTED_AT_PY : null;
const STALE_HOURS = (typeof STALE_HOURS_PY !== 'undefined' && STALE_HOURS_PY) || 36;

/* Возраст среза, если он перевалил порог: {hours, at} — иначе null (баннера нет).
   Метки нет -> null: «не знаю, когда собрано» не повод пугать, это норма для file://
   без feed-data.js и для кеша от версии без метки. */
export function staleAge(collectedAt, staleHours, nowMs = Date.now()) {
  if (typeof collectedAt !== 'number' || !(collectedAt > 0)) return null;
  const hours = (nowMs / 1000 - collectedAt) / 3600;
  return hours >= staleHours ? { hours, at: new Date(collectedAt * 1000) } : null;
}

/* То же на инжектированных константах — точка вызова для main.js. */
export const staleNow = (nowMs = Date.now()) => staleAge(COLLECTED_AT, STALE_HOURS, nowMs);

/* ── Отчёт сбора: неполные данные ───────────────────────────────────────────────
   Возраст среза ловит ОДИН вид молчаливого отказа — «сбор не доехал до кеша». Второй вид
   им не ловится: кеш записан, метка свежая, но один-два портала отдали огрызок или упали,
   и их вакансии ПЕРЕНЕСЕНЫ из прошлого среза (`carried`). Санити-гейт такой прогон
   пропускает (если потеря не вдвое), и до 29.11.2026 это было видно только в
   logs/cron_collect.log. Отчёт `data/collect_run.json` (schema 1) приезжает мостом
   `COLLECT_STATUS_PY`; отчёта нет -> `{}` -> баннер ровно прежний, только про возраст. */
const COLLECT_STATUS = (typeof COLLECT_STATUS_PY !== 'undefined' && COLLECT_STATUS_PY) || {};

/* Источники, о которых сбор сообщил как о проблемных. Проблема — это НЕ «статус источника
   отличается от ok»: `disabled` значит «выключен в конфиге», а `skipped` — «кеш был свеж,
   собирать не пошли»; тревожить из-за них нельзя. Проблема: `degraded`/`failed`, перенос
   из прошлого среза (`carried > 0`) или непустая ошибка. Имя из `degraded` попадает в
   список даже без записи в `sources` — отчёт мог не донести детали, но факт потери назвал.
   Форма элемента — уже доменная для баннера: {name, status, fresh, carried, error}. */
export function degradedSources(report) {
  if (!report || typeof report !== 'object') return [];
  const per = (report.sources && typeof report.sources === 'object') ? report.sources : {};
  const named = new Set(
    Array.isArray(report.degraded) ? report.degraded.filter(n => typeof n === 'string') : [],
  );
  const out = [];
  for (const name of [...Object.keys(per), ...named]) {
    if (out.some(s => s.name === name)) continue;
    const s = per[name] || {};
    const status = typeof s.status === 'string' ? s.status : 'unknown';
    const carried = Number.isFinite(s.carried) ? s.carried : null;
    const error = (typeof s.error === 'string' && s.error) ? s.error : null;
    if (!named.has(name) && status !== 'degraded' && status !== 'failed'
        && !(carried > 0) && !error) continue;
    out.push({
      name,
      status,
      fresh: Number.isFinite(s.fresh) ? s.fresh : null,
      carried,
      error,
    });
  }
  return out;
}

/* Уведомление для баннера: возраст среза ИЛИ потери сбора. Ни того, ни другого -> null.
   Возраст остаётся в `hours`/`at` (контракт `staleAge` и `view.js::setStale` не меняются),
   источники добавляются полем `sources`; `status` — статус прогона из отчёта.
   Метка/порог — параметрами, как у `staleAge`: тест обязан проверять порог, не подсовывая
   глобалы в `feed-data.js`. */
export function collectNotice(nowMs = Date.now(), report = COLLECT_STATUS,
                              collectedAt = COLLECTED_AT, staleHours = STALE_HOURS) {
  const age = staleAge(collectedAt, staleHours, nowMs);
  const sources = degradedSources(report);
  if (!age && !sources.length) return null;
  return {
    hours: age ? age.hours : null,
    at: age ? age.at : null,
    status: (report && typeof report.status === 'string') ? report.status : null,
    sources,
  };
}

/* Отклик попадает в календарный диапазон [from, to] (границы — 'YYYY-MM-DD', пустые =
   без границы). Сравниваем ISO-даты как строки — они лексикографически упорядочены. */
export function appliedInRange(v, from, to) {
  if (!v.applied?.ts) return false;
  const d = v.applied.ts.slice(0, 10);
  if (from && d < from) return false;
  if (to && d > to) return false;
  return true;
}

/* Метка журнала -> миллисекунды эпохи; неразбираемая/пустая -> null. */
function tsMs(ts) {
  const t = Date.parse(ts || '');
  return Number.isNaN(t) ? null : t;
}

/* Журнал откликов -> {id: запись первого отклика} (самый РАННИЙ ts на вакансию).
   employer переносится из журнала: без него поиск по компании не находит «призраков»
   (01.08.2026 — чат с «Константинов Семен Павлович» не искался ни по одному фильтру).

   Сравниваем РАЗОБРАННЫЕ метки, а не ISO-строки (08.08.2026). В журнале сосуществуют
   смещения +04:00 (append_applied) и +03:00 (метки HH), а лексикографика их не учитывает:
   «09:30+03:00» (06:30Z) строкой меньше «10:00+04:00» (06:00Z), хотя реально позже.
   Неразбираемая метка не вытесняет разобранную — иначе мусор в журнале стал бы «первым». */
export function journalById(applied) {
  const byId = {};
  const accs = {};                               /* id -> Set(кодов аккаунтов, RFC-004) */
  const perAcc = {};                             /* id -> {account: РАННЯЯ запись этого аккаунта} */
  for (const e of applied || []) {
    if (!e?.id) continue;
    const acc = e.account || 'main';             /* легаси-строки без поля — основной аккаунт */
    if (!accs[e.id]) accs[e.id] = new Set();
    accs[e.id].add(acc);
    /* В записи только то, что кто-то читает: `ts`/`via` — дата и способ отклика на бейдже,
       `name`/`url`/`employer` — поля «призрака» (syntheticCard), `accounts`/`byAcct` — метка
       профиля и выборка под фильтром. `status` и `account` записи не читал никто. */
    const entry = { ts: e.ts, via: e.via, name: e.name, url: e.url, employer: e.employer };
    const cur = tsMs(e.ts);
    /* РАННЯЯ запись ПО КАЖДОМУ аккаунту (RFC-004): под фильтром профиля дата отклика и via —
       его, а не самого раннего среди всех (баг 16.09.2026: под acc2 показывалась дата main). */
    if (!perAcc[e.id]) perAcc[e.id] = {};
    const pa = perAcc[e.id];
    const pAcc = pa[acc];
    if (!(pAcc && (cur === null || (tsMs(pAcc.ts) !== null && cur >= tsMs(pAcc.ts))))) pa[acc] = entry;
    /* глобальная РАННЯЯ — для показа без фильтра и для «призраков» (прежнее поведение). */
    const prev = byId[e.id];
    if (prev && (cur === null || (tsMs(prev.ts) !== null && cur >= tsMs(prev.ts)))) continue;
    byId[e.id] = entry;
  }
  /* accounts — ОТСОРТИРОВАННЫЙ набор всех аккаунтов, откликнувшихся на вакансию: два элемента =
     конфликт «одна вакансия — два аккаунта», и его надо показать, а не прятать (RFC-004). */
  for (const id of Object.keys(byId)) { byId[id].accounts = [...accs[id]].sort(); byId[id].byAcct = perAcc[id]; }
  return byId;
}

/* Кандидаты под фильтром профиля: коды аккаунтов из byAcct, сужённые выбранными (пусто = все).
   Преамбула общая для `effectiveApplied`/`effectiveStatus`/`effectiveChat`: три копии одного
   «взять ключи, сузить фильтром» разъезжались бы при правке любой из них. */
function poolKeys(byAcct, filterSet) {
  if (!byAcct) return [];
  const codes = Object.keys(byAcct);
  return filterSet?.size ? codes.filter(c => filterSet.has(c)) : codes;
}

/* Эффективный ОТКЛИК (дата + via) для карточки под фильтром профиля (RFC-004). `byAcct` —
   {account: запись журнала} из journalById. Под фильтром берём РАННЮЮ запись среди выбранных
   профилей; без фильтра — среди всех (прежнее «первый отклик»). `accounts` (полный набор) всегда
   переносится: метка-конфликт на бейдже от фильтра не зависит. Ни один выбранный не откликался
   -> null (карточка под этим фильтром и не покажется — filterVacancies отсекает по accounts). */
export function effectiveApplied(byAcct, filterSet, accounts) {
  let best = null;
  for (const c of poolKeys(byAcct, filterSet)) {
    const e = byAcct[c];
    if (!best || (tsMs(e.ts) !== null && (tsMs(best.ts) === null || tsMs(e.ts) < tsMs(best.ts)))) best = e;
  }
  if (!best) return null;
  return { ...best, accounts: accounts || [...Object.keys(byAcct)].sort() };
}

/* Эффективный статус вакансии для показа на карточке (RFC-004). У вакансии, куда откликнулись
   оба аккаунта, статусы РАЗНЫЕ — берём статус того профиля, что в фильтре. `byAcct` —
   {account: state} (из /api/statuses), `filterSet` — выбранные профили (пусто = все).
   Несколько профилей с разными статусами -> приоритет: приглашение > отказ > прочее. */
export function effectiveStatus(byAcct, filterSet) {
  const states = poolKeys(byAcct, filterSet).map(c => byAcct[c]).filter(Boolean);
  const first = kind => states.find(s => stateKind(s) === kind);
  return first('invited') || first('rejected') || states[0] || null;
}

/* Эффективная ПЕРЕПИСКА (и её дата) для карточки под фильтром профиля (RFC-004). `byAcct` —
   {account: chatInfo} (из /api/chats). У вакансии с откликом от обоих чат и дата РАЗНЫЕ: под
   фильтром acc2 берём чат acc2, иначе на бейдже отказа светилась бы дата основного («отказ 19
   дней назад» от main). Пустой фильтр -> основной (носитель ленты, прежнее main-wins-поведение);
   при отсутствии основного среди кандидатов — первый по коду (детерминированно). */
export function effectiveChat(byAcct, filterSet) {
  const codes = poolKeys(byAcct, filterSet);
  if (!codes.length) return null;
  const pick = codes.includes('main') ? 'main' : codes.sort()[0];
  return byAcct[pick] || null;
}

/* Эффективное время ЖИВОГО ответа HR под фильтром профиля (RFC-004). Испечённый `hr_ts`
   собирается из чатов, а у вакансии с откликом от двух профилей ответы и их даты разные.
   Под фильтром берём только выбранный профиль; без фильтра — основной (носитель ленты),
   как `effectiveChat`; нет основного — первый по коду. `byAcct` — {account: ts}. */
export function effectiveHr(byAcct, filterSet) {
  const codes = poolKeys(byAcct, filterSet);
  if (!codes.length) return '';
  const pick = codes.includes('main') ? 'main' : codes.sort()[0];
  return byAcct[pick] || '';
}

/* Статистика откликов по аккаунтам и меткам (RFC-004): для сводки в ленте. Чистая.
   applied — журнал (строки с `id`,`account`), statusesByAcct — {vid: {account: state}}.
   Статус берётся ПО СВОЕМУ аккаунту (не общий): иначе отказ основного попадал бы в счётчик
   второго. «прочее» = отклик без терминального статуса или без синка. */
export function crmStats(applied, statusesByAcct) {
  const st = statusesByAcct || {};
  const byId = journalById(applied);
  const acc = {};
  const bump = (code, key) => {
    if (!acc[code]) acc[code] = { applied: 0, invited: 0, rejected: 0, other: 0 };
    const a = acc[code];
    a[key] += 1;
  };
  for (const [id, e] of Object.entries(byId)) {
    for (const code of e.accounts) {
      const s = st[id]?.[code];
      bump(code, 'applied'); bump(code, stateKind(s));
    }
  }
  return acc;
}

/* ── Панель профилей: A/B резюме, пульс аккаунта, «ждут ответа» (24.09.2026) ─────────────
   Отвечает на вопросы, которые владелец неделю задавал в чат: «какое резюме работает»,
   «отклики были? синк был? почему мало?», «кто мне написал». Всё чистое; время — в поясе `tz`
   (в браузере undefined = местный, в тестах — явный, чтобы CI в UTC не разъезжался). */

/* Отклик моложе — работодатель ещё не успел ответить; без отсечки свежий профиль проигрывал бы
   сравнение по долям только потому, что его отклики моложе. */
export const AB_MATURE_DAYS = 3;
/* Меньше откликов на профиль — разница долей в пару пунктов неотличима от случая. */
export const AB_THIN = 30;

/* Сравнение резюме за ОБЩИЙ период: {fromMs, toMs, thin, rows: {account: {applied, invited,
   rejected, other, invitedPct, rejectedPct}}} либо null — сравнивать нечего.

   Общий период — от первого отклика МЛАДШЕГО профиля до «сейчас минус AB_MATURE_DAYS». crmStats
   считает за всё время, а у основного это месяцы против недели второго — такие доли
   несопоставимы. Отклик профиля берётся по ЕГО ранней записи, статус — его собственный
   (у вакансии с откликом от обоих исходы разные, как в crmStats). null — профиль один, окно
   пустое или в нём у кого-то ноль зрелых откликов. */
export function abCompare(applied, statusesByAcct, nowMs = Date.now(), matureDays = AB_MATURE_DAYS) {
  const st = statusesByAcct || {};
  const first = {};                         /* account -> ms первого отклика */
  const own = {};                           /* account -> {id: ms РАННЕЙ записи этого аккаунта} */
  for (const e of applied || []) {
    const t = tsMs(e?.ts);
    if (!e?.id || t === null) continue;
    const acc = e.account || 'main';        /* легаси-строки — основной (как journalById) */
    if (first[acc] === undefined || t < first[acc]) first[acc] = t;
    if (!own[acc]) own[acc] = {};
    if (own[acc][e.id] === undefined || t < own[acc][e.id]) own[acc][e.id] = t;
  }
  const codes = Object.keys(first);
  if (codes.length < 2) return null;
  const fromMs = Math.max(...codes.map(c => first[c]));
  const toMs = nowMs - matureDays * 864e5;
  if (fromMs >= toMs) return null;
  const rows = {};
  for (const code of codes) {
    const r = { applied: 0, invited: 0, rejected: 0, other: 0 };
    for (const [id, t] of Object.entries(own[code])) {
      if (t < fromMs || t > toMs) continue;
      r.applied += 1;
      r[stateKind(st[id]?.[code])] += 1;
    }
    if (!r.applied) return null;
    rows[code] = { ...r, invitedPct: Math.round((100 * r.invited) / r.applied),
      rejectedPct: Math.round((100 * r.rejected) / r.applied) };
  }
  return { fromMs, toMs, thin: Object.values(rows).some(r => r.applied < AB_THIN), rows };
}

/* Форматтеры времени в поясе tz (кэш: Intl.DateTimeFormat дорогой, а панель перерисовывается
   каждые 5 минут и на каждую смену фильтра). */
const _fmts = new Map();
function fmtIn(tz, opts) {
  const key = `${tz || ''}|${JSON.stringify(opts)}`;
  if (!_fmts.has(key)) _fmts.set(key, new Intl.DateTimeFormat('ru-RU', { ...opts, timeZone: tz }));
  return _fmts.get(key);
}
const ddmm = (ms, tz) => fmtIn(tz, { day: '2-digit', month: '2-digit' }).format(ms);
const hhmm = (ms, tz) => fmtIn(tz, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).format(ms);
const dayOf = (ms, tz) => fmtIn(tz, { year: 'numeric', month: '2-digit', day: '2-digit' }).format(ms);
/* Сегодняшнее — только время; иное — с датой (иначе «синк 11:33» позавчера читается как свежий). */
const whenShort = (ms, nowMs, tz) =>
  (dayOf(ms, tz) === dayOf(nowMs, tz) ? hhmm(ms, tz) : `${ddmm(ms, tz)} ${hhmm(ms, tz)}`);

/* Подписи блока A/B: {head, lines, note}. Порядок строк — порядок `accounts` (/api/accounts). */
export function abText(ab, accounts, tz) {
  const head = `A/B · отклики ${ddmm(ab.fromMs, tz)}–${ddmm(ab.toMs, tz)}, старше ${AB_MATURE_DAYS} дн`;
  const lines = (accounts || []).filter(a => ab.rows[a.code]).map(a => {
    const r = ab.rows[a.code];
    return `${a.label}: ${r.applied} · 📩 ${r.invited} (${r.invitedPct}%) · ✖ ${r.rejected} (${r.rejectedPct}%)`;
  });
  const note = ab.thin ? `мало данных (<${AB_THIN} на профиль) — разница может быть случайной` : '';
  return { head, lines, note };
}

/* Строка состояния аккаунта из /api/accounts: «сегодня N · 24ч W/CAP [⏸ до …] · отклик … · синк …».
   Окно заполнено -> пауза до часа, когда HH снова примет отклик (`quota.window_free_at`): ровно
   в это упирается следующий слот, и без подсказки «почему не откликается» читалось как поломка.
   Сервер старой версии (нет полей пульса) -> '' — панель просто без строки. */
export function pulseLine(acc, nowMs = Date.now(), tz = undefined) {
  if (!acc || typeof acc.today !== 'number') return '';
  let win = `24ч ${acc.window24}/${acc.window_cap}`;
  const free = tsMs(acc.window_free_at);
  if (acc.window24 >= acc.window_cap && free !== null) win += ` ⏸ до ${whenShort(free, nowMs, tz)}`;
  const parts = [`сегодня ${acc.today}`, win];
  const la = tsMs(acc.last_applied);
  if (la !== null) parts.push(`отклик ${whenShort(la, nowMs, tz)}`);
  const ls = tsMs(acc.last_sync);
  if (ls !== null) parts.push(`синк ${whenShort(ls, nowMs, tz)}`);
  return parts.join(' · ');
}

/* Подпись свёрнутой выпадашки-мультивыбора («Язык», «Роль»): «все» / «Go, Rust» / «Go, Python +1».
   Порядок — порядок разметки (`ordered`), а не кликов: иначе подпись прыгала бы при каждом
   выборе. Больше двух имён строка не вмещает — остальное числом. */
export function pickSummary(selected, ordered) {
  const picked = (ordered || []).filter(v => selected?.has(v));
  if (!picked.length) return 'все';
  return picked.length <= 2 ? picked.join(', ') : `${picked.slice(0, 2).join(', ')} +${picked.length - 2}`;
}

/* «Живой человек ждёт ответа» по КАЖДОМУ профилю, независимо от фильтра профилей: чипы «Чаты»
   считают только выбранный профиль, и письмо второму резюме (у него нет автоответов) было видно,
   лишь если специально переключиться на него. Условие — то же, что у чипа «👤 Личные»
   (isPersonalChat), а не голый needs_reply: тот ложен только у отказа, и первая версия панели
   показала «💬 747» вперемешку с ботами и заглушками (живая лента, 24.09.2026). */
export function waitingByAccount(vacancies) {
  const out = {};
  for (const v of vacancies || []) {
    for (const [code, info] of Object.entries(v?.chatByAcct || {})) {
      if (isPersonalChat(info)) out[code] = (out[code] || 0) + 1;
    }
  }
  return out;
}

/* Время последнего ЖИВОГО ответа работодателя — ключ сортировки «Ответы HR».
   Приоритет у ЖИВОГО чата (`v.chat`, его подливает оверлей serve), и только потом
   `v.hr_ts`, испечённый при сборке ленты.

   Инцидент 10.08.2026. Владелец: под фильтром «С контактами» первым стоял «Сетевой инженер»
   с ответом в 09:25, а «Учитель кружка программирования» с ответом в 14:13 — самым свежим
   за день — оказался в середине списка. Причина не в сортировке: у него ПУСТОЙ `hr_ts`.
   Ключ печётся из чат-данных, СКАЧАННЫХ на момент сборки, а не из времени самого сообщения:
   лента собралась в 14:40, крон чата привёз этот ответ в 17:12. Оверлей serve обновляет
   `v.chat` (поэтому карточка и попадает в «С контактами», и показывает свежий текст), но
   `hr_ts` не трогает — так расходились «что видно в карточке» и «чем сортируем».
   Вторая половина того же дефекта — призраки (`syntheticCard`): у них `hr_ts` не
   проставлялся ВООБЩЕ, а чат-фильтры их показывают. Итого 9 карточек из 17 под
   «С контактами» шли без ключа.

   Бот исключён так же, как в `feed.py::_last_hr_replies`: автоответы приходят пачкой сразу
   после отклика и вытеснили бы живые ответы наверх. Последнее слово за нами (`sender` пуст)
   -> живого ключа нет, берём испечённый: наш собственный ответ поднимать вакансию не должен. */
export function hrReplyTime(v) {
  const c = v.chat;
  if (c?.sender && c.sender !== 'bot' && c.ts) return c.ts;
  return v.hr_ts || '';
}

/* Карточка-«призрак» для отклика на вакансию, которой нет в текущем сборе: поля неизвестны,
   кроме тех, что сохранил журнал (имя, ссылка, работодатель). Скрыта в общем списке
   (filterVacancies: _synthetic), видна в «Мои отклики» и под чат-фильтрами. */
export function syntheticCard(id, a = {}) {
  return {
    id, name: a.name || `Вакансия ${id}`, url: a.url || `https://hh.ru/vacancy/${id}`,
    employer: a.employer || '', city: '', techs: [], sal_from: null, sal_to: null,
    sal_mid: null, currency: '', exp: '', exp_id: '', emp_ids: [], schedule: '',
    remote_any: false, role: '',
    age: null, gap: null, fresh: 'unknown', resp: null, status: null, needs_form: false,
    hr_ts: '',                 /* ключ «Ответы HR» даёт живой чат (`hrReplyTime`), не сборка */
    form_dead: false, source: '', _synthetic: true, applied: a,
  };
}

/* Инфо для бейджа: подпись + цвет (отказ красный, приглашение зелёный, отклик серый). */
export function statusInfo(v) {
  const s = v.status;
  if (!s) return null;
  /* подложки затемнены до 4.5:1 с белым текстом бейджа (было 3.2–3.6 при 11px bold) */
  const color = isDiscard(s) ? '#DE3433' : isInvited(s) ? '#34863F' : '#717781';
  return { label: STATE_LABELS[s] || s, color };
}

/* Цвет ТЕЛА карточки: CRM-статус HH важнее ручной пометки (тот же приоритет, что у бейджа).
   Отказ красит карточку красной даже поверх ручного «откликнулся» — иначе отклонённая
   вакансия светится зелёной (пометка applied). '' = нет терминального CRM-статуса ->
   цвет ставит вызывающий по ручной пометке. */
export function cardColor(v) {
  if (isDiscard(v.status)) return 'rejected';
  if (isInvited(v.status)) return 'applied';
  return '';
}

/* Тон РАМКИ карточки. Отличается от cardColor тем, что учитывает полумёртвое бот-интервью:
   интервью проходят у бота в чужом мессенджере, а вакансия после этого обычно морозится.

   Приоритет: отказ -> бот-интервью -> приглашение -> ручная пометка. Жёлтое стоит ВЫШЕ
   зелёного не случайно: HH сам переводит такой отклик в INTERVIEW (проверено — у всех 24
   бот-интервью в ленте статус INTERVIEW), то есть «приглашение» здесь и ЕСТЬ приглашение
   бота, а не признак движения — зелёная рамка на нём врала. Отказ остаётся сильнее: это
   реальный терминальный исход. '' = тона нет, вызывающий красит по ручной пометке. */
export function cardTone(v) {
  if (isDiscard(v?.status)) return 'rejected';
  /* Мёртвая анкета = вакансию сняли с публикации: откликнуться нельзя, дёргать бессмысленно
     до переоткрытия. Это не отказ работодателя, поэтому не красный, а синий «фриз».
     Отбор такие вакансии пропускает (form_status.py::skippable_form_ids) и сам вернёт их
     в оборот, если HH переопубликует. */
  if (v?.form_dead) return 'frozen';
  if (isBotInterview(v?.chat)) return 'botiv';
  return cardColor(v);
}

/* Итог «ручная отметка против CRM-статуса» — ОДНА реализация на всю ленту. Правило было
   выписано в двух местах — `view.js::applyStatuses` (цвет тела и рамки при рендере) и
   `main.js::setStatus` (то же при клике по кнопке ✓/✕), — и копии расходились: правка одной
   половины не доезжала до другой, поэтому карточка сразу после клика и после перезагрузки
   выглядела по-разному. `mark` — значение кнопки ✓/✕ или null; пустой CRM-ответ оставляет
   выбор за ручной отметкой, терминальный статус HH её перебивает (`cardColor`/`cardTone`). */
export function cardPaint(v, mark) {
  return { status: cardColor(v) || mark || null, tone: cardTone(v) || mark || null };
}

/* «Зарплатный фильтр включён» — одно правило на счётчик свёрнутой панели и на саму
   фильтрацию: раньше оно было выписано дважды и расходилось на незаполненном ползунке
   (`f.maxSal != null && f.salMax != null` против прямого сравнения) — выдача резалась, а
   бейдж фильтров молчал. Ширина по умолчанию (`maxSal === salMax`, весь диапазон слайдера)
   фильтром не считается: она ничего не режет. */
export function isSalaryFilterOn(f) {
  return (f.minSal || 0) > 0
    || (f.maxSal != null && f.salMax != null && f.maxSal < f.salMax);
}

/* «Выбран хотя бы один профиль» — то же правило и для счётчика, и для фильтрации (счётчик
   звал size(f.accountFilter), фильтр — (f.accountFilter?.size || 0)). */
export function isAccountFilterOn(f) {
  return (f.accountFilter?.size || 0) > 0;
}

/* «Скрыть откликнутые» действует только вне режима «Мои»: там выдача уже состоит из
   откликов, и флаг обнулил бы её (кнопка disabled, см. main.js). Одно правило на фильтр,
   счётчик активных групп и ре-рендер после ручной метки (`main.js::setStatus`): раньше
   последний жил отдельно и карточка оставалась на экране до следующего фильтра (P2.4). */
export function isHideAppliedOn(f = {}) {
  return !!f.hideApplied && (f.status || 'all') !== 'mine';
}

/* ── Сохранённые наборы фильтров (IDEA.1) ─────────────────────────────────────────────
   Снимок — только JSON-совместимые значения: Set уходит массивом, чтобы подборка пережила
   `localStorage` и перезапуск. `v` — версия схемы: старый снимок без неё не применяем,
   иначе тихо восстановили бы чужие/битые поля. */
const FILTER_SET_KEYS = ['langs', 'roles', 'exps', 'emps', 'countries', 'accountFilter'];
const FILTER_LIST_KEYS = ['displayCurs', 'search'];
const FILTER_BOOL_KEYS = ['showNonIt', 'hideApplied', 'cityExact', 'matchSort', 'resumeOnly', 'newOnly'];
const FILTER_NUM_KEYS = ['minSal', 'maxSal', 'salMax'];
const FILTER_STR_KEYS = ['city', 'schedule', 'status', 'source', 'dateFrom', 'dateTo', 'sort', 'chatFilter'];

export function snapshotFilters(f = {}) {
  const out = { v: 1 };
  for (const k of FILTER_SET_KEYS) out[k] = [...(f[k] || [])].map(String);
  for (const k of FILTER_LIST_KEYS) out[k] = [...(f[k] || [])].map(String);
  for (const k of FILTER_NUM_KEYS) out[k] = Number(f[k]) || 0;
  for (const k of FILTER_BOOL_KEYS) out[k] = !!f[k];
  for (const k of FILTER_STR_KEYS) out[k] = String(f[k] ?? '');
  return out;
}

/* Снимок -> patch Store. Возвращает null, если схема/тип поля не те, а не «примерно
   восстановленный» набор: подборка с потерянным полем молча показала бы не ту выдачу. */
export function filtersFromSnapshot(raw) {
  if (!raw || typeof raw !== 'object' || raw.v !== 1) return null;
  const out = {};
  for (const k of FILTER_SET_KEYS) {
    if (raw[k] === undefined) { out[k] = new Set(); continue; }
    if (!Array.isArray(raw[k])) return null;
    out[k] = new Set(raw[k].map(String));
  }
  for (const k of FILTER_LIST_KEYS) {
    if (raw[k] === undefined) { out[k] = []; continue; }
    if (!Array.isArray(raw[k])) return null;
    out[k] = raw[k].map(String);
  }
  for (const k of FILTER_NUM_KEYS) {
    if (raw[k] === undefined) continue;
    if (typeof raw[k] !== 'number' || !Number.isFinite(raw[k])) return null;
    out[k] = raw[k];
  }
  for (const k of FILTER_BOOL_KEYS) {
    if (raw[k] === undefined) { out[k] = false; continue; }
    if (typeof raw[k] !== 'boolean') return null;
    out[k] = raw[k];
  }
  for (const k of FILTER_STR_KEYS) {
    if (raw[k] === undefined) { out[k] = ''; continue; }
    if (typeof raw[k] !== 'string') return null;
    out[k] = raw[k];
  }
  return out;
}

/* Сколько ГРУПП фильтров сейчас отклонено от значения по умолчанию. Нужен свёрнутой панели:
   иначе легко забыть, что выдача урезана невидимыми фильтрами. Считаются именно группы, а не
   отдельные пилюли — «три языка» это один активный фильтр. Сортировка, валюта показа и
   сортировка по совпадению не считаются: они не режут набор, а только меняют порядок. */
export function countActiveFilters(f = {}) {
  const size = s => (s && typeof s.size === 'number' ? s.size : 0);
  return [
    size(f.langs) > 0,
    size(f.roles) > 0,
    size(f.exps) > 0,
    size(f.emps) > 0,
    size(f.countries) > 0,
    !!f.newOnly,
    !!(f.city || '').trim(),
    !!(f.search || []).length,
    (f.schedule || 'all') !== 'all',
    (f.status || 'all') !== 'all',
    (f.source || 'all') !== 'all',
    !!f.chatFilter,
    isAccountFilterOn(f),
    !!f.resumeOnly,
    !!f.showNonIt,
    !!(f.dateFrom || f.dateTo),
    isSalaryFilterOn(f),
    isHideAppliedOn(f),
  ].filter(Boolean).length;
}

/* Совпадение города. Выбор из списка (`exact`) — строгое равенство; набранный вручную
   фрагмент — подстрока, поэтому «сан» находит Санкт-Петербург. Разделение нужно потому,
   что подстрока на точном выборе тянула бы лишнее: «Москва» -> ещё и «Московский». */
export function cityMatches(city, query, exact = false) {
  const q = (query || '').trim().toLowerCase();
  if (!q) return true;
  const c = (city || '').toLowerCase();
  return exact ? c === q : c.includes(q);
}

/* Города для подсказки в фильтре — только те, что реально есть у выбранного портала.
   Общий список по всем источникам подмешивал к hh города talanto/ATS (Aachen, AU-Sydney),
   выбрать их при фильтре hh было нельзя: получался ноль. */
export function citiesForSource(vacancies, source = 'all') {
  const cities = new Set();
  for (const v of vacancies) {
    if (!v.city) continue;
    if (source && source !== 'all' && v.source !== source) continue;
    cities.add(v.city);
  }
  return [...cities].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
}

/* Компаратор «пустые в конец» — одна фабрика на три ключа сортировки, где правило было
   выписано трижды (зарплата, дата появления вакансии, ответ HR). `pick` достаёт ключ записи,
   `cmp` сравнивает два НЕПУСТЫХ ключа. Пусто — это `null`/`undefined` или '', но НЕ валидный
   ноль: `age: 0` значит «вакансия сегодня» и обязан идти первым у свежих, поэтому проверка
   именно `x == null || x === ''`, а не `!x` (с `!x` сегодняшняя вакансия уезжала бы в хвост
   к «без даты»). Записи с ключом фабрика не переставляет: пустые только уходят за них. */
const emptyLast = (pick, cmp) => (a, b) => {
  const x = pick(a), y = pick(b);
  const ex = x == null || x === '', ey = y == null || y === '';
  if (ex || ey) return ex && ey ? 0 : (ex ? 1 : -1);
  return cmp(x, y);
};

/* Фильтрация + сортировка — чистая: (вакансии, состояние фильтров) -> массив. */
export function filterVacancies(vacancies, f) {
  /* Режим «Мои отклики» (status='mine') — НЕ отдельный вид, а ЛУПА: ограничивает выдачу твоими
     откликами в календарном диапазоне (проверка appliedInRange ниже) и КОМПОНУЕТСЯ с остальными
     фильтрами и сортировкой — зарплата, свежие/старые/ответы HR работают поверх (жалоба
     владельца 16.09.2026: под «Показать (N)» фильтры и сортировка не действовали). Без явной
     сортировки — по дате отклика ↓ (в конце функции). Синтетические (призраки) в этом режиме
     показываются: это журнал откликов и по выпавшим из выдачи вакансиям. */

  /* Валюта показа — ОДНО выражение на функцию: из неё считается зарплатный ключ и для фильтра,
     и для сортировки (выражение стояло дважды). Валют показа может быть НЕСКОЛЬКО (мультивыбор
     23.09.2026), но вилки сравниваются в ОДНОЙ — берём первую выбранную; тем же числом
     считается шкала зарплатного ползунка (`main.js::rescaleSalary`). Ключ мемоизируется в Map:
     `comparableSalary` резолвит валюту, а компаратор звал его на КАЖДОЕ сравнение — O(n log n)
     резолвов вместо O(n); рядом `pct` для `resumeMatch` считается так же. Заполняется по
     требованию: без зарплатного фильтра и без сортировки по зарплате (`date_new`/`reply_new`
     уходят раньше) резолвить нечего. */
  const dispCur = (f.displayCurs?.length ? f.displayCurs : ['RUB'])[0];
  const salMid = new Map();
  const midOf = v => {
    if (!salMid.has(v)) salMid.set(v, comparableSalary(v, dispCur));
    return salMid.get(v);
  };
  const salOn = isSalaryFilterOn(f);
  const salDir = f.sort === 'desc' ? -1 : f.sort === 'asc' ? 1 : 0;
  const salCmp = emptyLast(midOf, (x, y) => salDir * (x - y));

  /* Выбираем представителя из прошедших фильтры, а не из всей группы:
     иначе при выборе младшего портала пользователь не видел бы его вакансий.
     В CRM отдельные публикации — отдельные дела: такие записи не сворачиваем. */
  const group = f.groupDuplicates && f.source === 'all' && f.status === 'all'
    && !f.chatFilter && !isAccountFilterOn(f);
  const representatives = group ? new Map() : null;
  const filtered = vacancies.filter(v => {
    /* карточки-«призраки» (отклик на выпавшую из выдачи вакансию): в общем списке скрыты,
       но показываем в чат-фильтрах — по ним висят живые чаты, на которые надо ответить.

       Сортировка «Ответы HR» — второе исключение (10.08.2026): включая её, человек просит
       «покажи, где ответили», а шесть вакансий с ответами оставались невидимыми, пока он не
       догадается добавить ещё и чат-фильтр. Показываем ТОЛЬКО призраков С ОТВЕТОМ: без
       этого условия в выдачу высыпался бы весь журнал откликов по выпавшим вакансиям,
       и они пустым ключом осели бы в хвосте — шум вместо ответов. */
    const accSel = isAccountFilterOn(f);
    const mineMode = f.status === 'mine';
    if (v._synthetic && !f.chatFilter && !accSel && !mineMode
        && !(f.sort === 'reply_new' && hrReplyTime(v))) return false;
    /* «Мои отклики»: ограничить выдачу откликами в календарном диапазоне (лупа, RFC-004).
       appliedInRange смотрит v.applied.ts — уже ПО выбранному профилю (effectiveApplied). */
    if (mineMode && !appliedInRange(v, f.dateFrom, f.dateTo)) return false;
    /* «Скрыть откликнутые» — ОБРАТНЫЙ режим к «Мои», но не зеркало статуса:
       скрываем и запись журнала, и ручную метку «Отклик». В mine флаг игнорируется:
       там уже отобраны только отклики, и иначе выдача стала бы пустой. */
    if (isHideAppliedOn(f)
        && (v.applied?.ts || (f.marks || {})[v.id] === 'applied')) return false;
    /* фильтр по аккаунтам (RFC-004, мультиселект профилей): вакансия проходит, если на неё
       откликался ХОТЬ ОДИН выбранный аккаунт; призракам это разрешает показ (их смысл — журнал) */
    if (accSel && !(v.applied?.accounts || []).some(c => f.accountFilter.has(c))) return false;
    if (f.search.length) {
      const hay = (`${v.name} ${v.employer || ''}`).toLowerCase();
      if (!f.search.every(t => hay.includes(t))) return false;
    }
    /* «Новые с прошлого визита» (IDEA.2): флаг ставит bootstrap по снимку прошлого
       визита из localStorage; перенесённые из кеша записи были в прошлом снимке и сюда
       не попадают. Призракам `_new` не ставится вовсе. */
    if (f.newOnly && !v._new) return false;
    if (f.resumeOnly && !matchesResume(v)) return false;
    /* Совпадение (matchSort/resumeOnly): гост-вакансии (>60 дней, переопубликованные) —
       мёртвые, не должны светиться как высокий матч. Отсеиваем их из режима совпадения. */
    if ((f.matchSort || f.resumeOnly) && v.fresh === 'ghost') return false;
    if (!f.showNonIt && v.role === 'Не-IT') return false;          /* по умолчанию не-IT скрыты */
    if (f.roles.size > 0 && !f.roles.has(v.role)) return false;    /* фильтр по роли (чипы) */
    if (f.langs.size > 0 && !v.techs.some(t => f.langs.has(t))) return false;
    /* чипы опыта несут доменный КОД грейда (шаблон рендерит их из EXP_LABELS), карточка —
       exp_id; сравнение по подписи ломалось бы от переименования в EXP_LABELS */
    if (f.exps.size > 0 && !f.exps.has(v.exp_id)) return false;
    /* Оформление: карточка несёт СПИСОК форм (вакансия бывает «по ТК или как самозанятый»),
       поэтому совпадение — по пересечению, а не по равенству. Пустой список = форма в тексте
       не названа, и ловит его чип с пустым кодом (views/feed.py::EMP_UNKNOWN). */
    if (f.emps.size > 0) {
      const ids = v.emp_ids || [];
      if (!(ids.length ? ids.some(e => f.emps.has(e)) : f.emps.has(''))) return false;
    }
    if (salOn) {
      const mid = midOf(v);
      if (mid === null) {
        if (f.minSal > 0) return false;
      } else if (mid < f.minSal || mid > f.maxSal) {
        return false;
      }
    }
    if (f.source && f.source !== 'all' && v.source !== f.source) return false;  /* портал-источник */
    /* Страна/регион найма: OR внутри выбранных, AND с остальными. Пустой код — «Не указано»;
       карточка без стран не проходит фильтр по конкретной стране. */
    if (f.countries?.size) {
      const cs = v.countries || [];
      const hit = cs.length ? cs.some(c => f.countries.has(c)) : f.countries.has('');
      if (!hit) return false;
    }
    if (f.city && !cityMatches(v.city, f.city, f.cityExact)) return false;
    /* «Удалённо»/«Офис» — по домену (`isRemoteLike` = remote + гибрид), а не по литералу
       'remote': иначе flexible попадал в офисный бакет, а отчёты считали его удалёнкой */
    if (f.schedule === 'remote' && !isRemoteLike(v.schedule)) return false;
    if (f.schedule === 'office' && isRemoteLike(v.schedule)) return false;
    /* Статус отклика (API): all | invited | discard | response | form */
    if (f.status === 'invited' && !isInvited(v.status)) return false;
    if (f.status === 'discard' && !isDiscard(v.status)) return false;
    if (f.status === 'response' && v.status !== 'RESPONSE') return false;
    if (f.status === 'form' && !v.needs_form) return false;
    /* переписка: 'wait' — работодатель написал последним; 'manual' — вопрос,
       который бот отвечать не должен (деньги/переезд) */
    if (f.chatFilter === 'wait' && !v.chat?.needs_reply) return false;
    if (f.chatFilter === 'manual' && !v.chat?.manual_only) return false;
    /* 'personal' — живой человек И чат открыт для ответа: реальный список дел,
       без шаблонной рассылки, без чатов, куда HH писать не даст, и БЕЗ фризов
       (заглушка «резюме получено, свяжемся» и бот-интервью в чужом мессенджере —
       диалога там нет). Условие — `isPersonalChat`: им же считается бейдж группы. */
    if (f.chatFilter === 'personal' && !isPersonalChat(v.chat)) return false;
    /* 'contact' — рекрутёр оставил телефон/телеграм в переписке (независимо от needs_reply:
       контакт ценен и после нашего ответа) */
    if (f.chatFilter === 'contact' && !v.chat?.contact) return false;
    if (representatives && v._duplicate) {
      const { ids } = v._duplicate;
      const key = ids[0];
      const previous = representatives.get(key);
      if (v.applied || v.status || v.chat || v.needs_form || f.marks?.[v.id]) {
        representatives.set(key, null); // все участники с собственным статусом останутся видимы
      } else if (previous === undefined || (previous && ids.indexOf(v.id) < ids.indexOf(previous.id))) {
        representatives.set(key, v);
      }
    }
    return true;
  });

  if (representatives?.size) {
    let kept = 0;
    for (const v of filtered) {
      if (v._duplicate) {
        const chosen = representatives.get(v._duplicate.ids[0]);
        if (chosen ? chosen !== v : !(v.applied || v.status || v.chat || v.needs_form || f.marks?.[v.id])) continue;
      }
      filtered[kept++] = v;
    }
    filtered.length = kept;
  }

  /* Сортировка по дате появления вакансии (age = дней с создания; без даты -> в конец).
     date_new — свежие первыми (малый age), date_old — старые первыми. Самостоятельный ключ. */
  if (f.sort === 'date_new' || f.sort === 'date_old') {
    const dir = f.sort === 'date_new' ? 1 : -1;
    filtered.sort(emptyLast(v => v.age, (x, y) => dir * (x - y)));
    return filtered;
  }

  /* Сортировка по ответу HR: сверху те, где работодатель написал ЖИВОЙ ответ позже всех.
     Отдельный ключ от date_new — та смотрит на дату публикации вакансии, поэтому ответ по
     старой вакансии тонул внизу и его можно было не заметить. Без ответа -> в конец. */
  if (f.sort === 'reply_new') {
    /* ISO-8601 -> лексикографика = хронология, поэтому свежий ответ идёт первым */
    filtered.sort(emptyLast(hrReplyTime, (x, y) => y.localeCompare(x)));
    return filtered;
  }

  const wantMatch = f.matchSort || (f.sort === 'none' && f.resumeOnly);

  /* Составная сортировка: % совпадения — ОСНОВНОЙ ключ (matchSort), зарплата — ВТОРИЧНЫЙ
     (или единственный, если совпадение выключено). Можно врубить вместе. `pct` кэшируем
     по вакансии — resumeMatch раз на запись, а не на каждое сравнение. */
  if (wantMatch) {
    const pct = new Map();
    for (const v of filtered) pct.set(v, resumeMatch(v).pct);
    filtered.sort((a, b) => (pct.get(b) - pct.get(a)) || (salDir ? salCmp(a, b) : 0));
  } else if (salDir) {
    filtered.sort(salCmp);
  } else if (f.status === 'mine') {
    /* «Мои отклики» без явной сортировки — по дате отклика ↓ (свежие отклики первыми). */
    filtered.sort((a, b) => (b.applied?.ts || '').localeCompare(a.applied?.ts || ''));
  }
  return filtered;
}
