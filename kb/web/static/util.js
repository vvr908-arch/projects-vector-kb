// Общие утилиты и состояние интерфейса.
// Модуль без зависимостей: его импортируют app.js, chat.js и tree.js,
// поэтому здесь не должно быть импортов, иначе получится цикл.

export const $ = (s) => document.querySelector(s);
export const $$ = (s) => Array.from(document.querySelectorAll(s));

export const state = {
  mode: 'frags',            // frags | ask
  sources: [],              // [{source, docs, chunks, with_fr}]
  selected: new Set(),      // имена выбранных корпусов
  project: null,            // ключ проекта или '*'
  k: 5,
  from: '',
  to: '',
  author: '',               // участник / отправитель
  authorRole: '',           // '' | 'author' (свои реплики) | 'member' (участие)
  onlyAtt: false,           // только фрагменты с вложениями
  aiSearch: false,          // «ИИ-поиск»: аспекты исследования определяет модель по смыслу
  lang: '',                 // язык синтеза: код из /api/settings/synth ('' — ещё не загружен)
  translateQuotes: false,   // переводить цитаты источников на язык синтеза
  synthLangs: [],           // варианты для селекта: [{code, label}]
  chat: '',                 // doc_id выбранного чата Telegram ('' — все)
  section: '',              // путь раздела Confluence ('' — все разделы)
  under: new Set(),         // единый фильтр подчинённых: 'chat:<id>' | 'section:<путь>' | 'doc:<page_id>' | 'file:<doc_id>'
  docs: new Map(),          // отбор по документам дерева: 'источникключ' → {source, docId, title}
  last: null,               // последний ответ: {query, hits, ask}
  highlight: '',            // текст активного поиска/фильтра — по нему подсвечиваются совпадения в чанке
  treeSource: null,         // раскрытый корпус в дереве
  ready: false
};

export const SOURCE_LABELS = {
  chtz: 'ЧТЗ',
  pmi: 'ПМИ',
  master: 'Мастер-файл',
  confluence: 'Confluence',
  chat: 'Чаты (Telegram)',
  email: 'Почта',
  email_thread: 'Цепочки писем',
  meeting: 'Встречи и демонстрации',
  xlsx: 'Excel · реестры',
  modeling: 'Моделирование',
  project: 'Проектные артефакты'
};

// Пользовательские источники (реестр) приходят с сервера: их читаемые названия
// регистрируются при загрузке панели, иначе в дереве и чипах торчал бы slug.
const customLabels = new Map();

export function registerSourceLabels(items) {
  (items || []).forEach((item) => {
    // системные корпуса (chat, email, pmi…) уже названы в SOURCE_LABELS, их slug-имя
    // из реестра перекрыло бы читаемую подпись
    if (!item || !item.slug || !item.name) return;
    if (item.kind === 'system' || SOURCE_LABELS[item.slug]) return;
    customLabels.set(item.slug, item.name);
  });
}

export const sourceLabel = (s) => {
  // источник Confluence — пространство: `confluence:PROJ` → «Confluence · PROJ».
  // Страница-реестр — отдельный источник `confluence:SPACE:PAGEID`; её читаемое имя
  // приходит в поле label из /api/sources, здесь — безопасный фоллбэк.
  const raw = String(s || '');
  if (customLabels.has(raw)) return customLabels.get(raw);
  const m2 = raw.match(/^confluence:([^:]+):(\d+)$/);
  if (m2) return 'Confluence · таблица ' + m2[2];
  const m = raw.match(/^confluence:(.+)$/);
  if (m) return 'Confluence · ' + m[1];
  return SOURCE_LABELS[s] || raw || '—';
};

// Короткая подпись для чипов фильтра: у источников, чьё имя собрано как
// «01 Методические рекомендации · 01.3 Российские фонды», в плашку идёт только
// нижний уровень — иначе строка фильтров не влезает в экран. Полное имя остаётся
// в подсказке (title) и в дереве. (sourceShort занят сокращёнными кодами ниже.)
export const sourceLeaf = (item) => {
  const full = String((item && (item.label || item.name)) || sourceLabel(item && item.source) || '');
  const parts = full.split(/\s+·\s+/);
  return parts.length > 1 ? parts[parts.length - 1] : full;
};

// Алфавитный порядок источников (естественный: 2 раньше 10, «ё» рядом с «е»).
export const sourceSort = (a, b) => {
  const name = (x) => String((x && (x.label || x.name)) || sourceLabel(x && x.source) || '');
  return name(a).localeCompare(name(b), 'ru', { numeric: true, sensitivity: 'base' });
};

