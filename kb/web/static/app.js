// Каркас страницы: тема, проект, источники, состояние индекса.
import { $, api, qs, state, sourceLabel, sourceLeaf, sourceSort, nfmt, toast, ruDate,
         escapeHtml, el } from './util.js';
import { initChat, applyMode } from './chat.js';
import { initTree, renderTreePanel, activateTab } from './tree.js';
import { initSources, openSourceDialog, loadRegistry, refreshSources } from './sources.js';
import { initJobs } from './jobs.js';
import { initSetup } from './setup.js';
import { initAnalysis } from './analysis.js';

// ------------------------------------------------------------------ тема

function initTheme() {
  let saved = null;
  try { saved = localStorage.getItem('kb.theme'); } catch (e) { /* приватный режим */ }
  if (saved) document.documentElement.dataset.theme = saved;
  $('#theme').onclick = () => {
    const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    document.documentElement.dataset.theme = next;
    try { localStorage.setItem('kb.theme', next); } catch (e) { /* ok */ }
  };
}

// ------------------------------------------------------------------ источники

// Отбор источников: в строке — кнопка-сводка и короткие плашки только выбранных.
// Полный список (с поиском, группами и счётчиками) живёт в поповере: у проекта
// бывает 30–40 корпусов, и плашка на каждый занимала весь экран, выдавливая поле
// поиска за нижний край панели.
const SRC_NUM_RE = /^\s*(\d{1,2}(?:[._]\d{1,2})*)\s*[.\-–—:]?\s*/;

// Название источника бывает составным: «01 Методические рекомендации · 01.1
// Международные организации». Для плашек и списка берём нижний уровень и номер
// из него — иначе все «01.x» выглядят одинаково.
function srcParts(s) {
  const full = String(s.label || sourceLabel(s.source) || s.source);
  const leaf = sourceLeaf({ source: s.source, label: full });
  const m = leaf.match(SRC_NUM_RE);
  let num = m ? m[1].replace('_', '.') : '';
  const rest = m ? leaf.slice(m[0].length).trim() : leaf;
  // номер бывает и вторым словом: «Кейсы 03.1 Доверие» — код всё равно номер
  if (!num) {
    const t = rest.split(/\s+/);
    if (t.length > 1 && /^\d{1,2}(?:[._]\d{1,2})*$/.test(t[1])) num = t[1].replace('_', '.');
  }
  return { full, leaf, num, rest };
}

// Короткая метка источника: номер («01.1», «03.04»), иначе — первые слова.
// Одинаковые номера у разных корпусов различаем началом названия.
function shortLabels(items) {
  const out = new Map();
  const seen = new Map();
  items.forEach((s) => {
    const p = srcParts(s);
    if (!p.num) {
      out.set(s.source, p.rest.split(/\s+/).slice(0, 2).join(' ').slice(0, 16));
      return;
    }
    const dup = (seen.get(p.num) || 0) + 1;
    seen.set(p.num, dup);
    out.set(s.source, dup > 1 ? `${p.num} · ${p.rest.slice(0, 9)}` : p.num);
  });
  return out;
}

function sourcesForChips() {
  return state.sources.filter((s) => !s.parent).slice()
    .sort((a, b) => sourceSort({ source: a.source, label: a.label },
                               { source: b.source, label: b.label }));
}

function chipsRender() {
  const items = sourcesForChips();
  const sel = items.filter((s) => state.selected.has(s.source));
  const all = items.length > 0 && sel.length === items.length;

  const box = $('#chipsSel');
  if (box) {
    box.innerHTML = '';
    if (!all && sel.length) {
      const shorts = shortLabels(items);
      sel.slice(0, 12).forEach((s) => {
        const full = s.label || sourceLabel(s.source);
        const chip = el('span', 'chip on');
        chip.dataset.src = s.source;
        chip.title = `${full} · ${nfmt(s.chunks)} фрагментов · клик — оставить только этот`;
        chip.innerHTML = `<span class="k">${escapeHtml(shorts.get(s.source) || '')}</span>` +
          `<span class="n">${nfmt(s.chunks)}</span><b class="x" title="убрать из отбора">×</b>`;
        box.appendChild(chip);
      });
      if (sel.length > 12) {
        const more = el('span', 'chip more', `+${sel.length - 12}`);
        more.title = `ещё ${sel.length - 12} источников — открыть список`;
        more.dataset.more = '1';
        box.appendChild(more);
      }
    }
  }
  syncSourceLabel();
  syncScope();
  if (typeof loadSections === 'function') loadSections();
}

// Подпись кнопки-сводки: сколько источников в отборе.
function syncSourceLabel() {
  const items = sourcesForChips();
  const sel = items.filter((s) => state.selected.has(s.source));
  const lbl = $('#srcLabel');
  if (lbl) {
    const all = items.length > 0 && sel.length === items.length;
    lbl.textContent = !sel.length ? 'все источники'
      : all ? `все источники · ${items.length}`
            : `источники: ${sel.length} из ${items.length}`;
  }
  const btn = $('#srcBtn');
  if (btn) {
    btn.classList.toggle('on', sel.length > 0 && sel.length < items.length);
    btn.title = !sel.length ? 'Ничего не отобрано — поиск по всем источникам'
      : `Отобрано ${sel.length} из ${items.length}: полный список с поиском`;
  }
  const cnt = $('#srcCount');
  if (cnt) {
    cnt.textContent = !sel.length ? 'ничего не отобрано — ищем по всем'
      : `выбрано: ${sel.length} из ${items.length}`;
  }
}

// ------------------------------------------------ поповер отбора источников

let srcQ = '';
// раскрытые группы (номер раздела): по умолчанию свёрнуты — иначе 40+ строк
// в списке приходится прокручивать, не видя структуры
const SRC_GROUPS_OPEN = new Set();

