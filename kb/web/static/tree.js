// Правая панель: дерево «корпус → документ → фрагмент», карточка фрагмента,
// вкладка источников, сворачивание и ресайз панели.
import {
  $, el, api, qs, state, sourceLabel, sourceShort, sourceSort, ruDate, nfmt, pct, toast, skeleton, escapeHtml,
  highlightHtml, docPick, docPicked, docRetitle
} from './util.js';

const ICONS = {
  chtz: '§', pmi: '✓', master: '★', confluence: '◎', chat: '◆', email: '✉',
  email_thread: '✉', meeting: '◉', xlsx: '▦', modeling: '◫', project: '◌'
};

let treeQ = '';
let detailOpen = false;
let activeTab = 'tree';
let dNeighbors = { prev: null, next: null, pos: 0, total: 0 };
const docCache = new Map();          // source → {items, total, hasMore, loaded}
// Исключённое из поиска: ключ «kind:key» → {kind, key, reason, hidden}.
// Нужно дереву, чтобы у узла была метка и кнопка возврата — без похода в панель источников.
let excludedMap = new Map();
let excludedLoaded = false;

async function loadExclusions(force = false) {
  if (excludedLoaded && !force) return excludedMap;
  try {
    const data = await api('/api/exclusions');
    excludedMap = new Map((data.items || []).map((it) => [`${it.kind}:${it.key}`, it]));
    excludedLoaded = true;
  } catch (e) { /* метки не критичны: дерево работает и без них */ }
  return excludedMap;
}

/** Кнопка «исключить / вернуть» на узле дерева: источник, раздел, файл, чат, фрагмент.

 * Четыре состояния:
 *   своей записи нет, узел видим        → ⊘  «исключить»;
 *   своя запись hide                    → ↺  «вернуть в поиск»;
 *   своя запись show                    → ⊘  «убрать точечное включение» (снова скроется);
 *   своей записи нет, но скрыт родителем → ⊞  «включить точечно» (show поверх скрытого раздела).
 */
function exToggle(kind, key, title, inherited = false) {
  const it = excludedMap.get(`${kind}:${key}`);
  const ownMode = it ? (it.mode || 'hide') : null;
  const symbol = ownMode === 'hide' ? '↺' : (inherited && !ownMode ? '⊞' : '⊘');
  const btn = el('button', 'exbtn' + (ownMode ? ' on' : '') + (inherited && !ownMode ? ' inh' : ''),
    symbol);
  btn.title = ownMode === 'hide'
    ? `вернуть в поиск${it.reason ? ' · ' + it.reason : ''}`
    : ownMode === 'show'
      ? 'убрать точечное включение — узел снова будет скрыт вместе с родителем'
      : inherited
        ? 'включить точечно: раздел скрыт, но этот узел нужен в поиске'
        : 'исключить из поиска (фрагменты останутся в базе)';
  btn.onclick = async (e) => {
    e.stopPropagation();
    e.preventDefault();
    try {
      if (ownMode) {
        await api('/api/exclusions/remove',
          { method: 'POST', body: JSON.stringify({ kind, key }) });
        toast(ownMode === 'show' ? 'точечное включение снято' : 'снова в поиске');
      } else if (inherited) {
        const reason = window.prompt(
          `«${title}» скрыт вместе с разделом. Вернуть только его в поиск?`, 'нужно для работы');
        if (reason === null) return;
        await api('/api/exclusions',
          { method: 'POST', body: JSON.stringify({ kind, key, reason, mode: 'show' }) });
        toast('включено точечно');
      } else {
        const reason = window.prompt(`Почему «${title}» исключается из поиска?`, '');
        if (reason === null) return;
        await api('/api/exclusions',
          { method: 'POST', body: JSON.stringify({ kind, key, reason, mode: 'hide' }) });
        toast('исключено из поиска — в базе осталось');
      }
      await loadExclusions(true);
      // Дерево не перерисовываем целиком: пользователь стоит на раскрытом корпусе,
      // и полный рендер схлопнул бы всё дерево. Обновляем только этот узел, а панель
      // источников обновится по событию.
      const nowIt = excludedMap.get(`${kind}:${key}`);
      const nowMode = nowIt ? (nowIt.mode || 'hide') : null;
      const hiddenNow = nowMode === 'hide' || (inherited && !nowMode);
      btn.textContent = nowMode === 'hide' ? '↺' : (inherited && !nowMode ? '⊞' : '⊘');
      btn.classList.toggle('on', Boolean(nowMode));
      btn.classList.toggle('inh', Boolean(inherited && !nowMode));
      const host = btn.closest('.node');
      if (host) host.classList.toggle('off', hiddenNow);
      if (host) host.classList.toggle('shown', nowMode === 'show');
      document.dispatchEvent(new CustomEvent('kb:index-updated'));
    } catch (err) { toast(err.message || 'не удалось'); }
  };
  return btn;
}

/** Скрыт ли узел родителем: корпус скрыт, или скрыт какой-то раздел-предок. */
function prefixHidden(parts, source) {
  const src = excludedMap.get(`source:${source}`);
  if (src && (src.mode || 'hide') === 'hide') return true;
  const path = parts || [];
  for (const it of excludedMap.values()) {
    if (it.kind !== 'section' || (it.mode || 'hide') !== 'hide') continue;
    for (let i = 1; i <= path.length; i++) {
      if (path.slice(0, i).join(' / ') === it.key) return true;
    }
  }
  return false;
}

/** Пометить узел: скрыт (своей записью или родителем) либо включён точечно. */
function markExcluded(node, line, kind, key, title, inherited = false) {
  const it = excludedMap.get(`${kind}:${key}`);
  const mode = it ? (it.mode || 'hide') : null;
  if (mode === 'show') {
    node.classList.add('shown');
    line.title = [line.title, `включён точечно${it.reason ? ': ' + it.reason : ''}`]
      .filter(Boolean).join(' · ');
    return;
  }
  if (mode === 'hide' || inherited) {
    node.classList.add('off');
    const reason = (it && it.reason) || (inherited ? 'скрыт вместе с родителем' : '');
    line.title = [line.title, `исключён из поиска${reason ? ': ' + reason : ''}`]
      .filter(Boolean).join(' · ');
  }
}

// --------------------------------------------------------------------- карточка

// Подпись ссылки без анкора: домен и хвост пути, чтобы длинный URL не рвал строку
export function shortLink(url) {
  try {
    const u = new URL(url);
    if (u.protocol === 'mailto:') return url;
    const tail = u.pathname === '/' ? '' : u.pathname;
    return u.host + (tail.length > 42 ? tail.slice(0, 40) + '…' : tail);
  } catch { return url; }
}

