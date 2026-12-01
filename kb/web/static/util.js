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
  chat: '',                 // doc_id выбранного чата Telegram ('' — все)
  section: '',              // путь раздела Confluence ('' — все разделы)
  under: new Set(),         // единый фильтр подчинённых: 'chat:<id>' | 'section:<путь>' | 'doc:<page_id>' | 'file:<doc_id>'
  last: null,               // последний ответ: {query, hits, ask}
  treeSource: null,         // раскрытый корпус в дереве
  ready: false
};

export const SOURCE_LABELS = {
  chtz: 'ЧТЗ',
  pmi: 'ПМИ',
  confluence: 'Confluence',
  chat: 'Чаты (Telegram)',
  email: 'Почта',
  email_thread: 'Цепочки писем',
  meeting: 'Встречи и демонстрации',
  xlsx: 'Excel · мастер-файл',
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
  // источник Confluence — пространство: `confluence:NTZTempoERP` → «Confluence · NTZTempoERP».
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

export const SOURCE_SHORT = {
  chtz: 'ЧТЗ', pmi: 'ПМИ', confluence: 'CONF', chat: 'ЧАТ',
  email: 'ПОЧТА', email_thread: 'ПОЧТА·Ц', meeting: 'ВСТРЕЧА',
  xlsx: 'XLSX', modeling: 'МОДЕЛЬ', project: 'ПРОЕКТ'
};
export const sourceShort = (s) => {
  const raw = String(s || '');
  if (raw.startsWith('confluence:')) return 'CONF';
  if (customLabels.has(raw)) return customLabels.get(raw).toUpperCase().slice(0, 14);
  return SOURCE_SHORT[s] || raw.toUpperCase();
};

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
      .replace(/\[S(\d+)(?:[^\]]*)\]/g, '<span class="cite" data-src="$1">S$1</span>')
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