// Группировка «по умолчанию» — по общему началу названия, а не по номеру:
// «01.1 Методические рекомендации…», «03.2 Методические рекомендации…» и
// «04.1 Методические рекомендации…» лежат в разных разделах, но это один тип
// методички — искать их удобнее вместе. Номер остаётся в строке источника.
const LEAD_STOP = new Set(['по', 'и', 'для', 'в', 'на', 'с', 'о', 'об', 'от', 'к', 'из',
  'при', 'или', 'за', 'под', 'над', 'как', 'the', 'of', 'and', 'a', 'to', 'in']);

// токен-код раздела: «03.1», «03.04», «01.» — часть нумерации, а не названия
const CODE_TOKEN = /^\d{1,2}(?:[._]\d{1,2})*[.)]?$/;

function sourcePrefix(s) {
  const p = srcParts(s);
  // Группируем по верхнему уровню названия: «01 Методические рекомендации ·
  // 01.1 Международные организации» — это «Методические рекомендации», а не
  // «Международные организации» (тот же корпус в другом проекте назван иначе).
  const head = String(p.full).split('·')[0].replace(SRC_NUM_RE, '').trim();
  const words = (head || p.rest).split(/\s+/).filter(Boolean);
  const picked = [];
  for (const w of words) {
    // код обрывает префикс: «Кейсы 03.1 Доверие» и «Кейсы 03.2 …» — одна
    // группа «Кейсы», а не по группе на каждый кейс
    if (CODE_TOKEN.test(w)) break;
    // служебное слово обрывает префикс: «Отчеты с использованием…» → «Отчеты»
    if (picked.length && LEAD_STOP.has(w.toLowerCase())) break;
    picked.push(w);
    if (picked.length >= 2) break;
  }
  return picked.join(' ') || head || p.rest;
}

function capitalize(s) {
  const t = String(s || '');
  return t ? t[0].toUpperCase() + t.slice(1) : t;
}


// Чекбокс группы отражает состав: все / никто / часть (indeterminate).
function updateGroupState(grp) {
  if (!grp) return;
  const boxes = Array.from(grp.querySelectorAll('.pop-kids input'));
  const on = boxes.filter((b) => b.checked).length;
  const gb = grp.querySelector('.pop-head-row input');
  if (!gb) return;
  gb.checked = on === boxes.length;
  gb.indeterminate = on > 0 && on < boxes.length;
  grp.classList.toggle('part', on > 0 && on < boxes.length);
}

// Строка источника. Префикс группы («Методические рекомендации») в подписи не
// повторяем — он уже в заголовке: иначе имя занимает две ширины списка и
// обрезается на самом интересном месте. Полное имя остаётся в подсказке.
function stripPrefix(text, prefix) {
  const t = String(text || '');
  const p = String(prefix || '');
  if (!p || !t.toLowerCase().startsWith(p.toLowerCase())) return t;
  const rest = t.slice(p.length).replace(/^[\s,.:;—–-]+/, '');
  // Снимаем префикс, только если остаётся фраза. Одно слово («…эффективности»)
  // без префикса не читается — тогда показываем название целиком.
  const words = rest.split(/\s+/).filter(Boolean);
  return words.length >= 2 ? rest : t;
}

function srcRow(s, prefix) {
  const p = srcParts(s);
  const row = el('label', 'pop-row');
  const cb = document.createElement('input');
  cb.type = 'checkbox';
  cb.checked = state.selected.has(s.source);
  // в колонке кода — только настоящий номер: подставлять сюда начало названия
  // значит дублировать его же в тексте строки
  const code = el('span', 'code', p.num || '');
  let text = stripPrefix(p.rest, prefix);
  // номер уже стоит в колонке кода — в тексте он лишний («03.1 Доверие» при
  // колонке «03.1» читалось бы дважды)
  if (p.num) {
    const esc = p.num.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    text = text.replace(new RegExp('(^|\\s)' + esc + '(?=\\s|$|[.,;:])'), ' ')
      .replace(/\s{2,}/g, ' ').trim();
  }
  if (text.length < 3) text = stripPrefix(p.rest, prefix);
  const nm = el('span', 'nm', text);
  nm.title = p.full;
  cb.onchange = () => {
    if (cb.checked) state.selected.add(s.source);
    else state.selected.delete(s.source);
    row.classList.toggle('off', !cb.checked);
    updateGroupState(row.closest('.pop-grp'));
    chipsRender();
  };
  row.appendChild(cb);
  row.appendChild(code);
  row.appendChild(nm);
  row.appendChild(el('span', 'cnt', nfmt(s.chunks || 0)));
  row.classList.toggle('off', !cb.checked);
  return row;
}

// Группа = раздел («01 · Методические рекомендации»): чекбокс включает/выключает
// весь раздел, стрелка разворачивает список источников внутри.
function srcGroup(key, title, members, forceOpen) {
  const grp = el('div', 'pop-grp');
  grp.dataset.key = key;
  const open = forceOpen || SRC_GROUPS_OPEN.has(key);
  grp.classList.toggle('open', open);

  const head = el('div', 'pop-row pop-head-row');
  const cb = document.createElement('input');
  cb.type = 'checkbox';
  const on = members.filter((s) => state.selected.has(s.source)).length;
  cb.checked = on === members.length;
  cb.indeterminate = on > 0 && on < members.length;
  const caret = el('span', 'grp-caret', open ? '▾' : '▸');
  const nm = el('span', 'nm', title);
  nm.title = members.map((s) => srcParts(s).full).join('\n');
  const total = members.reduce((acc, s) => acc + (s.chunks || 0), 0);
  const cnt = el('span', 'cnt', nfmt(total));
  head.appendChild(cb);
  head.appendChild(caret);
  head.appendChild(nm);
  head.appendChild(cnt);

  cb.onchange = () => {
    members.forEach((s) => (cb.checked ? state.selected.add(s.source) : state.selected.delete(s.source)));
    renderSrcList();
    chipsRender();
  };
  head.onclick = (e) => {
    if (e.target === cb) return;              // галочку обрабатывает onchange
    const kids = grp.querySelector('.pop-kids');
    const nowOpen = kids.hidden;
    kids.hidden = !nowOpen;
    caret.textContent = nowOpen ? '▾' : '▸';
    grp.classList.toggle('open', nowOpen);
    if (nowOpen) SRC_GROUPS_OPEN.add(key);
    else SRC_GROUPS_OPEN.delete(key);
  };

  const kids = el('div', 'pop-kids');
  kids.hidden = !open;
  const prefix = key === '~other' ? '' : title;
  members.forEach((s) => kids.appendChild(srcRow(s, prefix)));
  grp.appendChild(head);
  grp.appendChild(kids);
  return grp;
}