// Карточка фрагмента: участники чата и фильтр «только его реплики»
function renderChunkBody(d) {
  const body = $('#dText');
  const full = d.text || '';
  const spk = $('#dSpeakers');
  spk.innerHTML = '';

  function paint(onlyName) {
    body.textContent = '';
    // слова активного поиска/фильтра подсвечиваются и в полном тексте чанка —
    // ровно то, что делает TUI при открытии фрагмента (reverse bold)
    const hl = state.highlight || '';
    const lines = full.split('\n').filter((l) => l.trim());
    if (onlyName) {
      const safe = onlyName.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      const re = new RegExp('^\\[[^\\]]*?' + safe + '\\]');
      const picked = lines.filter((l) => re.test(l.trim()));
      if (!picked.length) {
        body.appendChild(el('p', null, 'у этого участника реплик в фрагменте нет'));
        return;
      }
      picked.forEach((l) => {
        const p = el('p');
        p.innerHTML = highlightHtml(l.trim(), hl);
        body.appendChild(p);
      });
      return;
    }
    if (d.speakers && d.speakers.length) {
      lines.forEach((l) => {
        const p = el('p');
        p.innerHTML = highlightHtml(l.trim(), hl);
        body.appendChild(p);
      });
      return;
    }
    // Документы, письма, ПМИ: каждая строка значима (в ПМИ «Факт: значение»),
    // пустых строк между ними нет. Деление по /\n{2,}/ давало один абзац, внутри
    // которого браузер схлопывал переносы в пробелы — фрагмент читался «одной
    // строкой» (так выглядел чанк 32551). Показываем как есть, с pre-wrap.
    const pre = el('div', 'pre');
    pre.innerHTML = highlightHtml(full.trim(), hl);
    body.appendChild(pre);
  }

  if (d.speakers && d.speakers.length) {
    spk.style.display = 'flex';
    d.speakers.forEach((s) => {
      const chip = el('span', 'sname', s.name);
      const cnt = el('b', null, String(s.msgs));
      chip.appendChild(document.createTextNode(' '));
      chip.appendChild(cnt);
      chip.title = s.sample || ('сообщений: ' + s.msgs);
      chip.onclick = () => {
        const wasOn = chip.classList.contains('on');
        spk.querySelectorAll('.sname').forEach((x) => x.classList.remove('on'));
        if (wasOn) paint('');
        else { chip.classList.add('on'); paint(s.name); }
      };
      spk.appendChild(chip);
    });
  } else {
    spk.style.display = 'none';
  }
  paint('');
}

export async function openChunk(id) {
  const box = $('#detail');
  const body = $('#dText');
  body.innerHTML = '';
  body.appendChild(skeleton(3));
  box.classList.remove('hidden');
  detailOpen = true;
  // разделитель высоты виден только вместе с карточкой; высота запоминается между сессиями
  const dres = $('#dResizer');
  if (dres) dres.classList.remove('hidden');
  try {
    const saved = Number(localStorage.getItem('kb.detH'));
    if (saved > 0) {
      box.style.maxHeight = 'none';
      box.style.height = saved + 'px';
      box.style.flex = '0 0 auto';
    }
  } catch (e) { /* приватный режим */ }
  try {
    const d = await api('/api/chunk?' + qs({ id }));
    $('#dTag').textContent = sourceShort(d.source || 'chunk');
    $('#dTitle').textContent = d.title || d.doc_id;
    // подпись чата уже начинается с даты и диапазона времени — второй раз не дублируем
    const subBits = [d.label || (d.chunk_no != null ? `фрагм. ${d.chunk_no + 1}` : '')];
    if (!d.label && d.date) subBits.push(ruDate(d.date));
    if (d.chars) subBits.push(d.chars + ' зн.');
    $('#dSub').textContent = subBits.filter(Boolean).join(' · ');

    const sec = $('#dSec');
    if (d.section) {
      sec.style.display = '';
      sec.innerHTML = '<b>Раздел:</b> ' + escapeHtml(d.section);
    } else {
      sec.style.display = 'none';
    }

    const kv = $('#dKv');
    const rows = [
      ['источник', `${d.source}${d.origin ? ' · ' + d.origin : ''}`],
      ['id', `${d.id}${d.page ? ' · стр. ' + d.page : ''}${d.label ? ' · ' + escapeHtml(d.label) : ''}`],
      ['коды', [d.chtz ? 'ЧТЗ <b>' + escapeHtml(d.chtz) + '</b>' : '',
                d.fr ? 'ФР <b>' + escapeHtml(d.fr) + '</b>' : '',
                d.ft ? 'ФТ <b>' + escapeHtml(d.ft) + '</b>' : ''].filter(Boolean).join(' · ') || '—'],
      ['документ', escapeHtml(d.title || d.doc_id || '')],
      ['вложения', (d.attachments && d.attachments.length)
        ? escapeHtml(d.attachments.join(', ')) : 'нет'],
      ['ссылки', (d.links && d.links.length)
        ? d.links.map((l) => {
            const url = String(l.url || '');
            const label = String(l.text || '') || shortLink(url);
            return '<a href="' + escapeHtml(url) + '" target="_blank" rel="noopener noreferrer" title="' +
              escapeHtml(url) + '">' + escapeHtml(label) + '</a>';
          }).join('<br>')
        : 'нет'],
      ['дата', d.date ? ruDate(d.date) : '—']
    ];
    if (d.excluded) {
      rows.push(['поиск', '<b class="warn">исключён</b>' +
        (d.exclude_reason ? ' · ' + escapeHtml(d.exclude_reason) : '')]);
    }
    kv.innerHTML = rows.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join('');
    renderProjectBox(d, kv);

    body.textContent = '';
    renderChunkBody(d);

    const link = $('#dSource');
    if (d.url) { link.href = d.url; link.style.display = ''; } else { link.style.display = 'none'; }

    // листание по документу: «‹ 3 / 81 ›», как /c N в TUI
    try {
      const nb = await api('/api/neighbors?' + qs({ id }));
      const prev = $('#dPrev'), next = $('#dNext');
      prev.disabled = !nb.prev;
      next.disabled = !nb.next;
      $('#dPos').textContent = nb.total > 1 ? `${nb.pos} / ${nb.total}` : '';
      prev.onclick = () => { if (nb.prev) openChunk(nb.prev); };
      next.onclick = () => { if (nb.next) openChunk(nb.next); };
      dNeighbors = nb;
    } catch (e) { /* навигация не критична */ }

    $('#dCopy').onclick = () => {
      const cite = `${d.title || d.doc_id}${d.section ? ' · ' + d.section : ''} (${d.label || 'фрагм. ' + ((d.chunk_no ?? 0) + 1)}${d.url ? ', ' + d.url : ''})`;
      navigator.clipboard?.writeText(cite).then(
        () => toast('Скопировано как цитата со ссылкой'),
        () => toast('Браузер не дал доступ к буферу обмена')
      );
    };

    // Исключение одного фрагмента: ошибка бывает в конкретном абзаце, и тогда
    // скрывать весь файл или источник незачем. Запись остаётся в базе.
    let exBtn = $('#dExclude');
    if (!exBtn) {
      exBtn = el('button', 'btn tiny ghost', 'исключить');
      exBtn.id = 'dExclude';
      $('#dCopy').after(exBtn);
    }
    exBtn.textContent = d.excluded ? 'вернуть в поиск' : 'исключить фрагмент';
    exBtn.onclick = async () => {
      try {
        if (d.excluded) {
          // если скрыт источник или файл — вернуть именно его, а не пустую запись фрагмента
          const items = (await api('/api/exclusions')).items || [];
          const hit = items.find((it) => (it.kind === 'chunk' && String(it.key) === String(d.id))
            || (it.kind === 'doc' && it.key === d.doc_id)
            || (it.kind === 'source' && it.key === d.source)) || { kind: 'chunk', key: d.id };
          await api('/api/exclusions/remove',
            { method: 'POST', body: JSON.stringify({ kind: hit.kind, key: hit.key }) });
          toast('снова в поиске');
        } else {
          const reason = window.prompt('Почему фрагмент исключается из поиска?', '');
          if (reason === null) return;
          await api('/api/exclusions', { method: 'POST',
            body: JSON.stringify({ kind: 'chunk', key: d.id, reason }) });
          toast('фрагмент исключён из поиска — в базе остался');
        }
        document.dispatchEvent(new CustomEvent('kb:index-updated'));
        openChunk(d.id);
      } catch (err) { toast(err.message || 'не удалось'); }
    };
  } catch (e) {
    body.innerHTML = '';
    body.appendChild(el('div', 'err', String(e.message || e)));
  }
}