export const SOURCE_SHORT = {
  chtz: 'ЧТЗ', pmi: 'ПМИ', master: 'МАСТЕР', confluence: 'CONF', chat: 'ЧАТ',
  email: 'ПОЧТА', email_thread: 'ПОЧТА·Ц', meeting: 'ВСТРЕЧА',
  xlsx: 'XLSX', modeling: 'МОДЕЛЬ', project: 'ПРОЕКТ'
};
export const sourceShort = (s) => {
  const raw = String(s || '');
  if (raw.startsWith('confluence:')) return 'CONF';
  if (customLabels.has(raw)) return customLabels.get(raw).toUpperCase().slice(0, 14);
  return SOURCE_SHORT[s] || raw.toUpperCase();
};

// ------------------------------------------------ отбор по конкретным документам
// Документ задаётся парой «источник + ключ узла дерева»: у книг ПМИ/Excel ключ — файл,
// у почты — цепочка писем, у остальных — doc_id. Пара нужна потому, что одинаковые
// имена встречаются в разных корпусах. Разделитель — : в именах он не встречается,
// а URLSearchParams кодирует его сам.
export const DOC_SEP = '';
export const docPickKey = (source, docId) =>
  String(source || '') + DOC_SEP + String(docId == null ? '' : docId);
export const docPicked = (source, docId) => state.docs.has(docPickKey(source, docId));
export const docPickTitle = (key) => {
  const it = state.docs.get(key);
  return it ? (it.title || it.docId) : String(key).split(DOC_SEP).pop();
};
// Переключить документ в отборе. Возвращает true, если он ТЕПЕРЬ выбран.
export function docPick(source, docId, title) {
  const key = docPickKey(source, docId);
  if (state.docs.has(key)) { state.docs.delete(key); return false; }
  state.docs.set(key, { source: String(source || ''), docId: String(docId == null ? '' : docId),
                        title: String(title || '') });
  return true;
}
// Заголовок документа мог измениться (переименование) — обновляем подпись в отборе
export function docRetitle(source, docId, title) {
  const key = docPickKey(source, docId);
  const it = state.docs.get(key);
  if (it) state.docs.set(key, { ...it, title: String(title || '') });
}

export function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
}