function renderSrcList() {
  const box = $('#srcList');
  if (!box) return;
  const items = sourcesForChips();
  const q = srcQ.trim().toLowerCase();
  const shown = items.filter((s) => {
    if (!q) return true;
    const p = srcParts(s);
    return (p.full + ' ' + p.leaf + ' ' + s.source).toLowerCase().includes(q);
  });
  box.innerHTML = '';
  if (!shown.length) {
    box.appendChild(el('div', 'loading', q ? 'ничего не найдено' : 'источников нет'));
    syncSourceLabel();
    return;
  }
  // При поиске — плоский список без групп: пользователь ищет конкретный
  // источник, и «Прочее · 2» из результатов только мешает.
  if (q) {
    shown.forEach((s) => box.appendChild(srcRow(s, '')));
    syncSourceLabel();
    return;
  }
  // Группы — по общему началу названия. Одиночки (уникальный префикс) собираем
  // в «Прочее», чтобы список не превращался в десяток групп из одной строки.
  const groups = new Map();
  shown.forEach((s) => {
    const title = sourcePrefix(s);
    const key = title.toLowerCase();
    if (!groups.has(key)) groups.set(key, { title, members: [] });
    groups.get(key).members.push(s);
  });
  const loose = [];
  groups.forEach((g, key) => {
    if (g.members.length > 1) return;
    groups.delete(key);
    loose.push(...g.members);
  });
  groups.forEach((g, key) => {
    // при поиске состав групп меняется — раскрываем то, что нашли
    box.appendChild(srcGroup(key, capitalize(g.title), g.members, false));
  });
  // Одиночки выводим строками верхнего уровня: группа из одного источника —
  // лишний уровень вложенности и лишний клик, чтобы до него добраться.
  loose.forEach((s, i) => {
    const row = srcRow(s, '');
    if (i === 0 && groups.size) row.classList.add('solo-first');
    box.appendChild(row);
  });
  syncSourceLabel();
}

function initSourceFilter() {
  const btn = $('#srcBtn');
  const pop = $('#srcPop');
  if (!btn || !pop) return;
  const toggle = (show) => {
    const open = show === undefined ? pop.classList.contains('hidden') : show;
    pop.classList.toggle('hidden', !open);
    btn.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (open) { renderSrcList(); $('#srcQ').focus(); }
  };
  btn.onclick = (e) => { e.stopPropagation(); toggle(); };
  document.addEventListener('click', (e) => {
    if (!pop.classList.contains('hidden') && !e.target.closest('#srcPop') && !e.target.closest('#srcBtn')) toggle(false);
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !pop.classList.contains('hidden')) { toggle(false); btn.focus(); }
  });
  $('#srcApply').onclick = () => toggle(false);
  $('#srcClose').onclick = () => toggle(false);
  $('#srcAllT').onclick = () => {
    state.sources.forEach((s) => state.selected.add(s.source));
    renderSrcList();
    chipsRender();
  };
  $('#srcNoneT').onclick = () => {
    state.selected.clear();
    renderSrcList();
    chipsRender();
  };
  $('#srcQ').addEventListener('input', (e) => {
    srcQ = e.target.value;
    renderSrcList();
  });
}


function allSelected() {
  return state.sources.length > 0 && state.sources.every((s) => state.selected.has(s.source));
}

// Какие фильтры вообще имеют смысл при текущем отборе. Раньше видимость зависела от
// кнопки «ВСЁ»: снимаешь её — пропадал раздел Confluence и «появлялся» участник
// (освобождалось место в строке), хотя состав источников не менялся.
const PEOPLE_SOURCES = ['chat', 'email', 'email_thread'];       // у кого есть автор/отправитель
const ATTACH_SOURCES = ['chat', 'email', 'email_thread', 'xlsx']; // у кого бывают вложения

function selectedBases() {
  return new Set(Array.from(state.selected).map((s) => String(s).split(':')[0]));
}