/** Ручная метка проекта в карточке: фрагмент / файл / цепочка / источник.

 * Автоматика определяет проект по имени файла, теме и кодам, и на стыках ошибается.
 * Здесь метку ставят руками: выбор проекта и кнопка области применения. Запись хранится
 * в `project_override`, поэтому переживает полную пересборку индекса.
 */
let projCache = [];

function renderProjectBox(d, kv) {
  const box = el('div', 'projbox');
  const old = kv.parentNode.querySelector('.projbox');
  if (old) old.remove();
  const cur = (d.meta && d.meta.project) || '';
  const sel = document.createElement('select');
  sel.className = 'mini';
  sel.id = 'projSel';
  sel.title = 'проект фрагмента (сейчас: ' + (cur || 'не задан') + ')';
  if (!projCache.length) {
    api('/api/projects').then((pj) => {
      projCache = (pj.items || []).filter((p) => p.key !== '*');
      if (document.getElementById('projSel')) {
        const s = document.getElementById('projSel');
        s.innerHTML = '';
        projCache.forEach((p) => {
          const o = document.createElement('option');
          o.value = p.key;
          o.textContent = p.name || p.key;
          if (p.key === cur) o.selected = true;
          s.appendChild(o);
        });
      }
    }).catch(() => {});
  } else {
    projCache.forEach((p) => {
      const o = document.createElement('option');
      o.value = p.key;
      o.textContent = p.name || p.key;
      if (p.key === cur) o.selected = true;
      sel.appendChild(o);
    });
  }
  const label = el('span', 'mini', 'проект');
  box.append(label, sel);
  // новый ключ проекта, которого нет ни в реестре, ни в базе (например, новый клиент)
  const newBtn = el('button', 'btn tiny ghost', '+');
  newBtn.title = 'ввести свой ключ проекта';
  newBtn.onclick = (e) => {
    e.preventDefault();
    const key = window.prompt('Ключ проекта (как он должен выглядеть в метке):', '');
    if (!key) return;
    const o = document.createElement('option');
    o.value = key.trim();
    o.textContent = key.trim();
    sel.appendChild(o);
    sel.value = o.value;
  };
  box.append(newBtn);

  const apply = async (kind, key, title) => {
    const project = sel.value;
    if (!project) { toast('сначала выберите проект'); return; }
    try {
      const r = await api('/api/project', { method: 'POST',
        body: JSON.stringify({ kind, key, project }) });
      toast(`${title}: проект «${project}» · фрагментов ${nfmt(r.chunks || 0)}`);
      await loadExclusions(false);
      document.dispatchEvent(new CustomEvent('kb:index-updated'));
      openChunk(d.id);
    } catch (e) { toast(e.message || 'не удалось'); }
  };
  const mk = (text, kind, key, title) => {
    const b = el('button', 'btn tiny ghost', text);
    b.title = title;
    b.onclick = (e) => { e.preventDefault(); apply(kind, key, text); };
    return b;
  };
  box.append(
    mk('фрагмент', 'chunk', d.id, 'только этот фрагмент'),
    mk('файл', 'doc', d.doc_id, 'все фрагменты этого файла'),
  );
  if (d.meta && d.meta.conversation_id) {
    box.append(mk('цепочку', 'thread', d.meta.conversation_id, 'все письма этой цепочки'));
  }
  box.append(mk('источник', 'source', d.source, 'весь корпус целиком'));
  const reset = el('button', 'btn tiny ghost', 'авто');
  reset.title = 'снять ручную метку и вернуть автоматическую';
  reset.onclick = async (e) => {
    e.preventDefault();
    for (const [kind, key] of [['chunk', d.id], ['doc', d.doc_id],
      ['thread', d.meta && d.meta.conversation_id], ['source', d.source]]) {
      if (!key) continue;
      try {
        await api('/api/project/reset', { method: 'POST',
          body: JSON.stringify({ kind, key }) });
      } catch (err) { /* записи могло не быть */ }
    }
    toast('ручные метки сняты');
    document.dispatchEvent(new CustomEvent('kb:index-updated'));
    openChunk(d.id);
  };
  box.append(reset);
  kv.parentNode.insertBefore(box, kv.nextSibling);
}

export function closeDetail() {
  detailOpen = false;
  $('#detail').classList.add('hidden');
  const dres = $('#dResizer');
  if (dres) dres.classList.add('hidden');
}

// --------------------------------------------------------------------- панель

export function isCollapsed() {
  return $('#treePane').classList.contains('collapsed');
}

export function activateTab(tab) {
  activeTab = tab;
  document.querySelectorAll('#tabs .tab').forEach((t) => {
    t.classList.toggle('on', t.dataset.tab === tab);
  });
  ['tree', 'browse', 'sources', 'jobs'].forEach((k) => {
    const node = document.getElementById('tab-' + k);
    if (node) node.style.display = (k === tab) ? 'block' : 'none';
  });
  $('#treeTools').style.display = tab === 'tree' ? 'flex' : 'none';
  $('#detail').classList.toggle('hidden', !((tab === 'tree' || tab === 'browse') && detailOpen));
  if (tab === 'browse') prepareBrowse();
  if (tab === 'jobs') document.dispatchEvent(new CustomEvent('kb:tab-jobs'));
  if (tab === 'sources') document.dispatchEvent(new CustomEvent('kb:sources-refresh'));
}

export function collapse() {
  const pane = $('#treePane');
  pane.style.setProperty('--tree-w', Math.round(pane.getBoundingClientRect().width) + 'px');
  pane.classList.add('collapsed');
  try { localStorage.setItem('kb.tree', '1'); } catch (e) { /* приватный режим */ }
}

export function expand(tab) {
  const pane = $('#treePane');
  pane.classList.remove('collapsed');
  const w = Number(localStorage.getItem('kb.treeW')) || 472;
  pane.style.setProperty('--tree-w', w + 'px');
  if (tab) activateTab(tab);
  try { localStorage.setItem('kb.tree', '0'); } catch (e) { /* приватный режим */ }
}

// --------------------------------------------------------------------- дерево