export function escapeHtml(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

// Служебные слова: в запросе «как загрузить из ТИС» подсвечивать «как» во всём тексте
// бессмысленно — оно есть в каждом фрагменте. Английский список обязателен отдельно:
// вопрос «what is the authors' approach…» иначе подсвечивал каждый «the» в документе
// (11 маркеров на экран), и подсветка переставала что-либо значить.
const STOP_WORDS = new Set(['как', 'что', 'для', 'или', 'при', 'это', 'все', 'всё', 'чем',
  'без', 'под', 'над', 'про', 'где', 'так', 'уже', 'ещё', 'его', 'её', 'они', 'она', 'оно',
  'тот', 'эта', 'эти', 'этот', 'ли', 'бы', 'же', 'если', 'когда', 'нужно', 'надо',
  // английские артикли, предлоги, союзы, местоимения и вспомогательные глаголы
  'the', 'a', 'an', 'and', 'or', 'of', 'to', 'in', 'on', 'at', 'by', 'for', 'with',
  'from', 'into', 'over', 'about', 'as', 'than', 'then', 'so', 'such', 'not', 'no',
  'but', 'if', 'is', 'are', 'was', 'were', 'be', 'been', 'being', 'am', 'do', 'does',
  'did', 'done', 'have', 'has', 'had', 'will', 'would', 'shall', 'should', 'can',
  'could', 'may', 'might', 'must', 'it', 'its', 'they', 'their', 'them', 'this',
  'that', 'these', 'those', 'there', 'here', 'what', 'which', 'who', 'whom', 'whose',
  'how', 'why', 'when', 'where', 'we', 'our', 'us', 'you', 'your', 'i', 'me', 'my',
  'he', 'she', 'his', 'her', 'him', 'all', 'any', 'some', 'more', 'most', 'other',
  'only', 'own', 'same', 'too', 'very', 'just', 'also', 'both', 'each', 'between',
  'through', 'during', 'before', 'after', 'above', 'below', 'under', 'again',
  'further', 'once', 'because', 'while', 'however', 'therefore']);

// Значимые слова запроса/фильтра: по ним подсвечиваются совпадения в тексте фрагмента
// (в TUI то же самое делает reverse bold). Токен — буквы/цифры, внутри допустимы точка
// и дефис: код «КАЗ.07» и «ПРД173» — одно слово, а не «КАЗ» + «07». Служебные слова
// и всё короче трёх знаков отбрасываем, иначе подсветка заливает половину текста.
const TOKEN_RE = /[0-9A-Za-zА-Яа-яЁё]+(?:[.\-][0-9A-Za-zА-Яа-яЁё]+)*/g;

export function queryWords(text) {
  const words = (String(text || '').match(TOKEN_RE) || [])
    .map((w) => w.toLowerCase())
    .filter((w) => w.length >= 3 && !STOP_WORDS.has(w));
  return Array.from(new Set(words))
    .sort((a, b) => b.length - a.length);   // длинные первыми: «спецификация» раньше «спец»
}

// Текст с подсветкой слов запроса → безопасный HTML (для innerHTML).
// Возвращает уже экранированную строку, поэтому вставлять только как разметку.
// Код с цифрами/точкой («КАЗ.07») ищется целиком как есть — фильтр ленты это подстрока,
// и подсвечивать в нём один «КАЗ» бессмысленно. Короткие слова (3–4 знака: «ТИС», «ПМИ») —
// целым словом, иначе они цепляют полслова в соседних. Длинные — по основе без окончания:
// иначе русская морфология не даёт совпадения («спецификация» ≠ «спецификации»).
export function highlightHtml(text, query) {
  const src = String(text == null ? '' : text);
  const words = queryWords(query);
  if (!words.length || !src) return escapeHtml(src);
  // экранирование под регулярку без класса с квадратными скобками: спецсимволы
  // получают обратную косую, остальные остаются как есть
  const ESC_CHARS = '.*+?^$(){}|[]\\';
  const esc = (w) => Array.from(w)
    .map((ch) => (ESC_CHARS.includes(ch) ? '\\' + ch : ch)).join('');
  // русская основа: отрезаем окончание, иначе «спецификация» ≠ «спецификации»
  const ruStem = (w) => (w.length <= 4 ? w : w.length <= 6 ? w.slice(0, -1) : w.slice(0, -2));
  // английская основа: proxies → proxy, approaches → approach, authors → author
  const enStem = (w) => {
    if (/ies$/.test(w) && w.length > 4) return w.slice(0, -3) + 'y';
    if (/(ches|shes|sses|xes|zes)$/.test(w)) return w.slice(0, -2);
    if (/s$/.test(w) && !/ss$/.test(w) && w.length > 3) return w.slice(0, -1);
    return w;
  };
  const pattern = (w) => {
    // код: целиком как есть; «(?![.]?[0-9])» не даёт «КАЗ.07» подсветить внутри «КАЗ.07.1»
    // (в строковом литерале JS «\d» превращается в «d» — пишем классы без обратной косой)
    if (/[0-9.\-]/.test(w)) return esc(w) + (/[0-9]$/.test(w) ? '(?![.]?[0-9])' : '');
    // английские слова: сама форма и основа без окончания (proxies|proxy),
    // иначе «proxies» не подсвечивалось бы основой «proxy»
    if (/^[a-z]+$/.test(w)) {
      const forms = Array.from(new Set([w, enStem(w)])).sort((a, b) => b.length - a.length);
      return forms.map((f) => (f.length <= 3
        ? '(?<![A-Za-z])' + esc(f) + '(?![A-Za-z])'
        : esc(f))).join('|');
    }
    if (w.length <= 4) return '(?<![0-9A-Za-zА-Яа-яЁё_])' + esc(w) + '(?![0-9A-Za-zА-Яа-яЁё_])';
    return esc(ruStem(w));
  };
  const re = new RegExp('(' + words.map(pattern).join('|') + ')', 'gi');
  return src.split(re)
    .map((part, i) => (i % 2 ? `<mark class="hl">${escapeHtml(part)}</mark>` : escapeHtml(part)))
    .join('');
}

export async function api(path, opts) {
  // один повтор: сервер на localhost может быть занят прогревом или сборкой,
  // и тогда браузер отдаёт «Failed to fetch» без HTTP-статуса
  for (let attempt = 0; attempt < 2; attempt++) {
    let res;
    try {
      res = await fetch(path, opts);
    } catch (e) {
      if (attempt === 0) {
        await new Promise((r) => setTimeout(r, 350));
        continue;
      }
      throw new Error('сервер не отвечает — проверьте, что запущен python -m kb.web');
    }
    let body = null;
    try { body = await res.json(); } catch (e) { body = null; }
    if (!body) throw new Error(`HTTP ${res.status}: ответ не JSON`);
    if (!body.ok) throw new Error((body.error && body.error.message) || `HTTP ${res.status}`);
    return body.data;
  }
  throw new Error('запрос не выполнен');
}

export function qs(params) {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v === undefined || v === null || v === '') continue;
    if (Array.isArray(v)) v.forEach((x) => p.append(k, x));
    else p.append(k, v);
  }
  return p.toString();
}

let toastTimer = null;
export function toast(text) {
  const node = $('#toast');
  if (!node) return;
  node.textContent = text;
  node.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => node.classList.remove('show'), 2600);
}

export function ruDate(iso) {
  if (!iso) return '';
  const m = String(iso).match(/^(\d{4})-(\d{2})-(\d{2})/);
  return m ? `${m[3]}.${m[2]}.${m[1]}` : iso;
}

export function nfmt(n) {
  return (n == null ? 0 : n).toLocaleString('ru-RU');
}