function syncFieldVisibility() {
  const bases = selectedBases();
  const has = (list) => list.some((b) => bases.has(b));
  let pruned = false;

  // Подчинённые (выбранные чаты/разделы/документы) живут отдельно от чипов источников.
  // Если источник снят, его подчинённые должны уйти вместе с ним: иначе фильтр
  // «все источники без Telegram» + «чат X» пересекается в пустое множество и выдача
  // обнуляется без единого результата.
  for (const key of Array.from(state.under || [])) {
    const pre = String(key).split(':')[0];
    const src = (pre === 'section' || pre === 'doc' || pre === 'file') ? 'confluence' : pre;
    const keep = Array.from(state.selected).some((s) => {
      const s0 = String(s);
      return s0 === src || (src === 'confluence' && s0.startsWith('confluence'));
    });
    if (!keep) {
      state.under.delete(key);
      pruned = true;
    }
  }
  if (pruned) document.dispatchEvent(new CustomEvent('kb:under-pruned'));

  // отбор документов живёт вместе со своим источником: снятый корпус должен унести
  // и документы, иначе фильтр «все источники без X» + «документ из X» пересекается
  // в пустое множество и выдача молча обнуляется
  let docsPruned = false;
  for (const [key, it] of Array.from(state.docs || new Map())) {
    const src = String(it.source || '');
    const keep = Array.from(state.selected).some((sel) => {
      const s0 = String(sel);
      if (!s0) return false;
      return s0 === src || src.startsWith(s0 + ':') || s0.startsWith(src + ':');
    });
    if (!keep) { state.docs.delete(key); docsPruned = true; }
  }
  if (docsPruned) document.dispatchEvent(new CustomEvent('kb:docs-pruned'));

  const author = $('#authorInp');
  const role = $('#roleSel');
  if (author) {
    const show = has(PEOPLE_SOURCES);
    author.hidden = !show;
    if (role) role.hidden = !show;
    // скрытый фильтр не должен продолжать резать выдачу
    if (!show && state.author) {
      state.author = '';
      author.value = '';
    }
    if (!show && state.authorRole) {
      state.authorRole = '';
      if (role) role.value = '';
    }
  }

  // Старые одиночные селекты («все чаты», «все разделы») больше не показываем:
  // их заменил единый фильтр подчинённых с мультивыбором. Элементы оставлены в DOM
  // только как хранилище значений для прежних вызовов — поэтому всегда hidden.
  const sec = $('#secSel');
  if (sec) {
    sec.hidden = true;
    if (state.section && !bases.has('confluence')) {
      state.section = '';
      sec.value = '';
    }
  }

  const chat = $('#chatSel');
  if (chat) {
    chat.hidden = true;
    if (state.chat && !bases.has('chat')) {
      state.chat = '';
      chat.value = '';
    }
  }

  // кнопка единого фильтра подчинённых: нужна там, где у источников есть подразделы
  const subBtn = $('#subBtn');
  if (subBtn) {
    const show = bases.has('chat') || bases.has('confluence');
    subBtn.hidden = !show;
    if (!show && state.under.size) {
      state.under.clear();
      updateSubButton();
    }
  }

  // «с вложениями» прячем только когда подходящих источников нет И фильтр выключен:
  // иначе включённый фильтр стало бы невозможно снять
  const att = $('#attToggle');
  if (att) att.hidden = !(has(ATTACH_SOURCES) || state.onlyAtt);
}

function syncScope() {
  syncFieldVisibility();
  const all = allSelected();
  $('#chipAll').classList.toggle('on', all);
  $('#srcCountAll').textContent = `${state.selected.size} из ${state.sources.length}`;
  const names = state.sources.filter((s) => state.selected.has(s.source)).map((s) => sourceLabel(s.source));
  const srcText = all ? 'все источники' : (names.join(', ') || 'ничего не выбрано');
  const extra = [];
  if (state.from || state.to) {
    extra.push('период: ' + (state.from ? ruDate(state.from) : 'начало') + ' — ' +
      (state.to ? ruDate(state.to) : 'сегодня'));
  }
  if (state.onlyAtt) extra.push('с вложениями');
  if (state.chat) {
    const opt = $('#chatSel') && $('#chatSel').selectedOptions[0];
    extra.push('чат: ' + (opt ? opt.textContent : state.chat));
  }
  if (state.section) {
    const label = state.section === '__none__' ? 'без раздела' : state.section;
    extra.push('раздел: ' + label);
  }
  if (state.docs && state.docs.size) {
    // в длинной сводке — первые два названия, остальное числом
    const dn = Array.from(state.docs.values()).slice(0, 2).map((it) => it.title || it.docId);
    extra.push('документы: ' + dn.join(', ') +
      (state.docs.size > 2 ? ` +${state.docs.size - 2}` : ''));
  }
  if (state.under && state.under.size) {
    const n = state.under.size;
    const names = Array.from(state.under).slice(0, 2)
      .map((k) => subLabelOf(k));
    extra.push('подчинённые: ' + names.join(', ') + (n > 2 ? ` +${n - 2}` : ''));
  }
  if (state.author) {
    const roleLabel = { author: 'автор реплик', member: 'участник' }[state.authorRole] || 'участник';
    extra.push(`${roleLabel}: ${state.author}`);
  }
  // язык синтеза виден в строке выдачи только там, где он действует — в «Синтезе»
  if (state.mode === 'ask' || state.mode === 'research') {
    const lang = (state.synthLangs || []).find((l) => l.code === state.lang);
    extra.push('язык синтеза: ' + (lang ? lang.label : state.lang) +
      (state.translateQuotes ? ' · цитаты с переводом' : ''));
  }
  $('#scopeInfo').textContent = 'выбрано: ' + srcText + (extra.length ? ' · ' + extra.join(' · ') : '');
  $('#scopeInfo').title = $('#scopeInfo').textContent;   // полный текст: в поле он обрезан
  $('#dates').classList.toggle('on', Boolean(state.from || state.to));
  $('#attToggle').classList.toggle('on', state.onlyAtt);
  docChipsRender();
}

// ------------------------------------------------------- подчинённые источники

// Единый фильтр «подчинённые»: чаты Telegram, разделы и страницы-реестры Confluence,
// файлы источников. Мультивыбор в поповере с чекбоксами — вместо двух отдельных select,
// где можно было выбрать либо один чат, либо один раздел.
let SUBITEMS = null;
let subQ = '';
const SUB_GROUPS = [
  { kind: 'chat', label: 'Чаты Telegram' },
  { kind: 'section', label: 'Разделы Confluence' },
  { kind: 'page', label: 'Страницы-реестры Confluence' },
  { kind: 'file', label: 'Файлы источников' },
];

async function loadSubitems(force = false) {
  if (SUBITEMS && !force) { renderSubitems(); return; }
  try {
    const data = await api('/api/subitems');
    SUBITEMS = data.items || (Array.isArray(data) ? data : []);
  } catch (e) { SUBITEMS = []; }
  renderSubitems();
}

function subLabelOf(key) {
  const it = (SUBITEMS || []).find((x) => x.key === key);
  return it ? it.label : String(key).replace(/^\w+:/, '');
}