function corpusNode(src) {
  const node = el('div', 'node');
  node.dataset.source = src.source;
  const line = el('div', 'line');
  const icon = ICONS[src.source] || ICONS[String(src.source).split(':')[0]] || '▫';
  // label приходит из /api/sources: у страницы-реестра это «Confluence · <пространство>
  // · <страница> (таблица)»; ключ `confluence:SPACE:PAGEID` человеку ничего не говорит
  const label = src.label ||
    (src.space_name && String(src.source).startsWith('confluence:')
      ? 'Confluence · ' + src.space_name
      : sourceLabel(src.source));
  line.innerHTML = `<span class="caret">▾</span><span class="ico">${icon}</span>` +
    `<span class="nm">${escapeHtml(label)}</span>` +
    `<button class="addmin" title="Открыть источник: настройки, файлы, ингест">+</button>` +
    `<span class="cnt">${nfmt(src.docs)} · ${nfmt(src.chunks)}</span>`;
  // исключить можно и корпус целиком — прямо на его узле
  line.querySelector('.cnt').before(exToggle('source', src.source, label));
  markExcluded(node, line, 'source', src.source, label);
  const kids = el('div', 'kids');
  node.appendChild(line);
  node.appendChild(kids);
  return node;
}

function nodeCaret(node) {
  const caret = node.querySelector(':scope > .line > .caret');
  if (caret) caret.textContent = node.classList.contains('closed') ? '▾' : '▾';
}

async function loadDocs(node, src, reset = false) {
  const kids = node.querySelector(':scope > .kids');
  const cached = docCache.get(src.source);
  if (cached && !reset) { renderDocs(node, src, cached); return; }
  kids.innerHTML = '';
  kids.appendChild(el('div', 'loading', 'читаю документы…'));
  try {
    const page = await api('/api/tree?' + qs({
      source: src.source, q: treeQ, limit: 100, project: state.project || '' }));
    const data = { items: page.items, total: page.total, offset: 100, hasMore: page.has_more };
    docCache.set(src.source, data);
    renderDocs(node, src, data);
  } catch (e) {
    kids.innerHTML = '';
    kids.appendChild(el('div', 'err', String(e.message || e)));
  }
}

function renderDocs(node, src, data) {
  const kids = node.querySelector(':scope > .kids');
  kids.innerHTML = '';
  if (!data.items.length) {
    kids.appendChild(el('div', 'loading', treeQ ? 'ничего не найдено' : 'документов нет'));
    return;
  }
  // Confluence: страницы лежат в дереве разделов (`path`), как в самом Confluence.
  // Остальные корпуса — плоский список документов.
  if (data.items.some((d) => Array.isArray(d.path))) {
    renderConfSections(src.source, kids, data.items);
  } else {
    data.items.forEach((doc) => kids.appendChild(docNode(src.source, doc)));
  }
  if (data.hasMore) {
    const more = el('div', 'loading');
    const btn = el('button', 'btn tiny', `ещё ${Math.min(100, data.total - data.offset)} из ${nfmt(data.total)}`);
    btn.onclick = async () => {
      btn.disabled = true;
      btn.textContent = 'загружаю…';
      try {
        const page = await api('/api/tree?' + qs({
          source: src.source, q: treeQ, limit: 100, offset: data.offset,
          project: state.project || ''
        }));
        data.items = data.items.concat(page.items);
        data.offset += page.items.length;
        data.hasMore = page.has_more;
        renderDocs(node, src, data);
      } catch (e) {
        btn.textContent = 'ошибка: ' + (e.message || e);
      }
    };
    more.appendChild(btn);
    kids.appendChild(more);
  }
}

// Дерево разделов Confluence: пространство → разделы → страницы.
// Путь раздела приходит массивом (`path`), поэтому вложенность строится как в Confluence,
// а не плоским списком с длинным заголовком «Раздел / Подраздел / Страница».
function renderConfSections(source, host, docs) {
  const root = { docs: [], kids: new Map() };
  // Заглавные страницы подразделов (обложки) не выводятся отдельными узлами:
  // их текст показывается внутри узла своего раздела — иначе раздел виден дважды.
  const covers = new Map();
  docs.forEach((d) => {
    if (d.cover) covers.set((d.title || '').trim().toLowerCase(), d);
  });
  docs.forEach((d) => {
    if (d.cover) return;                       // обложку рисуем внутри раздела
    let cur = root;
    (d.path || []).forEach((part) => {
      if (!cur.kids.has(part)) cur.kids.set(part, { docs: [], kids: new Map() });
      cur = cur.kids.get(part);
    });
    cur.docs.push(d);
  });
  // Счётчик раздела = страницы поддерева + обложки подразделов + собственная обложка.
  // Своя обложка раньше не считалась нигде: у раздела верхнего уровня её не
  // прибавлял родитель (у корня нет строки-счётчика), и сумма разделов не сходилась
  // со счётчиком пространства (304 + 14 корневых против 322).
  const countPages = (n, ownName) => n.docs.length +
    (ownName && covers.has((ownName || '').trim().toLowerCase()) ? 1 : 0) +
    Array.from(n.kids.entries()).reduce((s, [k, x]) => s + countPages(x, k), 0);
  const walk = (node, hostEl, prefix = []) => {
    Array.from(node.kids.keys()).sort((a, b) => a.localeCompare(b, 'ru')).forEach((name) => {
      const child = node.kids.get(name);
      const path = [...prefix, name];
      const group = el('div', 'node closed');
      group.dataset.group = name;
      group.dataset.path = path.join(' / ');
      group.dataset.docSource = source;
      const line = el('div', 'line');
      line.innerHTML = `<span class="caret">▾</span><span class="ico">🗂</span>` +
        `<span class="nm" title="${escapeHtml(name)}">${escapeHtml(name)}</span>` +
        `<span class="cnt">${nfmt(countPages(child, name))}</span>`;
      // раздел (и все его подразделы) можно исключить целиком — ключ это полный путь;
      // если скрыт родитель, кнопка предлагает включить этот подраздел точечно
      const inherited = prefixHidden(path.slice(0, -1), source);
      line.querySelector('.cnt').before(exToggle('section', group.dataset.path, name, inherited));
      markExcluded(group, line, 'section', group.dataset.path, name, inherited);
      const kids = el('div', 'kids');
      group.appendChild(line);
      group.appendChild(kids);
      hostEl.appendChild(group);
      const cover = covers.get((name || '').trim().toLowerCase());
      if (cover) kids.appendChild(docNode(source, cover));
      child.docs.forEach((d) => kids.appendChild(docNode(source, d)));
      walk(child, kids, path);
    });
  };
  walk(root, host);
  // страницы верхнего уровня (лежат прямо в корне пространства, вне разделов)
  root.docs.forEach((d) => host.appendChild(docNode(source, d)));
}

