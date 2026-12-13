// Каркас страницы: тема, проект, источники, состояние индекса.
import { $, api, qs, state, sourceLabel, sourceLeaf, sourceSort, nfmt, toast, ruDate, escapeHtml, el } from './util.js';
import { initChat, applyMode } from './chat.js';
import { initTree, renderTreePanel, activateTab } from './tree.js';
import { initSources, openSourceDialog, loadRegistry, refreshSources } from './sources.js';
import { initJobs } from './jobs.js';
import { initSetup } from './setup.js';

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

function chipsRender() {
  const box = $('#chips');
  box.querySelectorAll('.chip[data-src]').forEach((n) => n.remove());
  // под-источники (страницы-реестры Confluence) отдельными чипами не показываем:
  // они живут внутри своего пространства, и фильтр по пространству их уже включает
  const items = state.sources.filter((s) => !s.parent).slice()
    .sort((a, b) => sourceSort({ source: a.source, label: a.label },
                               { source: b.source, label: b.label }));
  items.forEach((s) => {
    const full = s.label || sourceLabel(s.source);
    const chip = document.createElement('span');
    chip.className = 'chip' + (state.selected.has(s.source) ? ' on' : '');
    chip.dataset.src = s.source;
    // в плашке — только нижний уровень имени: полное «01 Методические рекомендации ·
    // 01.3 Российские фонды» не влезает в строку фильтров
    chip.innerHTML = `${escapeHtml(sourceLeaf({ source: s.source, label: full }))} <span class="n">${nfmt(s.chunks)}</span>`;
    chip.title = `${full} · ${nfmt(s.docs)} документов`;
    box.appendChild(chip);
  });
  syncScope();
  // раздел Confluence показываем только когда Confluence выбран в источниках
  if (typeof loadSections === 'function') loadSections();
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
  if (state.mode === 'ask' && state.lang) {
    const lang = (state.synthLangs || []).find((l) => l.code === state.lang);
    extra.push('язык синтеза: ' + (lang ? lang.label : state.lang) +
      (state.translateQuotes ? ' · цитаты с переводом' : ''));
  }
  $('#scopeInfo').textContent = 'выбрано: ' + srcText + (extra.length ? ' · ' + extra.join(' · ') : '');
  $('#scopeInfo').title = $('#scopeInfo').textContent;   // полный текст: в поле он обрезан
  $('#dates').classList.toggle('on', Boolean(state.from || state.to));
  $('#attToggle').classList.toggle('on', state.onlyAtt);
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
      return;
    }
    const src = chip.dataset.src;
    if (!src) return;
    if (allSelected() && state.selected.has(src)) {
      // выбрано «всё» → клик по источнику означает «оставить ТОЛЬКО его». Раньше первое
      // нажатие просто ВЫКЛЮЧАЛО источник: пользователь жал «ЧТЗ», поиск шёл без ЧТЗ,
      // и выглядело это как «в разделе ЧТЗ ничего не находится».
      state.selected = new Set([src]);
      chipsRender();
      syncScope();
      loadSections();
      return;
    }
    if (state.selected.has(src)) state.selected.delete(src);
    else state.selected.add(src);
    chip.classList.toggle('on');
    if (state.selected.size === 0) {
      // сняли последний источник — это не «ничего не искать», а «вернуть все»:
      // пустой отбор давал '__none__' и пустую выдачу без объяснения
      state.sources.forEach((s) => state.selected.add(s.source));
      chipsRender();
    }
    syncScope();
    // состав источников изменился → список разделов Confluence перечитывается,
    // если Confluence в отборе (иначе фильтр раздела просто скрыт)
    loadSections();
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

async function boot() {
  initTheme();
  initFilters();
  initSubFilter();
  initChat();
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