function subRow(it) {
  const row = el('label', 'pop-row');
  const cb = document.createElement('input');
  cb.type = 'checkbox';
  cb.checked = state.under.has(it.key);
  cb.onchange = () => {
    if (cb.checked) state.under.add(it.key);
    else state.under.delete(it.key);
    updateSubButton();
    syncScope();
  };
  const nm = el('span', 'nm', it.label);
  nm.title = it.key;
  row.appendChild(cb);
  row.appendChild(nm);
  row.appendChild(el('span', 'cnt', nfmt(it.chunks || 0)));
  return row;
}

function renderSubitems() {
  const box = $('#subList');
  if (!box) return;
  box.innerHTML = '';
  const items = (SUBITEMS || []).filter((it) =>
    !subQ || (it.label + ' ' + it.key).toLowerCase().includes(subQ));
  if (!items.length) {
    box.appendChild(el('div', 'loading', subQ ? 'ничего не найдено' : 'подразделов нет'));
  } else {
    SUB_GROUPS.forEach((g) => {
      const group = items.filter((i) => i.kind === g.kind);
      if (!group.length) return;
      box.appendChild(el('div', 'pop-group', g.label));
      group.forEach((it) => box.appendChild(subRow(it)));
    });
  }
  updateSubButton();
}

function updateSubButton() {
  const btn = $('#subBtn');
  const lbl = $('#subLabel');
  if (!btn || !lbl) return;
  const n = state.under.size;
  btn.classList.toggle('on', n > 0);
  if (!n) {
    lbl.textContent = 'все разделы и чаты';
  } else {
    const names = Array.from(state.under).slice(0, 2).map(subLabelOf);
    lbl.textContent = names.join(', ') + (n > 2 ? ` +${n - 2}` : '');
  }
  const cnt = $('#subCount');
  if (cnt) cnt.textContent = n ? `выбрано: ${n}` : 'ничего не выбрано';
}

function initSubFilter() {
  const btn = $('#subBtn');
  const pop = $('#subPop');
  if (!btn || !pop) return;
  const toggle = (show) => {
    const open = show === undefined ? pop.classList.contains('hidden') : show;
    pop.classList.toggle('hidden', !open);
    btn.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (open) loadSubitems();
  };
  btn.onclick = (e) => { e.stopPropagation(); toggle(); };
  document.addEventListener('click', (e) => {
    if (!pop.classList.contains('hidden') && !e.target.closest('.subwrap')) toggle(false);
  });
  $('#subApply').onclick = () => toggle(false);
  $('#subClose').onclick = () => toggle(false);
  // Esc закрывает поповер — привычный способ «убрать окно», не глядя на кнопки
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !pop.classList.contains('hidden')) {
      toggle(false);
      btn.focus();
    }
  });
  $('#subClear').onclick = () => {
    state.under.clear();
    renderSubitems();
    syncScope();
  };
  $('#subQ').addEventListener('input', (e) => {
    subQ = e.target.value.trim().toLowerCase();
    renderSubitems();
  });
  updateSubButton();
  // источник снят — связанные подчинённые убраны: обновляем подпись и список
  document.addEventListener('kb:under-pruned', () => {
    renderSubitems();
    updateSubButton();
    syncScope();
  });
}