function docNode(source, doc) {
  const node = el('div', 'node closed');
  // страница-реестр лежит в своём под-источнике: чанки грузятся по нему, а не по пространству
  node.dataset.docSource = doc.source || source;
  node.dataset.doc = doc.doc_id;
  if (doc.kind) node.dataset.kind = doc.kind;
  const line = el('div', 'line');
  const bits = [doc.chtz ? doc.chtz : doc.fr ? 'ФР ' + doc.fr : '',
                doc.table ? 'реестр: строка = фрагмент' : ''].filter(Boolean).join(' · ');
  line.innerHTML = `<span class="caret">▾</span><span class="ico">${doc.cover ? '📄' : doc.table ? '▦' : '▤'}</span>` +
    `<span class="nm" title="${escapeHtml(doc.title)}">${escapeHtml(doc.cover ? 'о разделе' : doc.title)}</span>` +
    `<span class="cnt">${nfmt(doc.chunks)}</span>`;
  if (bits) line.title = bits;
  // Файл, страница или чат: у чата отдельный уровень (chat), чтобы «исключить чат»
  // не путался с исключением всей переписки корпуса
  const docSource = doc.source || source;
  const kind = docSource === 'chat' ? 'chat' : 'doc';
  // документ может быть скрыт не своей записью, а корпусом или разделом Confluence:
  // тогда кнопка предлагает включить его точечно
  const inherited = prefixHidden(doc.path || [], docSource);
  // отбор «искать только по этому документу»: документы добавляются в фильтр
  // отсюда, из дерева, — в списке из десятков документов иначе не выбрать
  line.querySelector('.cnt').before(docFilterBtn(docSource, doc));
  line.querySelector('.cnt').before(docRenameBtn(docSource, doc, node));
  line.querySelector('.cnt').before(exToggle(kind, doc.doc_id, doc.title, inherited));
  if (docPicked(docSource, doc.doc_id)) node.classList.add('docpick');
  markExcluded(node, line, kind, doc.doc_id, doc.title, inherited);
  const kids = el('div', 'kids');
  node.appendChild(line);
  node.appendChild(kids);
  return node;
}

// ------------------------------------------------------------- фильтр по документам

// Кнопка «искать только по этому документу» в строке документа. Видна всегда (не
// только по наведению): это основной способ набрать отбор из дерева, а скрытая
// кнопка на 40 строках выглядела как отсутствие функции.
function docFilterBtn(source, doc) {
  const on = docPicked(source, doc.doc_id);
  const btn = el('button', 'fbtn' + (on ? ' on' : ''), on ? '◼' : '◻');
  btn.title = on
    ? 'убрать документ из отбора (сейчас в фильтре: ' + nfmt(state.docs.size) + ')'
    : 'добавить документ в отбор «искать только по этим документам»';
  btn.onclick = (e) => {
    e.stopPropagation();
    e.preventDefault();
    const picked = docPick(source, doc.doc_id, doc.title);
    btn.textContent = picked ? '◼' : '◻';
    btn.classList.toggle('on', picked);
    btn.title = picked
      ? 'убрать документ из отбора (сейчас в фильтре: ' + nfmt(state.docs.size) + ')'
      : 'добавить документ в отбор «искать только по этим документам»';
    const host = btn.closest('.node');
    if (host) host.classList.toggle('docpick', picked);
    document.dispatchEvent(new CustomEvent('kb:docs-changed'));
  };
  return btn;
}

// Кнопка «переименовать документ»: правит подпись узла, а не имя файла на диске.
function docRenameBtn(source, doc, node) {
  const btn = el('button', 'rbtn', '✎');
  btn.title = 'переименовать документ (подпись в дереве, выдаче и цитатах)';
  btn.onclick = (e) => {
    e.stopPropagation();
    e.preventDefault();
    openDocRename(source, doc, node);
  };
  return btn;
}

// Диалог переименования: одно поле + «вернуть автоматическое».
function openDocRename(source, doc, node) {
  const overlay = el('div', 'overlay');
  const current = String(doc.title || doc.doc_id || '');
  overlay.innerHTML =
    '<div class="dialog narrow" role="dialog" aria-modal="true">' +
    '<div class="dlg-head"><b>Название документа</b><span class="grow"></span>' +
    '<button class="btn ghost icon" data-close title="Закрыть">✕</button></div>' +
    '<div class="dlg-body"><label class="field"><span>Название в дереве, выдаче и цитатах</span>' +
    `<input id="docNameInp" type="text" maxlength="300" value="${escapeHtml(current)}">` +
    '<span class="hint">Текст фрагментов и файл на диске не меняются. Название источника — ' +
    'в его настройках (кнопка + на узле корпуса).</span></label>' +
    (doc.renamed ? '<div class="hint">Сейчас стоит ручное название.</div>' : '') +
    '</div><div class="dlg-foot">' +
    (doc.renamed ? '<button class="btn tiny ghost" id="docNameReset">вернуть автоматическое</button>' : '') +
    '<span class="grow"></span>' +
    '<button class="btn ghost" data-close>отмена</button>' +
    '<button class="btn primary" id="docNameSave">сохранить</button></div></div>';
  const close = () => overlay.remove();
  overlay.addEventListener('click', (e) => {
    if (e.target === overlay || e.target.closest('[data-close]')) close();
  });
  document.addEventListener('keydown', function esc(ev) {
    if (ev.key === 'Escape') { close(); document.removeEventListener('keydown', esc); }
  });
  const inp = overlay.querySelector('#docNameInp');
  const apply = async (title) => {
    const btn = overlay.querySelector('#docNameSave');
    if (btn) btn.disabled = true;
    try {
      const out = await api('/api/docs/rename', {
        method: 'POST',
        body: JSON.stringify({ source, doc_id: doc.doc_id, title })
      });
      const shown = (title || '').trim() ? (out.title || title) : (out.auto || doc.doc_id);
      doc.title = shown;
      doc.renamed = Boolean((title || '').trim());
      const line = node.querySelector(':scope > .line');
      const nm = line && line.querySelector('.nm');
      if (nm) { nm.textContent = shown; nm.title = shown; }
      docRetitle(source, doc.doc_id, shown);
      document.dispatchEvent(new CustomEvent('kb:docs-changed'));
      toast((title || '').trim() ? 'название сохранено' : 'вернулось автоматическое название');
      close();
    } catch (err) {
      toast(err.message || 'не удалось сохранить название');
      const btn2 = overlay.querySelector('#docNameSave');
      if (btn2) btn2.disabled = false;
    }
  };
  overlay.querySelector('#docNameSave').onclick = () => {
    const value = (inp.value || '').trim();
    if (!value) { toast('название не может быть пустым'); inp.focus(); return; }
    apply(value);
  };
  const reset = overlay.querySelector('#docNameReset');
  if (reset) reset.onclick = () => apply('');
  inp.onkeydown = (e) => {
    if (e.key === 'Enter') { e.preventDefault(); overlay.querySelector('#docNameSave').click(); }
  };
  document.body.appendChild(overlay);
  inp.focus();
  inp.select();
}

// Отметки отбора на уже отрисованном дереве: набор правится не только из дерева
// (снять документ можно в плашке фильтра), и кнопки ◼/◻ не должны врать.
function syncDocPicks() {
  document.querySelectorAll('#tab-tree .node[data-doc]').forEach((node) => {
    const src = node.dataset.docSource || '';
    const on = docPicked(src, node.dataset.doc);
    node.classList.toggle('docpick', on);
    const btn = node.querySelector(':scope > .line > .fbtn');
    if (btn) {
      btn.textContent = on ? '◼' : '◻';
      btn.classList.toggle('on', on);
      btn.title = on
        ? 'убрать документ из отбора (сейчас в фильтре: ' + nfmt(state.docs.size) + ')'
        : 'добавить документ в отбор «искать только по этим документам»';
    }
  });
}