export function pct(part, total) {
  if (!total) return 0;
  return Math.max(1, Math.round((part / total) * 100));
}

// Безопасный мини-рендер ответа модели: абзацы, **жирный**, [S1] как метка.
export function renderRich(text) {
  const blocks = String(text || '').split(/\n{2,}/);
  return blocks.map((block) => {
    const inline = escapeHtml(block)
      .replace(/\*\*([^*]+)\*\*/g, '<b>$1</b>')
      // метка источника [S2] → ссылка на файл этого источника (из книги-реестра)
      .replace(/\[S(\d+)\]\(((?:[^()\s]|\([^()]*\))+)\)/g,
        '<a class="cite" data-src="$1" href="$2" target="_blank" rel="noopener">S$1</a>')
      // ссылка на первоисточник из книги-реестра: [название](адрес). Адреса реестра
      // содержат скобки (…/DCD/DAC(2010)2/en/pdf), поэтому допускаем один уровень.
      .replace(/\[([^\[\]]+)\]\(((?:[^()\s]|\([^()]*\))+)\)/g,
        '<a href="$2" target="_blank" rel="noopener">$1</a>')
      // метка «[S1, S2]» и «[S1–S3]» — по ссылке на КАЖДЫЙ источник: модель любит
      // перечислять цитаты через запятую, а раньше из пачки оставалась одна метка,
      // и остальные цитаты теряли адрес
      .replace(/\[\s*S(\d+(?:\s*[,;\u2013\u2014-]\s*S?\d+)*)\s*\]/g, (m, list) => {
        const nums = String(list).match(/\d+/g) || [];
        return nums.map((n) => `<span class="cite" data-src="${n}">S${n}</span>`).join(', ');
      })
      .replace(/\n/g, '<br>');
    return `<p>${inline}</p>`;
  }).join('');
}

export function errorBlock(message) {
  const div = el('div', 'err');
  const b = el('b', null, 'Не удалось выполнить запрос');
  div.appendChild(b);
  div.appendChild(document.createTextNode(message));
  return div;
}

export function skeleton(lines = 3) {
  const wrap = el('div', 'skel');
  const widths = ['w60', 'w85', 'w40', 'w85', 'w60'];
  for (let i = 0; i < lines; i++) {
    const bar = document.createElement('i');
    bar.className = widths[i % widths.length];
    wrap.appendChild(bar);
  }
  return wrap;
}

// История запросов в поле ввода: ↑/↓ листают ранее отправленные запросы, чтобы
// повторить тот же поиск с другими отборами (источники, даты, режим) без перепечатки.
// История живёт в localStorage и переживает перезагрузку страницы; последние 50 запросов.
// Возвращает { remember(text) } — вызывать при фактической отправке запроса.
export function attachHistory(input, key, { multiline = false } = {}) {
  if (!input) return { remember: () => {} };
  let idx = null;                 // null — не листаем (в поле черновик пользователя)
  let draft = '';                 // что было набрано до первого ↑
  let applying = false;           // свои же события input не должны сбрасывать листание

  const load = () => {
    try {
      const arr = JSON.parse(localStorage.getItem(key) || '[]');
      return Array.isArray(arr) ? arr.filter((x) => typeof x === 'string' && x.trim()) : [];
    } catch (e) { return []; }      // приватный режим / битое значение
  };

  const remember = (text) => {
    const t = String(text || '').trim();
    if (!t) return;
    const hist = load().filter((x) => x !== t);   // повтор поднимаем в конец, не дублируем
    hist.push(t);
    while (hist.length > 50) hist.shift();
    try { localStorage.setItem(key, JSON.stringify(hist)); } catch (e) { /* приватный режим */ }
    idx = null;
  };

  input.addEventListener('keydown', (e) => {
    if (e.key !== 'ArrowUp' && e.key !== 'ArrowDown') return;
    if (e.ctrlKey || e.altKey || e.metaKey || e.shiftKey) return;
    // многострочное поле: ↑/↓ внутри набранного текста — это перемещение по строкам
    if (multiline && input.value.includes('\n')) return;
    const hist = load();
    if (!hist.length) return;
    if (idx === null) { draft = input.value; idx = hist.length; }
    idx = e.key === 'ArrowUp' ? Math.max(0, idx - 1) : Math.min(hist.length, idx + 1);
    e.preventDefault();
    applying = true;
    input.value = idx >= hist.length ? draft : hist[idx];
    input.dispatchEvent(new Event('input', { bubbles: true }));
    try { input.setSelectionRange(input.value.length, input.value.length); } catch (err) { /* textarea */ }
    applying = false;
    if (idx >= hist.length) idx = null;
  });

  // правка текста руками — значит листание закончилось
  input.addEventListener('input', () => { if (!applying) idx = null; });

  return { remember };
}