function initFilters() {
  $('#chips').addEventListener('click', (e) => {
    const chip = e.target.closest('.chip');
    if (!chip) return;
    if (chip.id === 'chipAll') {
      const turnOn = !allSelected();
      state.sources.forEach((s) => (turnOn ? state.selected.add(s.source) : state.selected.delete(s.source)));
      chipsRender();
      if (!$('#srcPop').classList.contains('hidden')) renderSrcList();
      return;
    }
    // «+N» — плашек больше, чем влезает в строку: открываем полный список
    if (chip.dataset.more) { $('#srcBtn').click(); return; }
    const src = chip.dataset.src;
    if (!src) return;
    if (e.target.closest('.x')) {
      // крестик на плашке — убрать ровно этот источник
      state.selected.delete(src);
      if (!state.selected.size) state.selected = new Set(state.sources.map((s) => s.source));
      chipsRender();
      if (!$('#srcPop').classList.contains('hidden')) renderSrcList();
      return;
    }
    // клик по самой плашке — оставить ТОЛЬКО её: так быстрее, чем снимать
    // остальные по одному, и совпадает с прежним поведением чипов
    state.selected = new Set([src]);
    chipsRender();
    if (!$('#srcPop').classList.contains('hidden')) renderSrcList();
  });

  $('#proj').addEventListener('change', (e) => {
    state.project = e.target.value || null;
    toast('Проект: ' + (e.target.options[e.target.selectedIndex].textContent || '—'));
    // дерево строится по проекту: смена фильтра должна пересобрать и его,
    // иначе слева «метка проекта», а справа документы всех проектов
    document.dispatchEvent(new CustomEvent('kb:project-changed'));
    // счётчики узлов тоже зависят от проекта — перечитываем их вместе с деревом,
    // иначе узел показывает объём всего корпуса, а раскрывается в объём проекта
    loadSources().catch(() => {});
  });

  $('#kSel').addEventListener('change', (e) => { state.k = Number(e.target.value) || 5; });

  // --- язык синтеза и перевод цитат -------------------------------------------
  // Обе настройки живут в project.yaml: панель их показывает, меняет и сохраняет
  // через /api/settings/synth, поэтому выбор действует и в CLI, и в боте.
  // На текущий ответ переключение не влияет — только на следующий вопрос.
  $('#langSel')?.addEventListener('change', async (e) => {
    const code = e.target.value;
    const name = e.target.selectedOptions[0] ? e.target.selectedOptions[0].textContent : code;
    state.lang = code;
    syncScope();
    try {
      await api('/api/settings/synth', { method: 'POST',
        body: JSON.stringify({ language: code }) });
      toast('Язык синтеза: ' + name + ' · применится к следующему вопросу');
    } catch (err) {
      toast('Не удалось сохранить язык синтеза: ' + (err.message || err));
    }
  });

  $('#tqToggle')?.addEventListener('click', async () => {
    state.translateQuotes = !state.translateQuotes;
    $('#tqToggle').classList.toggle('on', state.translateQuotes);
    $('#tqToggle').setAttribute('aria-checked', state.translateQuotes ? 'true' : 'false');
    syncScope();
    try {
      await api('/api/settings/synth', { method: 'POST',
        body: JSON.stringify({ translate_citations: state.translateQuotes }) });
      toast(state.translateQuotes
        ? 'Цитаты источников будут с переводом на язык синтеза'
        : 'Цитаты источников — в оригинале');
    } catch (err) {
      toast('Не удалось сохранить флаг перевода цитат: ' + (err.message || err));
    }
  });

  $('#attToggle').addEventListener('click', () => {
    state.onlyAtt = !state.onlyAtt;
    $('#attToggle').classList.toggle('on', state.onlyAtt);
    $('#attToggle').setAttribute('aria-checked', state.onlyAtt ? 'true' : 'false');
    try { localStorage.setItem('kb.att', state.onlyAtt ? '1' : '0'); } catch (e) { /* ok */ }
    syncScope();
  });
  // состояние переключателя переживает перезагрузку — как у «целиком»
  try {
    if (localStorage.getItem('kb.att') === '1') {
      state.onlyAtt = true;
      $('#attToggle').classList.add('on');
      $('#attToggle').setAttribute('aria-checked', 'true');
    }
  } catch (e) { /* приватный режим */ }

  $('#chatSel').addEventListener('change', (e) => {
    state.chat = e.target.value || '';
    syncScope();
  });

  $('#secSel').addEventListener('change', (e) => {
    state.section = e.target.value || '';
    // полный путь не влезает в поле — показываем его подсказкой
    e.target.title = state.section || 'Раздел Confluence: все разделы';
    syncScope();
  });

  let authorTimer = null;
  $('#authorInp').addEventListener('input', (e) => {
    clearTimeout(authorTimer);
    const value = e.target.value.trim();
    authorTimer = setTimeout(() => { state.author = value; syncScope(); }, 300);
  });
  // роль в отборе по имени: «автор реплик» (только свои сообщения) или «участник»
  $('#roleSel')?.addEventListener('change', (e) => {
    state.authorRole = e.target.value || '';
    syncScope();
  });

  const onDates = () => {
    state.from = $('#dFrom').value || '';
    state.to = $('#dTo').value || '';
    syncScope();
  };
  $('#dFrom').addEventListener('change', onDates);
  $('#dTo').addEventListener('change', onDates);
  $('#dClear').onclick = () => {
    $('#dFrom').value = '';
    $('#dTo').value = '';
    onDates();
  };

  $('#refresh').onclick = async () => {
    try {
      const info = await api('/api/warm');
      const ok = info && info.warm && info.warm.ok;
      toast('Прогрев: ' + (ok ? 'модель готова' : 'модель недоступна'));
    } catch (e) {
      toast('Не удалось прогреться: ' + (e.message || e));
    }
  };
  $('#setupBtn').onclick = () => document.dispatchEvent(new CustomEvent('kb:setup-open'));
  $('#addSrc').onclick = () => openSourceDialog(null);
}

// ------------------------------------------------------------------ загрузка данных

async function loadProjects() {
  try {
    const data = await api('/api/projects');
    const sel = $('#proj');
    sel.innerHTML = '';
    data.items.forEach((p) => {
      const opt = document.createElement('option');
      opt.value = p.key;
      opt.textContent = p.name;
      if (p.key === data.default) opt.selected = true;
      sel.appendChild(opt);
    });
    state.project = data.default;
  } catch (e) {
    toast('Проекты не загрузились: ' + (e.message || e));
  }
}

// Язык синтеза и перевод цитат: значения из project.yaml (llm.answer_language,
// llm.translate_citations) и варианты для селекта — из llm.languages.
async function loadSynthSettings() {
  try {
    const d = await api('/api/settings/synth');
    state.synthLangs = d.languages || [];
    state.lang = d.language || '';
    state.translateQuotes = !!d.translate_citations;
  } catch (e) {
    // настройка не критична для поиска: панель работает и без неё, поля скрыты
    state.synthLangs = [];
  }
  renderSynthOpts();
}

function renderSynthOpts() {
  const sel = $('#langSel');
  const tq = $('#tqToggle');
  const empty = !(state.synthLangs || []).length;
  if (sel) {
    sel.hidden = empty;
    sel.innerHTML = (state.synthLangs || []).map((l) =>
      `<option value="${escapeHtml(l.code)}">${escapeHtml(l.label)}</option>`).join('');
    if (!empty && state.lang) sel.value = state.lang;
  }
  if (tq) {
    tq.hidden = empty;
    tq.classList.toggle('on', state.translateQuotes);
    tq.setAttribute('aria-checked', state.translateQuotes ? 'true' : 'false');
  }
  syncScope();
}

async function loadSources() {
  // проект передаётся: узел дерева и чип обязаны показывать столько, сколько лежит
  // под ними при текущем отборе проекта (иначе «27 · 11 441» раскрывается в 23 · 4 456)
  const data = await api('/api/sources?' + qs({ project: state.project || '' }));
  state.sources = data;
  state.selected = new Set(data.map((s) => s.source));
  chipsRender();
  renderTreePanel();
  $('#srcCountAll').textContent = `${state.selected.size} из ${state.sources.length}`;
}

async function loadChats() {
  try {
    const data = await api('/api/chats');
    const sel = $('#chatSel');
    sel.innerHTML = '<option value="">все чаты</option>';
    data.forEach((c) => {
      const opt = document.createElement('option');
      opt.value = c.doc_id;
      opt.textContent = `${c.title} · ${nfmt(c.chunks)}`;
      sel.appendChild(opt);
    });
  } catch (e) { /* фильтр не критичен */ }
}