async function loadChunks(docEl) {
  const kids = docEl.querySelector(':scope > .kids');
  if (docEl.dataset.loaded === '1') return;
  kids.innerHTML = '';
  kids.appendChild(el('div', 'loading', 'читаю фрагменты…'));
  try {
    const file = docEl.dataset.kind === 'file' ? docEl.dataset.doc : null;
    const data = await api('/api/doc?' + qs({
      source: docEl.dataset.docSource, doc_id: docEl.dataset.doc, file,
      project: state.project || ''
    }));
    docEl.dataset.loaded = '1';
    kids.innerHTML = '';
    if (!data.items.length) {
      kids.appendChild(el('div', 'loading', 'фрагментов нет'));
      return;
    }
    const mkLeaf = (item) => {
      const leaf = el('div', 'leaf');
      const line = el('div', 'line chunk');
      line.dataset.id = item.id;
      line.dataset.source = docEl.dataset.docSource;
      const head = item.label || item.section || ('фрагм. ' + ((item.chunk_no ?? 0) + 1));
      line.innerHTML = `<span class="caret" style="visibility:hidden">▾</span><span class="ico">◦</span>` +
        `<span class="nm" title="${escapeHtml(item.snippet || '')}">${escapeHtml(head)}</span>` +
        `<span class="cnt">${item.chars || ''}</span>`;
      leaf.appendChild(line);
      return leaf;
    };
    // у книг (ПМИ, Excel) листы — отдельный уровень: иначе названия пунктов теряются
    const sheets = [...new Set(data.items.map((i) => i.sheet || ''))];
    if (sheets.length <= 1) {
      data.items.forEach((item) => kids.appendChild(mkLeaf(item)));
      return data;
    }
    sheets.forEach((sh) => {
      const items = data.items.filter((i) => (i.sheet || '') === sh);
      if (!items.length) return;
      const group = el('div', 'node closed');
      group.dataset.group = sh || 'без листа';
      group.dataset.docSource = docEl.dataset.docSource;
      const line = el('div', 'line');
      line.innerHTML = `<span class="caret">▾</span><span class="ico">▦</span>` +
        `<span class="nm" title="${escapeHtml(sh || 'без листа')}">${escapeHtml(sh || 'без листа')}</span>` +
        `<span class="cnt">${nfmt(items.length)}</span>`;
      const gkids = el('div', 'kids');
      items.forEach((item) => gkids.appendChild(mkLeaf(item)));
      group.appendChild(line);
      group.appendChild(gkids);
      kids.appendChild(group);
    });
    return data;
  } catch (e) {
    kids.innerHTML = '';
    kids.appendChild(el('div', 'err', String(e.message || e)));
  }
}

function renderTree() {
  const box = $('#tab-tree');
  box.innerHTML = '';
  // метки исключённого подтягиваются один раз и перерисовывают дерево —
  // без ожидания: сначала показываем как есть, потом добавляем статусы
  if (!excludedLoaded) loadExclusions().then(() => { if (excludedLoaded) renderTree(); });
  if (!state.sources.length) {
    box.appendChild(el('div', 'loading', 'источников нет — индекс пуст?'));
    return;
  }
  // корни дерева — только самостоятельные источники: страницы-реестры Confluence
  // приходят с `parent` и показываются ВНУТРИ своего пространства, а не отдельными узлами
  // алфавитный порядок корней: по объёму искать нужный источник глазами неудобно
  const roots = state.sources.filter((s) => !s.parent).slice().sort(sourceSort);
  const list = treeQ
    ? roots.filter((s) => (sourceLabel(s.source) + ' ' + s.source + ' ' +
                           (s.label || '')).toLowerCase().includes(treeQ.toLowerCase()))
    : roots;
  if (!list.length) {
    box.appendChild(el('div', 'loading', 'корпус не найден по фильтру'));
    return;
  }
  list.forEach((src) => {
    const node = corpusNode(src);
    const opened = state.treeSource === src.source;
    if (!opened) node.classList.add('closed');
    box.appendChild(node);
    if (opened) loadDocs(node, src);
  });
}

// раскрыть свёрнутые узлы-предки (раздел Confluence, лист книги, документ),
// не заходя выше `stop`: у невидимого узла rect нулевой и scrollIntoView не работает
function expandAncestors(node, stop) {
  let p = node.parentElement;
  while (p && p !== stop) {
    if (p.classList && p.classList.contains('node')) p.classList.remove('closed');
    p = p.parentElement;
  }
}

// «Показать в дереве» из ленты: раскрыть корпус, документ, фрагмент
export async function reveal(hit) {
  if (!hit || hit.source == null) return;
  if (isCollapsed()) expand('tree'); else activateTab('tree');
  treeQ = '';
  $('#treeQ').value = '';
  renderTree();
  // Где фрагмент живёт в дереве, знает сервер (/api/locate): у почты узел — цепочка
  // писем, у книг (ПМИ, Excel, «Мастер-файл») — файл, а doc_id фрагмента там ключ листа,
  // у страницы-под-источника Confluence — пространство. Клиент эти правила не повторяет.
  let loc = null;
  try {
    loc = await api('/api/locate?' + qs({ id: hit.id }));
  } catch (e) { loc = null; }
  const target = loc ? loc.tree_source : (hit.source === 'email_thread' ? 'email' : hit.source);
  const corpus = document.querySelector(`#tab-tree .node[data-source="${CSS.escape(target)}"]`);
  if (!corpus) return;
  corpus.classList.remove('closed');
  state.treeSource = target;
  await loadDocs(corpus, state.sources.find((s) => s.source === target) || { source: target, docs: 0, chunks: 0 });

  let docKey = loc ? loc.doc_id : (hit.file || hit.doc_id);
  let docEl = corpus.querySelector(`.node[data-doc="${CSS.escape(String(docKey))}"]`);
  if (!docEl) {
    // один запрос вместо перебора страниц: сервер отдаёт страницу с нужным документом
    const src = state.sources.find((s) => s.source === target) || { source: target, docs: 0, chunks: 0 };
    try {
      const page = await api('/api/tree?' + qs({ source: target, limit: 100, doc_id: docKey }));
      // found:false — ключ не из этого дерева; кэш и список документов корпуса НЕ трогаем,
      // иначе пустая страница затирала уже отрисованный (правильный) список
      if (page.found === false) {
        toast('Документ не найден в дереве');
        return;
      }
      docCache.set(target, { items: page.items, total: page.total, offset: page.offset, hasMore: page.has_more });
      renderDocs(corpus, src, docCache.get(target));
      docEl = corpus.querySelector(`.node[data-doc="${CSS.escape(String(docKey))}"]`);
    } catch (e) {
      toast('Документ не найден в дереве');
      return;
    }
  }
  if (!docEl) { toast('Документ не найден в дереве'); return; }
  docEl.classList.remove('closed');
  // страница Confluence лежит внутри свёрнутого раздела, книга — внутри корпуса:
  // без раскрытия предков узел есть в DOM, но невидим (rect нулевой)
  expandAncestors(docEl, corpus);
  await loadChunks(docEl);
  let chunkEl = docEl.querySelector(`.line.chunk[data-id="${hit.id}"]`);
  if (!chunkEl) {
    // фрагмент внутри листа книги — раскрываем группы, чтобы он появился в DOM
    docEl.querySelectorAll('.node[data-group]').forEach((g) => g.classList.remove('closed'));
    chunkEl = docEl.querySelector(`.line.chunk[data-id="${hit.id}"]`);
  }
  if (chunkEl) {
    // лист (группа) может быть свёрнут, хотя строка уже в DOM: rect нулевой и прокрутка
    // к невидимому узлу не срабатывает — раскрываем предков найденного фрагмента
    expandAncestors(chunkEl, docEl);
  }
  document.querySelectorAll('.line.chunk').forEach((l) => l.classList.remove('sel'));
  if (chunkEl) {
    chunkEl.classList.add('sel');
    chunkEl.scrollIntoView({ block: 'center' });
  }
  openChunk(hit.id);
}

// --------------------------------------------------------------------- источники

function renderSourcesTable() {
  // Панель источников ведёт sources.js (реестр, загрузка файлов, ингест).
  // Здесь только сигнал: агрегаты обновились — перечитай реестр.
  document.dispatchEvent(new CustomEvent('kb:sources-refresh'));
}

// --------------------------------------------------------------------- init

// --------------------------------------------------------------------- лента
// Сплошной просмотр фрагментов по отбору: источник, период, автор, текст.
// Не поиск с ранжированием, а «что лежит в базе» — в хронологии и постранично.

const bState = { offset: 0, total: 0, order: 'asc', inited: false, chatsLoaded: false };

function bQuery(extra = {}) {
  // Единый отбор: лента берёт те же источники/даты/автора/вложения, что и поиск.
  // Иначе получались две разные панели фильтров с разным поведением.
  const all = state.sources.length > 0 && state.selected.size >= state.sources.length;
  const params = {
    from: state.from || null,
    to: state.to || null,
    author: splitAuthors(state.author),
    chat: state.chat || null,
    section: state.section || null,
    under: Array.from(state.under || []),
    docs: Array.from(state.docs ? state.docs.keys() : []),
    q: $('#bQ').value.trim() || null,
    att: state.onlyAtt ? 1 : null,
    sort: $('#bSort').value,
    order: bState.order,
    limit: 50,
    ...extra
  };
  if (!all) params.source = state.selected.size ? Array.from(state.selected) : ['__none__'];
  return qs(params);
}

function splitAuthors(value) {
  return (value || '').split(',').map((s) => s.trim()).filter(Boolean);
}

function bWhen(it) {
  if (!it.date) return '—';
  const d = ruDate(it.date.slice(0, 10));
  const t = it.date.slice(11, 16);
  return t ? `${d} ${t}` : d;
}

function addBrowseItem(it, query) {
  const row = el('div', 'bitem');
  row.dataset.id = it.id;
  row.tabIndex = -1;
  const head = el('div', 'bhead');
  head.innerHTML = `<span class="bwhen">${escapeHtml(bWhen(it))}</span>` +
    `<span class="bsrc">${escapeHtml(sourceLabel(it.source))}</span>` +
    `<span class="btitle" title="${escapeHtml(it.title || '')}">${escapeHtml(it.title || '')}</span>` +
    `<span class="bchars">${nfmt(it.chars)}</span>`;
  // отбор по тексту подсвечивается в сниппете: тот же приём, что в выдаче и в TUI
  const snip = el('div', 'bsnip');
  snip.innerHTML = highlightHtml(it.snippet || '', query);
  row.appendChild(head);
  row.appendChild(snip);
  row.onclick = () => pickBrowse(row);
  $('#bList').appendChild(row);
}

// ------------------------------------------------- навигация по ленте стрелками
// Список ленты — это найденные фрагменты, и ↑/↓ должны перебирать ИХ, а не крутить
// полосу прокрутки панели. Активная строка помечается .picked, фрагмент сразу
// открывается в нижней панели — так выдача просматривается без мыши.
function browseItems() {
  return Array.from(document.querySelectorAll('#bList .bitem'));
}

function browseVisible() {
  const tab = $('#tab-browse');
  return Boolean(tab) && tab.style.display !== 'none';
}

function pickBrowse(row) {
  if (!row) return;
  document.querySelectorAll('#bList .bitem').forEach((x) => x.classList.remove('picked'));
  row.classList.add('picked');
  row.tabIndex = -1;
  // фокус на строке: дальше ↑/↓ перебирают фрагменты, а не прокручивают панель
  row.focus({ preventScroll: true });
  row.scrollIntoView({ block: 'nearest' });
  openChunk(Number(row.dataset.id));
}

async function loadBrowse(reset = true) {
  const list = $('#bList');
  const filter = $('#bQ').value.trim();     // отбор по тексту: им же подсвечиваем совпадения
  state.highlight = filter;
  if (reset) {
    bState.offset = 0;
    list.innerHTML = '';
    list.appendChild(el('div', 'loading', 'читаю…'));
  }
  try {
    const data = await api('/api/browse?' + bQuery({ offset: bState.offset }));
    if (reset) list.innerHTML = '';
    bState.total = data.total;
    bState.offset += data.items.length;
    data.items.forEach((it) => addBrowseItem(it, filter));
    if (!bState.offset) list.appendChild(el('div', 'loading', 'по такому отбору фрагментов нет'));
    $('#bStat').textContent = `найдено ${nfmt(data.total)} · показано ${nfmt(bState.offset)}`;
    const more = $('#bMore');
    more.style.display = data.has_more ? '' : 'none';
    more.textContent = `ещё ${nfmt(Math.min(50, data.total - bState.offset))} из ${nfmt(data.total)}`;
  } catch (e) {
    list.innerHTML = '';
    list.appendChild(el('div', 'err', String(e.message || e)));
  }
}

function prepareBrowse() {
  // отбор общий (левая панель): при входе на вкладку просто перечитываем ленту
  loadBrowse(true);
}

// отбор по чату теперь общий (левая панель), отдельный список для ленты не нужен