async function loadSections() {
  // Раздел Confluence — тот же приём, что «только этот чат» у Telegram. Список путей
  // приходит плоским («A / B / C»), поэтому уровень показываем отступом, а фильтр на
  // сервере берёт раздел вместе со всеми вложенными подразделами.
  // Видимостью поля управляет syncFieldVisibility (по составу выбранных источников),
  // здесь — только содержимое списка.
  const sel = $('#secSel');
  if (!sel) return;
  const conf = Array.from(state.selected).filter((s) => String(s).startsWith('confluence'));
  if (!conf.length) {
    state.section = '';
    sel.innerHTML = '';
    return;
  }
  try {
    const data = await api('/api/sections' + (conf.length === 1 ? '?source=' + encodeURIComponent(conf[0]) : ''));
    sel.innerHTML = '<option value="">все разделы</option>';
    data.forEach((s) => {
      const opt = document.createElement('option');
      opt.value = s.path;
      opt.textContent = `${'\u00A0\u00A0'.repeat(Math.max(0, s.depth - 1))}${s.label} · ${nfmt(s.chunks)}`;
      opt.title = s.path;
      sel.appendChild(opt);
    });
    sel.value = state.section || '';
    if (sel.value !== (state.section || '')) state.section = '';
    sel.title = state.section || 'Раздел Confluence: все разделы';
  } catch (e) { /* фильтр не критичен */ }
}

async function loadAuthors() {
  try {
    const data = await api('/api/authors');
    const dl = $('#authorList');
    dl.innerHTML = '';
    data.forEach((a) => {
      const opt = document.createElement('option');
      opt.value = a.name;
      // человек, а не написание: подсказка показывает, откуда он и чем ещё писался
      // («Малов В.», «Малов В.А.» — один и тот же автор)
      const extra = (a.aliases || []).length > 1
        ? ` · ещё: ${a.aliases.filter((x) => x !== a.name).slice(0, 3).join(', ')}` : '';
      opt.label = `${a.source || ''} · ${nfmt(a.chunks)}${extra}`;
      opt.title = (a.aliases || []).join(' · ');
      dl.appendChild(opt);
    });
  } catch (e) { /* фильтр не критичен */ }
}

async function loadStats() {
  try {
    const data = await api('/api/stats');
    const total = (data.coverage && data.coverage.total) || 0;
    const built = (data.build && data.build.built_at) || '';
    let nice = '';
    if (built.includes('T')) {
      const [datePart, timePart] = built.split('T');
      const [year, month, day] = datePart.split('-');
      nice = `${day}.${month} ${(timePart || '').slice(0, 5)}`;
    } else if (built) {
      nice = built.slice(0, 16);
    }
    $('#pillText').textContent = `${nfmt(total)} фрагментов${nice ? ' · сборка ' + nice : ''}`;
  } catch (e) {
    $('#pillText').textContent = 'индекс не прочитан';
  }
}

async function loadHealth() {
  try {
    const h = await api('/api/health');
    const pill = $('#pill');
    if (h.busy) {
      pill.classList.add('warn');
      $('#pillText').textContent = 'идёт пересборка индекса — данные неполные';
      showBuildBanner(h.busy_detail || 'сборка индекса');
      setTimeout(loadHealth, 20000);
      return;
    }
    hideBuildBanner();
    if (!h.warmed) {
      $('#composerMode').textContent = 'прогрев модели…';
      setTimeout(loadHealth, 1500);
      return;
    }
    const warm = h.warm || {};
    if (!warm.ok) {
      $('#composerMode').textContent = 'модель недоступна: ' + (warm.error || 'ошибка');
      toast('Прогрев не удался — поиск будет работать без векторного канала');
    }
    const v = h.vectors_mb ? `, векторы ${h.vectors_mb} МБ` : '';
    $('#pill').title = `БД ${h.db_mb} МБ${v} · ${h.embed_backend} · модель ${h.chat_model}`;
  } catch (e) {
    /* индикатор не критичен */
  }
}

function showBuildBanner(detail) {
  if ($('#buildBanner')) return;
  const box = document.createElement('div');
  box.className = 'buildbanner';
  box.id = 'buildBanner';
  box.innerHTML = '<span class="spin"></span><span><b>Идёт пересборка индекса.</b> ' +
    escapeHtml(detail) + '<br>Часть корпусов ещё не вставлена, поэтому выдача неполная. ' +
    'Страница обновится сама, когда сборка закончится.</span>';
  $('#thread').prepend(box);
}

function hideBuildBanner() {
  const box = $('#buildBanner');
  if (!box) return;
  box.remove();
  toast('Индекс пересобран — данные обновлены');
  loadSources();
  loadStats();
}

// ------------------------------------------------------------------ старт

// ------------------------------------------------- фильтр по конкретным документам

// Отбор набирается в ДЕРЕВЕ (кнопка ◻ в строке документа): там видно, какое имя
// у документа и из какого он корпуса. Здесь — сводка, плашки, поиск по отбору и
// снятие. Отдельный фильтр нужен потому, что источник — это корпус на десятки-сотни
// документов («e05_03 · 20 документов»), и вопрос часто про один из них.
let docQ = '';

function docChipsRender() {
  const box = $('#docChips');
  const btn = $('#docBtn');
  const lbl = $('#docLabel');
  const n = state.docs ? state.docs.size : 0;
  if (box) {
    box.innerHTML = '';
    const items = Array.from(state.docs.values());
    items.slice(0, 2).forEach((it) => {
      const full = it.title || it.docId;
      const chip = el('span', 'chip on');
      chip.dataset.doc = it.source + '\u001f' + it.docId;
      chip.title = `${sourceLabel(it.source)} · ${full} · клик — убрать из отбора`;
      const short = full.length > 26 ? full.slice(0, 25) + '…' : full;
      chip.innerHTML = `<span class="k">${escapeHtml(short)}</span><b class="x" title="убрать из отбора">×</b>`;
      box.appendChild(chip);
    });
    if (n > 2) {
      const more = el('span', 'chip more', `+${n - 2}`);
      more.title = `ещё ${n - 2} документов в отборе — открыть список`;
      more.dataset.docMore = '1';
      box.appendChild(more);
    }
  }
  if (btn) {
    btn.classList.toggle('on', n > 0);
    btn.title = n
      ? `Искать только по ${n} документам — отбор правится здесь и в дереве (кнопка ◻)`
      : 'Искать только по выбранным документам: добавьте их из дерева кнопкой ◻';
  }
  if (lbl) lbl.textContent = n ? `документы: ${n}` : 'все документы';
  const cnt = $('#docCount');
  if (cnt) cnt.textContent = n ? `в отборе: ${n}` : 'ничего не выбрано';
}

function renderDocList() {
  const box = $('#docList');
  if (!box) return;
  box.innerHTML = '';
  const all = Array.from(state.docs ? state.docs.entries() : []);
  const items = all.filter(([, it]) => !docQ ||
    ((it.title || '') + ' ' + it.docId + ' ' + sourceLabel(it.source)).toLowerCase().includes(docQ));
  if (!items.length) {
    box.appendChild(el('div', 'loading', all.length
      ? 'ничего не найдено'
      : 'документы не выбраны — добавьте их в дереве кнопкой ◻ на строке документа'));
    return;
  }
  items.forEach(([key, it]) => {
    const row = el('div', 'pop-row docrow');
    const nm = el('span', 'nm', it.title || it.docId);
    nm.title = `${sourceLabel(it.source)} · ${it.docId}`;
    const src = el('span', 'cnt', sourceLeaf({ source: it.source, label: sourceLabel(it.source) }));
    const rm = el('button', 'docx', '×');
    rm.title = 'убрать документ из отбора';
    rm.onclick = (e) => {
      e.stopPropagation();
      state.docs.delete(key);
      renderDocList();
      syncScope();
      document.dispatchEvent(new CustomEvent('kb:docs-pruned'));
    };
    row.appendChild(nm);
    row.appendChild(src);
    row.appendChild(rm);
    box.appendChild(row);
  });
}

function initDocFilter() {
  const btn = $('#docBtn');
  const pop = $('#docPop');
  if (!btn || !pop) return;
  const toggle = (show) => {
    const open = show === undefined ? pop.classList.contains('hidden') : show;
    pop.classList.toggle('hidden', !open);
    btn.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (open) renderDocList();
  };
  btn.onclick = (e) => { e.stopPropagation(); toggle(); };
  document.addEventListener('click', (e) => {
    if (!pop.classList.contains('hidden') && !e.target.closest('.subwrap')) toggle(false);
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !pop.classList.contains('hidden')) { toggle(false); btn.focus(); }
  });
  $('#docApply').onclick = () => toggle(false);
  $('#docClose').onclick = () => toggle(false);
  $('#docClear').onclick = () => {
    state.docs.clear();
    renderDocList();
    syncScope();
    document.dispatchEvent(new CustomEvent('kb:docs-pruned'));
  };
  $('#docQ').addEventListener('input', (e) => {
    docQ = (e.target.value || '').trim().toLowerCase();
    renderDocList();
  });
  // документ добавили/убрали в дереве (или переименовали): плашки и список — сразу
  document.addEventListener('kb:docs-changed', () => {
    docChipsRender();
    if (!pop.classList.contains('hidden')) renderDocList();
    syncScope();
  });
  document.addEventListener('kb:docs-pruned', () => {
    docChipsRender();
    if (!pop.classList.contains('hidden')) renderDocList();
  });
  // плашки документов: крестик снимает один, клик по «+N» открывает список
  const box = $('#docChips');
  if (box) {
    box.addEventListener('click', (e) => {
      const more = e.target.closest('[data-doc-more]');
      if (more) { toggle(true); return; }
      const chip = e.target.closest('.chip[data-doc]');
      if (!chip) return;
      e.stopPropagation();
      state.docs.delete(chip.dataset.doc);
      renderDocList();
      syncScope();
      document.dispatchEvent(new CustomEvent('kb:docs-pruned'));
    });
  }
  docChipsRender();
}

async function boot() {
  initTheme();
  initFilters();
  initSourceFilter();
  initSubFilter();
  initDocFilter();
  initChat();
  initAnalysis();          // кнопки «Заполнить фильтр по запросу» и «Анализ подобранных документов»
  initTree();
  initSources();
  initJobs();
  applyMode('frags', { rerun: false });
  // режим меняет состав подписи «выбрано» (язык синтеза — только в «Синтезе»)
  document.addEventListener('kb:mode-changed', () => syncScope());
  // языковые настройки поправили в форме мастера: обновить быстрые контролы
  document.addEventListener('kb:language-changed', () => { loadSynthSettings().catch(() => {}); });
  // после любого изменения индекса (ингест, сборка, удаление источника) агрегаты
  // и панель источников перечитываются сами
  document.addEventListener('kb:index-updated', () => {
    loadSources().catch(() => {});
    loadStats().catch(() => {});
    loadHealth();
  });
  try {
    await loadSynthSettings();     // язык синтеза и цитаты: до первого syncScope
    await loadProjects();
    // метки источников — до отрисовки чипов и дерева: иначе там торчит slug
    await loadRegistry();
    await loadSources();
    refreshSources();
    await loadChats();
    await loadSections();
    await loadAuthors();
    await loadStats();
    loadHealth();
    initSetup();          // мастер сам решит, показывать ли себя
    state.ready = true;
  } catch (e) {
    $('#thread').innerHTML = '';
    const box = document.createElement('div');
    box.className = 'err';
    box.innerHTML = '<b>База не отвечает</b>' + escapeHtml(String(e.message || e)) +
      '<br>Проверьте, что индекс собран: python -m kb.cli build';
    $('#thread').appendChild(box);
    initSetup();          // без индекса мастер — единственный осмысленный экран
  }
}

boot();