export function initTree() {
  const pane = $('#treePane');

  // отбор документов изменился (плашки фильтра, снятие источника): обновить ◼/◻
  document.addEventListener('kb:docs-pruned', () => syncDocPicks());
  document.addEventListener('kb:docs-changed', () => syncDocPicks());

  // смена проекта: кэш документов и листьев устарел — дерево собираем заново
  document.addEventListener('kb:project-changed', () => {
    docCache.clear();
    renderTree();
  });

  // разделитель между списком и текстом фрагмента: тянем — меняем высоту просмотра
  const det = $('#detail');
  const dz = $('#dResizer');
  let dDrag = false;
  dz.addEventListener('mousedown', (e) => {
    dDrag = true;
    e.preventDefault();
    document.body.style.userSelect = 'none';
  });
  window.addEventListener('mousemove', (e) => {
    if (!dDrag) return;
    const box = pane.getBoundingClientRect();
    const h = Math.max(120, Math.min(box.height - 160, box.bottom - e.clientY));
    det.style.maxHeight = 'none';
    det.style.height = h + 'px';
    det.style.flex = '0 0 auto';
  });
  window.addEventListener('mouseup', () => {
    if (!dDrag) return;
    dDrag = false;
    document.body.style.userSelect = '';
    try { localStorage.setItem('kb.detH', Math.round(det.getBoundingClientRect().height)); } catch (e) { /* ok */ }
  });

  // вкладка «Лента»: фильтры и подгрузка страниц
  $('#bApply').onclick = () => loadBrowse(true);
  $('#bMore').onclick = () => loadBrowse(false);
  $('#bSort').addEventListener('change', () => loadBrowse(true));
  let qDebounce = null;
  $('#bQ').addEventListener('input', () => {
    clearTimeout(qDebounce);
    qDebounce = setTimeout(() => loadBrowse(true), 350);
  });
  $('#bDir').onclick = () => {
    bState.order = bState.order === 'asc' ? 'desc' : 'asc';
    $('#bDir').textContent = bState.order === 'asc' ? '↑' : '↓';
    loadBrowse(true);
  };

  // вкладки и сворачивание
  $('#tabs').addEventListener('click', (e) => {
    const tab = e.target.closest('.tab');
    if (tab) { activateTab(tab.dataset.tab); return; }
    if (e.target.closest('#collapseBtn')) collapse();
    if (e.target.closest('#closeNodes')) {
      document.querySelectorAll('#tab-tree .node').forEach((n) => n.classList.add('closed'));
      state.treeSource = null;
    }
  });
  $('#rail').addEventListener('click', (e) => {
    const btn = e.target.closest('button');
    if (!btn) return;
    expand(btn.dataset.expand || '');
  });
  $('#dClose').onclick = closeDetail;

  // ленивое дерево
  $('#tab-tree').addEventListener('click', async (e) => {
    const corpusLine = e.target.closest('.node[data-source] > .line');
    if (corpusLine) {
      const node = corpusLine.parentElement;
      if (e.target.closest('button')) {
        document.dispatchEvent(new CustomEvent('kb:source-open',
          { detail: { slug: node.dataset.source } }));
        return;
      }
      const src = state.sources.find((s) => s.source === node.dataset.source);
      if (!src) return;
      const willOpen = node.classList.contains('closed');
      node.classList.toggle('closed');
      if (willOpen) {
        state.treeSource = node.dataset.source;
        await loadDocs(node, src);
      } else if (state.treeSource === node.dataset.source) {
        state.treeSource = null;
      }
      return;
    }
    const docLine = e.target.closest('.node[data-doc] > .line');
    // группа-лист внутри книги (ПМИ, Excel): раскрывается без запроса
    const groupLine = !docLine ? e.target.closest('.node[data-group] > .line') : null;
    if (groupLine) {
      groupLine.parentElement.classList.toggle('closed');
      return;
    }
    if (docLine) {
      const node = docLine.parentElement;
      const willOpen = node.classList.contains('closed');
      node.classList.toggle('closed');
      if (willOpen) {
        const data = await loadChunks(node);
        // документ из одного фрагмента раскрывать незачем — сразу открываем его
        if (data && data.items && data.items.length === 1) openChunk(data.items[0].id);
      }
      return;
    }
    const chunkLine = e.target.closest('.line.chunk');
    if (chunkLine) {
      document.querySelectorAll('.line.chunk').forEach((l) => l.classList.remove('sel'));
      chunkLine.classList.add('sel');
      openChunk(Number(chunkLine.dataset.id));
    }
  });

  // фильтр дерева: по корпусам или по открытому корпусу
  let timer = null;
  $('#treeQ').addEventListener('input', (e) => {
    clearTimeout(timer);
    const value = e.target.value.trim();
    timer = setTimeout(async () => {
      treeQ = value;
      if (state.treeSource && docCache.size) {
        const src = state.sources.find((s) => s.source === state.treeSource);
        const node = document.querySelector(`#tab-tree .node[data-source="${CSS.escape(state.treeSource)}"]`);
        docCache.delete(state.treeSource);
        if (node && src) { node.classList.remove('closed'); await loadDocs(node, src, true); }
      } else {
        renderTree();
      }
    }, 220);
  });

  // сворачивание/ширина
  try {
    if (localStorage.getItem('kb.tree') === '1') pane.classList.add('collapsed');
    const w = Number(localStorage.getItem('kb.treeW'));
    if (w && localStorage.getItem('kb.tree') !== '1') pane.style.setProperty('--tree-w', w + 'px');
  } catch (e) { /* приватный режим */ }

  const rz = $('#resizer');
  let dragging = false;
  rz.addEventListener('mousedown', (e) => { dragging = true; e.preventDefault(); document.body.style.userSelect = 'none'; });
  window.addEventListener('mousemove', (e) => {
    if (!dragging) return;
    const width = Math.max(300, Math.min(860, window.innerWidth - e.clientX));
    pane.style.setProperty('--tree-w', width + 'px');
  });
  window.addEventListener('mouseup', () => {
    if (!dragging) return;
    dragging = false;
    document.body.style.userSelect = '';
    try { localStorage.setItem('kb.treeW', Math.round(pane.getBoundingClientRect().width)); } catch (e) { /* ok */ }
  });
  rz.addEventListener('dblclick', () => {
    pane.style.setProperty('--tree-w', '472px');
    try { localStorage.setItem('kb.treeW', 472); } catch (e) { /* ok */ }
  });
  window.addEventListener('keydown', (e) => {
    if (e.altKey && (e.key === 'd' || e.key === 'D' || e.key === 'в' || e.key === 'В')) {
      e.preventDefault();
      isCollapsed() ? expand('') : collapse();
      return;
    }
    // Лента: ↑/↓ листают найденные фрагменты по списку (а не полосу прокрутки панели).
    // В полях ввода стрелки остаются стрелками — там они двигают курсор.
    if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && !e.altKey && !e.ctrlKey && !e.metaKey) {
      const t = e.target;
      const editing = t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' ||
                            t.tagName === 'SELECT' || t.isContentEditable);
      if (!editing && !isCollapsed() && browseVisible()) {
        const items = browseItems();
        if (items.length) {
          const dir = e.key === 'ArrowDown' ? 1 : -1;
          let i = items.findIndex((x) => x.classList.contains('picked'));
          // без активной строки ↓ берёт первую, ↑ — последнюю
          const next = i < 0 ? items[dir > 0 ? 0 : items.length - 1] : items[i + dir];
          if (next) {
            e.preventDefault();
            pickBrowse(next);
            return;
          }
        }
      }
    }
    if (!detailOpen) return;
    if (e.altKey && e.key === 'ArrowLeft' && dNeighbors.prev) {
      e.preventDefault();
      openChunk(dNeighbors.prev);
    }
    if (e.altKey && e.key === 'ArrowRight' && dNeighbors.next) {
      e.preventDefault();
      openChunk(dNeighbors.next);
    }
  });

  document.addEventListener('hermes:tree-ready', () => {});
}

export function renderTreePanel() {
  renderTree();
  renderSourcesTable();
}
