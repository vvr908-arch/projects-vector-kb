// Панель источников и диалог источника: создание, настройка, файлы, ингест.
// Реестр источников живёт на сервере (kb/data/source_registry.json); здесь —
// представление, загрузка файлов и живой прогресс задания.

import { $, api, state, el, escapeHtml, nfmt, toast, ruDate, registerSourceLabels, sourceLabel, sourceSort } from './util.js';
import { watchJob, stopWatch, jobView, phaseLabel, refreshJobs } from './jobs.js';

let registry = [];             // элементы /api/sources/registry
let dlg = null;                // { overlay, slug, data, tab, jobId, logLines }
let dragDepth = 0;

const fmtBytes = (n) => {
  const v = Number(n) || 0;
  if (v >= 1048576) return (v / 1048576).toFixed(1) + ' МБ';
  if (v >= 1024) return Math.round(v / 1024) + ' КБ';
  return v + ' Б';
};

const STATUS_TEXT = {
  ready: ['ok', 'в индексе'],
  pending: ['warn', 'ждёт ингеста'],
  empty: ['idle', 'нет файлов'],
  system: ['idle', 'системный']
};

// ------------------------------------------------------------------ панель

export async function loadRegistry() {
  const data = await api('/api/sources/registry');
  registry = data.items || [];
  registerSourceLabels(registry);
  return registry;
}

export async function refreshSources() {
  try {
    await loadRegistry();
    renderPanel();
  } catch (e) {
    const box = $('#tab-sources');
    if (box) box.innerHTML = `<div class="err">реестр источников не прочитан: ${escapeHtml(e.message || e)}</div>`;
  }
}

function renderPanel() {
  const box = $('#tab-sources');
  if (!box) return;
  if (dlg) return;                       // диалог открыт — панель под ним, не мигаем
  box.innerHTML = '';

  const head = el('div', 'libhead');
  head.innerHTML =
    '<button class="btn primary" id="libNew">+ Новый источник</button>' +
    '<button class="btn ghost" id="libSetup" title="Диагностика первого запуска">настройки базы</button>' +
    '<button class="btn ghost" id="libBuild" title="Полная пересборка всех корпусов из выгрузок">собрать индекс</button>' +
    '<button class="btn ghost" id="libLinks" title="Дописать гиперссылки из текста и первоисточников в метаданные фрагментов">ссылки в метаданных</button>';
  head.querySelector('#libNew').onclick = () => openSourceDialog(null);
  head.querySelector('#libSetup').onclick = () => document.dispatchEvent(new CustomEvent('kb:setup-open'));
  head.querySelector('#libBuild').onclick = () => document.dispatchEvent(new CustomEvent('kb:index-build'));
  head.querySelector('#libLinks').onclick = async () => {
    try {
      const data = await api('/api/links/enrich', { method: 'POST', body: '{}' });
      toast('обогащение ссылками запущено — прогресс на вкладке «Задания»');
      document.dispatchEvent(new CustomEvent('kb:jobs-refresh'));
      return data;
    } catch (e) { toast(e.message || 'не удалось запустить'); }
  };
  box.appendChild(head);

  const own = registry.filter((s) => s.kind === 'registry');
  const system = registry.filter((s) => s.kind !== 'registry');

  const hint = el('div', 'mini libhint');
  hint.textContent = own.length
    ? 'Источник — это папка файлов и параметры нарезки. «Обновить индекс» считает только новые и изменённые файлы.'
    : 'Своих источников пока нет. Создайте первый: название, способ нарезки, затем загрузите файлы.';
  box.appendChild(hint);

  own.slice().sort(sourceSort).forEach((s) => box.appendChild(sourceCard(s)));
  if (system.length) {
    const cap = el('div', 'mini libcap');
    cap.textContent = 'Системные корпуса — наполняются ночным прогоном, в реестре не меняются';
    box.appendChild(cap);
    const table = el('div', 'table sys');
    table.innerHTML = '<div class="tr h"><span>Корпус</span><span class="num">Фрагм.</span>' +
      '<span class="num">Док.</span><span>поиск</span></div>';
    system.forEach((s) => {
      const row = el('div', 'tr' + (s.parent ? ' sub' : ''));
      // подчинённые (страницы-реестры Confluence) — уровень внутри пространства:
      // отступ и пометка, иначе их фрагменты выглядят как отдельный корпус,
      // а сумма строк не сходится с «всего»
      const name = s.parent
        ? `&nbsp;&nbsp;&nbsp;└ ${escapeHtml(s.name || s.slug)}`
        : escapeHtml(sourceLabel(s.slug));
      row.innerHTML = `<span title="${escapeHtml(s.slug)}">${name}</span>` +
        `<span class="num">${nfmt(s.chunks)}</span><span class="num">${nfmt(s.docs)}</span>` +
        `<span class="sysact" data-slug="${escapeHtml(s.slug)}"></span>`;
      table.appendChild(row);
    });
    box.appendChild(table);
    fillSystemActions(table);
  }

  const foot = el('div', 'mini');
  foot.style.marginTop = '8px';
  // подчинённые уже включены в счётчик своего корпуса — иначе «всего» считает
  // фрагменты реестров Confluence дважды
  const totalChunks = registry.reduce(
    (acc, s) => acc + (s.parent ? 0 : (s.chunks || 0)), 0);
  foot.textContent = `Всего ${nfmt(totalChunks)} фрагментов; своих источников ${own.length}`;
  box.appendChild(foot);

  const exBox = el('div', 'exclbox');
  box.appendChild(exBox);
  renderExclusions(exBox);
}

/** Переключить исключение источника/файла: спросить причину или вернуть в поиск. */
async function toggleExclusion(kind, key, title, excluded) {
  try {
    if (excluded) {
      await api('/api/exclusions/remove',
        { method: 'POST', body: JSON.stringify({ kind, key }) });
      toast(`«${title}» снова в поиске`);
    } else {
      const reason = window.prompt(
        `Почему «${title}» исключается из поиска? Причина видна в панели и в карточках.`, '');
      if (reason === null) return;
      await api('/api/exclusions',
        { method: 'POST', body: JSON.stringify({ kind, key, reason }) });
      toast(`«${title}» исключён из поиска — фрагменты в базе остались`);
    }
    afterIndexChange();
  } catch (err) { toast(err.message || 'не удалось'); }
}

/** Кнопки «исключить/вернуть» у системных корпусов: их нет в реестре, но скрыть можно. */
async function fillSystemActions(table) {
  let live = [];
  try {
    live = await api('/api/sources');
  } catch (e) { return; }
  const bySlug = new Map(live.map((s) => [s.source, s]));
  table.querySelectorAll('.sysact').forEach((cell) => {
    const slug = cell.dataset.slug || '';
    if (!slug) return;
    const s = bySlug.get(slug);
    if (!s) return;
    cell.innerHTML = '';
    const btn = el('button', 'btn tiny ghost', s.excluded ? 'вернуть' : 'исключить');
    btn.title = s.excluded ? 'вернуть корпус в поиск' : 'исключить корпус из поиска (в базе останется)';
    btn.onclick = (e) => { e.stopPropagation(); toggleExclusion('source', slug, slug, s.excluded); };
    cell.appendChild(btn);
  });
}

/** Исключённое из поиска: видно, что скрыто, сколько фрагментов и как вернуть. */
async function renderExclusions(box) {
  let items = [];
  try {
    items = (await api('/api/exclusions')).items || [];
  } catch (e) {
    box.innerHTML = '';
    return;
  }
  box.innerHTML = '';
  if (!items.length) return;
  const cap = el('div', 'mini libcap');
  cap.textContent = `Исключено из поиска: ${items.length} · фрагменты в базе остались`;
  box.appendChild(cap);
  const KIND = { source: 'источник', doc: 'файл', chunk: 'фрагмент' };
  items.forEach((it) => {
    const row = el('div', 'exrow');
    const name = el('span');
    name.innerHTML = `<span class="chip s">${KIND[it.kind] || it.kind}</span> ` +
      (it.mode === 'show' ? '<span class="chip s on">включён точечно</span> ' : '') +
      `<b>${escapeHtml(it.label || it.key)}</b> ` +
      `<span class="mini">скрыто ${nfmt(it.hidden || 0)}</span>` +
      (it.reason ? ` <span class="mini">· ${escapeHtml(it.reason)}</span>` : '');
    name.title = it.key;
    const back = el('button', 'btn tiny ghost', 'вернуть');
    back.onclick = async () => {
      try {
        await api('/api/exclusions/remove',
          { method: 'POST', body: JSON.stringify({ kind: it.kind, key: it.key }) });
        toast('снова в поиске');
        afterIndexChange();
      } catch (e) { toast(e.message || 'не удалось'); }
    };
    row.append(name, back);
    box.appendChild(row);
  });
}

function sourceCard(s) {
  const [dot, label] = STATUS_TEXT[s.status] || ['idle', s.status];
  const card = el('div', 'srccard');
  card.innerHTML =
    `<div class="sc-top"><span class="dot ${dot}"></span><b>${escapeHtml(s.name)}</b>` +
    `<span class="mini mono">${escapeHtml(s.slug)}</span><span class="grow"></span>` +
    `<span class="chip s">${escapeHtml(label)}</span></div>` +
    (s.description ? `<div class="sc-desc">${escapeHtml(s.description)}</div>` : '') +
    `<div class="sc-meta">файлов ${nfmt(s.files_total)}` +
    (s.table_rows ? ' · <b>построчно</b>' : '') +
    (s.files_indexed ? ` · в индексе ${nfmt(s.files_indexed)}` : '') +
    ` · фрагментов ${nfmt(s.chunks)} · документов ${nfmt(s.docs)}` +
    (s.last_ingest ? ` · ингест ${escapeHtml(ruDate(s.last_ingest))}` : ' · ингеста не было') +
    (s.excluded ? ' · <b class="warn">исключён из поиска</b>' : '') +
    `</div>`;
  const acts = el('div', 'sc-acts');

  const open = el('button', 'btn tiny', 'настроить');
  open.onclick = (e) => { e.stopPropagation(); openSourceDialog(s.slug); };
  const ingest = el('button', 'btn tiny primary', 'обновить индекс');
  ingest.onclick = (e) => { e.stopPropagation(); runIngest(s.slug, false); };
  acts.append(open, ingest);
  if (s.chunks) {
    // Исключение — не удаление: фрагменты, вложения и ссылки остаются в базе,
    // пропадает только выдача. Возврат — та же кнопка, переингест не нужен.
    const ex = el('button', 'btn tiny ghost',
      s.excluded ? 'вернуть в поиск' : 'исключить из поиска');
    ex.onclick = (e) => {
      e.stopPropagation();
      toggleExclusion('source', s.slug, s.name, s.excluded);
    };
    acts.appendChild(ex);
  }
  if (s.chunks) {
    const drop = el('button', 'btn tiny ghost', 'убрать из индекса');
    drop.onclick = async (e) => {
      e.stopPropagation();
      if (!window.confirm(`Убрать фрагменты «${s.name}» из индекса? Файлы и настройки останутся.`)) return;
      try {
        const r = await api(`/api/sources/${encodeURIComponent(s.slug)}/drop`, { method: 'POST', body: '{}' });
        toast(`убрано фрагментов: ${nfmt(r.removed)}`);
        afterIndexChange();
      } catch (err) { toast(err.message || 'не удалось'); }
    };
    acts.appendChild(drop);
  }
  card.appendChild(acts);
  card.onclick = () => openSourceDialog(s.slug);
  return card;
}

function afterIndexChange() {
  document.dispatchEvent(new CustomEvent('kb:index-updated'));
  refreshSources();
  refreshJobs();
}

// ------------------------------------------------------------------ ингест

export async function runIngest(slug, rebuild, onJob) {
  try {
    const data = await api(`/api/sources/${encodeURIComponent(slug)}/ingest`,
      { method: 'POST', body: JSON.stringify({ rebuild: Boolean(rebuild) }) });
    const job = data.job;
    toast(rebuild ? 'пересборка источника запущена' : 'ингест запущен');
    document.dispatchEvent(new CustomEvent('kb:jobs-refresh'));
    if (onJob) onJob(job);
    return job;
  } catch (e) {
    toast(e.message || 'не удалось запустить ингест');
    return null;
  }
}

// ------------------------------------------------------------------ диалог

export function closeDialog() {
  if (!dlg) return;
  if (dlg.jobId) stopWatch(dlg.jobId);
  dlg.overlay.remove();
  dlg = null;
}

function dialogShell(title) {
  closeDialog();
  const overlay = el('div', 'overlay');
  overlay.innerHTML =
    '<div class="dialog" role="dialog" aria-modal="true">' +
    `<div class="dlg-head"><b>${escapeHtml(title)}</b><span class="grow"></span>` +
    '<button class="btn ghost icon" data-close title="Закрыть">✕</button></div>' +
    '<div class="dlg-body"></div><div class="dlg-foot"></div></div>';
  overlay.addEventListener('click', (e) => {
    if (e.target === overlay || e.target.closest('[data-close]')) closeDialog();
  });
  document.addEventListener('keydown', escClose);
  document.body.appendChild(overlay);
  dlg = { overlay, slug: null, data: null, jobId: '', logLines: [] };
  return overlay;
}

function escClose(e) {
  if (e.key === 'Escape') closeDialog();
}

export async function openSourceDialog(slug) {
  const overlay = dialogShell(slug ? 'Источник' : 'Новый источник');
  const body = overlay.querySelector('.dlg-body');
  body.innerHTML = '<div class="loading">читаю источник…</div>';
  if (!slug) {
    dlg.data = { item: { name: '', description: '', project: state.project || '',
                         chunk_chars: 1200, max_chars: 1800, extensions: ['docx', 'pdf', 'md', 'txt', 'html'],
                         paths: [] }, files: [], stats: {}, estimate: {} };
    drawDialog();
    return;
  }
  try {
    dlg.data = await api(`/api/sources/${encodeURIComponent(slug)}`);
    dlg.slug = slug;
    drawDialog();
  } catch (e) {
    body.innerHTML = `<div class="err">${escapeHtml(e.message || e)}</div>`;
  }
}

function field(id, label, value, opts = {}) {
  const tag = opts.textarea ? 'textarea' : 'input';
  const type = opts.type || 'text';
  const attrs = [
    `id="${id}"`,
    opts.placeholder ? `placeholder="${escapeHtml(opts.placeholder)}"` : '',
    opts.type === 'number' ? 'inputmode="numeric"' : '',
    opts.list ? `list="${opts.list}"` : '',
    opts.disabled ? 'disabled' : ''
  ].filter(Boolean).join(' ');
  const hint = opts.hint ? `<span class="hint">${escapeHtml(opts.hint)}</span>` : '';
  return `<label class="field"><span>${escapeHtml(label)}</span>` +
    (tag === 'textarea'
      ? `<textarea ${attrs} rows="${opts.rows || 3}">${escapeHtml(value || '')}</textarea>`
      : `<input ${attrs} type="${type}" value="${escapeHtml(value == null ? '' : value)}">`) +
    hint + '</label>';
}

function drawDialog() {
  if (!dlg) return;
  const { item, files, estimate, stats } = dlg.data;
  const overlay = dlg.overlay;
  const body = overlay.querySelector('.dlg-body');
  const foot = overlay.querySelector('.dlg-foot');
  const isNew = !dlg.slug;

  const fileRows = (files || []).map((f) => {
    const rec = (item.files || []).find((x) => x.name === f.name) || {};
    const status = rec.status === 'indexed' ? ['ok', 'в индексе']
      : rec.status === 'error' ? ['bad', 'ошибка']
      : rec.status === 'skipped' ? ['warn', 'пропущен']
      : ['idle', 'ждёт'];
    return `<div class="frow" data-name="${escapeHtml(f.name)}">` +
      `<span class="dot ${status[0]}"></span><span class="fn" title="${escapeHtml(f.path)}">${escapeHtml(f.name)}</span>` +
      `<span class="grow"></span><span class="mini">${fmtBytes(f.size)}</span>` +
      `<span class="mini">${f.origin === 'upload' ? 'загружен' : 'из папки'}</span>` +
      `<span class="mini st">${status[1]}${rec.chunks ? ' · ' + nfmt(rec.chunks) : ''}</span>` +
      `<button class="btn tiny ghost" data-remove title="Убрать файл">✕</button></div>` +
      (rec.error ? `<div class="mini errline">${escapeHtml(rec.error)}</div>` : '');
  }).join('');

  const est = estimate || {};
  const estLine = est.table_rows
    ? `файлов ${nfmt(est.files || 0)} · ${fmtBytes(est.bytes || 0)} · построчно: фрагментов ≈ по числу строк` +
      (est.table_files ? ` · таблиц ${nfmt(est.table_files)}` : '')
    : `файлов ${nfmt(est.files || 0)} · ${fmtBytes(est.bytes || 0)} · ` +
      `≈${nfmt(est.approx_chunks || 0)} фрагментов` +
      (est.approx_embed_seconds ? ` · ≈${est.approx_embed_seconds} с на эмбеддинги` : '') +
      (est.known_files ? ` · уже разобрано ${nfmt(est.known_files)}` : '');

  body.innerHTML =
    `<div class="dlg-cols"><div class="dlg-left">` +
    `<div class="sect-h">Основное</div>` +
    field('fName', 'Название', item.name, { placeholder: 'например, «Регламенты проекта»' }) +
    field('fDesc', 'Описание', item.description,
      { textarea: true, rows: 2, placeholder: 'что внутри и зачем' }) +
    field('fProj', 'Проект', item.project, { placeholder: state.project || 'ключ проекта' }) +
    `<div class="sect-h">Что и как разбирать</div>` +
    field('fPaths', 'Папки на диске (по одной в строке)', (item.paths || []).join('\n'),
      { textarea: true, rows: 2, hint: 'пути от корня проекта (KB_HOME) или абсолютные; загруженные файлы учитываются всегда' }) +
    field('fExts', 'Расширения', (item.extensions || []).join(', '),
      { hint: 'docx, pdf, md, txt, html, csv, json, rtf, xlsx' }) +
    `<div class="two">` +
    field('fChunk', 'Размер фрагмента, символов', item.chunk_chars, { type: 'number', hint: '300…4000' }) +
    field('fMax', 'Предел фрагмента', item.max_chars, { type: 'number', hint: '≥ размера, ≤8000' }) +
    `</div>` +
    `<label class="fcheck"><input type="checkbox" id="fRows" ${item.table_rows ? 'checked' : ''}>` +
    '<span>Построчно: 1 строка таблицы = 1 фрагмент</span></label>' +
    '<div class="mini" style="margin:-2px 0 6px">для <b>xlsx</b> и <b>csv</b>: каждая строка идёт отдельным фрагментом ' +
    'с подписями колонок; размер фрагмента при этом не применяется</div>' +
    `<label class="fcheck"><input type="checkbox" id="fSub" ${item.subfilters === false ? '' : 'checked'}>` +
    '<span>Фильтр по подразделам</span></label>' +
    '<div class="mini" style="margin:-2px 0 6px">выводить подчинённых источника (файлы, листы, чаты, разделы) ' +
    'в общий фильтр; выключено — в фильтре только источник целиком</div>' +
    `</div>` +

    `<div class="dlg-right"><div class="sect-h">Файлы` +
    `<span class="mini">${nfmt((files || []).length)} шт.</span></div>` +
    (isNew ? '<div class="mini">Сохраните источник — после этого можно загружать файлы.</div>' :
      `<div class="drop" id="fDrop"><b>Перетащите файлы</b><span class="mini">или</span>` +
      '<button class="btn tiny" id="fPick">выбрать на диске</button>' +
      '<input type="file" id="fFile" multiple hidden></div>' +
      `<div class="flist">${fileRows || '<div class="mini">файлов нет</div>'}</div>`) +
    '<div class="sect-h">Индекс</div>' +
    `<div class="mini">${escapeHtml(estLine)}</div>` +
    `<div class="mini">в индексе сейчас: ${nfmt((stats && stats.chunks) || 0)} фрагментов, ` +
    `${nfmt((stats && stats.docs) || 0)} документов</div>` +
    '<div id="jobBox" class="jobbox"></div>' +
    (isNew ? '' :
      '<div class="runrow"><button class="btn tiny primary" id="fIngest">обновить индекс</button>' +
      '<button class="btn tiny" id="fRebuild" title="Переразобрать все файлы заново">пересобрать полностью</button></div>') +
    '</div></div>';

  foot.innerHTML =
    (isNew ? '' : '<button class="btn ghost danger" id="fDelete">удалить источник</button>') +
    '<span class="grow"></span>' +
    '<button class="btn ghost" data-close>Закрыть</button>' +
    `<button class="btn primary" id="fSave">${isNew ? 'Создать источник' : 'Сохранить'}</button>`;
  foot.querySelectorAll('[data-close]').forEach((b) => { b.onclick = closeDialog; });
  foot.querySelector('#fSave').onclick = saveDialog;
  if (!isNew) {
    foot.querySelector('#fDelete').onclick = deleteDialog;
    body.querySelector('#fPick').onclick = () => body.querySelector('#fFile').click();
    body.querySelector('#fFile').onchange = (e) => uploadDialogFiles(e.target.files);
    body.querySelector('#fIngest').onclick = () => ingestFromDialog(false);
    body.querySelector('#fRebuild').onclick = () => ingestFromDialog(true);
    const drop = body.querySelector('#fDrop');
    drop.addEventListener('dragover', (e) => { e.preventDefault(); drop.classList.add('over'); });
    drop.addEventListener('dragleave', () => drop.classList.remove('over'));
    drop.addEventListener('drop', (e) => {
      e.preventDefault();
      drop.classList.remove('over');
      uploadDialogFiles(e.dataTransfer.files);
    });
    body.querySelectorAll('[data-remove]').forEach((btn) => {
      btn.onclick = async (e) => {
        e.stopPropagation();
        const row = btn.closest('.frow');
        const name = row && row.dataset.name;
        if (!name) return;
        if (!window.confirm(`Убрать файл «${name}» из источника? Его фрагменты уйдут из индекса.`)) return;
        try {
          const data = await api(`/api/sources/${encodeURIComponent(dlg.slug)}/files/remove`,
            { method: 'POST', body: JSON.stringify({ name }) });
          toast('файл убран');
          await reloadDialog();
          if (data.job) attachJob(data.job);
        } catch (err) { toast(err.message || 'не удалось убрать файл'); }
      };
    });
  }
  if (dlg.jobId) {
    renderJobBox();
  }
}

async function reloadDialog() {
  if (!dlg || !dlg.slug) return;
  dlg.data = await api(`/api/sources/${encodeURIComponent(dlg.slug)}`);
  drawDialog();
}

function formValues() {
  const body = dlg.overlay.querySelector('.dlg-body');
  const val = (id) => (body.querySelector('#' + id) || {}).value || '';
  return {
    name: val('fName').trim(),
    description: val('fDesc').trim(),
    project: val('fProj').trim(),
    paths: val('fPaths').split('\n').map((s) => s.trim()).filter(Boolean),
    extensions: val('fExts').split(',').map((s) => s.trim()).filter(Boolean),
    chunk_chars: Number(val('fChunk')) || 1200,
    max_chars: Number(val('fMax')) || 1800,
    table_rows: Boolean((body.querySelector('#fRows') || {}).checked),
    // «фильтр по подразделам»: выводить ли подчинённых источника в общий фильтр
    subfilters: Boolean((body.querySelector('#fSub') || {}).checked)
  };
}

async function saveDialog() {
  const values = formValues();
  if (!values.name) { toast('нужно название источника'); return; }
  try {
    let data;
    if (dlg.slug) {
      data = await api(`/api/sources/${encodeURIComponent(dlg.slug)}/update`,
        { method: 'POST', body: JSON.stringify(values) });
    } else {
      data = await api('/api/sources', { method: 'POST', body: JSON.stringify(values) });
      dlg.slug = data.item.slug;
      toast('источник создан — загрузите файлы');
    }
    dlg.data = await api(`/api/sources/${encodeURIComponent(dlg.slug)}`);
    drawDialog();
    const head = dlg.overlay.querySelector('.dlg-head b');
    if (head) head.textContent = `Источник: ${dlg.data.item.name}`;
    refreshSources();
    document.dispatchEvent(new CustomEvent('kb:sources-changed'));
  } catch (e) {
    toast(e.message || 'не удалось сохранить');
  }
}

async function deleteDialog() {
  if (!dlg || !dlg.slug) return;
  const name = (dlg.data.item && dlg.data.item.name) || dlg.slug;
  if (!window.confirm(`Удалить источник «${name}» вместе с файлами и фрагментами в индексе?`)) return;
  try {
    await api(`/api/sources/${encodeURIComponent(dlg.slug)}/delete`,
      { method: 'POST', body: JSON.stringify({ drop_index: true }) });
    toast('источник удалён');
    closeDialog();
    afterIndexChange();
  } catch (e) { toast(e.message || 'не удалось удалить'); }
}

async function uploadDialogFiles(fileList) {
  if (!dlg || !dlg.slug) return;
  const files = Array.from(fileList || []);
  if (!files.length) return;
  const box = dlg.overlay.querySelector('#jobBox');
  if (box) box.innerHTML = '<div class="mini">загружаю файлы…</div>';
  let done = 0;
  const failed = [];
  for (const file of files) {
    if (box) box.innerHTML = `<div class="mini">загружаю ${escapeHtml(file.name)} (${done + 1}/${files.length})…</div>`;
    try {
      await fetch(`/api/sources/${encodeURIComponent(dlg.slug)}/files`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/octet-stream',
          'X-KB-Filename': encodeURIComponent(file.name)
        },
        body: file
      }).then(async (res) => {
        const body = await res.json().catch(() => null);
        if (!res.ok || !body || !body.ok) {
          throw new Error((body && body.error && body.error.message) || `HTTP ${res.status}`);
        }
        return body.data;
      });
      done += 1;
    } catch (e) {
      failed.push(`${file.name}: ${e.message || e}`);
    }
  }
  if (failed.length) toast(`не загружено: ${failed.join('; ')}`.slice(0, 220));
  else toast(`загружено файлов: ${done}`);
  await reloadDialog();
  refreshSources();
  if (done) {
    // сразу после загрузки — ингест: иначе файлы лежат «ждут» и непонятно, что дальше
    ingestFromDialog(false);
  }
}

function renderJobBox() {
  if (!dlg) return;
  const box = dlg.overlay.querySelector('#jobBox');
  if (!box || !dlg.jobId) return;
  box.innerHTML = '';
  box.appendChild(jobView(dlg.state, { log: true, logLines: dlg.logLines }));
  const st = dlg.state || {};
  if (st.status === 'running' || st.status === 'pending') {
    const cancel = el('button', 'btn tiny ghost', 'отменить');
    cancel.onclick = async () => {
      try { await api(`/api/jobs/${encodeURIComponent(dlg.jobId)}/cancel`, { method: 'POST', body: '{}' }); }
      catch (e) { toast(e.message || 'не удалось'); }
    };
    box.appendChild(cancel);
  }
}

function attachJob(job) {
  if (!dlg || !job) return;
  dlg.jobId = job.id;
  dlg.logLines = [];
  dlg.state = job;
  renderJobBox();
  watchJob(job.id, {
    onEvent: (ev) => {
      if (!dlg) return;
      if (ev.type === 'log' && ev.line) {
        dlg.logLines.push(ev.line);
        if (dlg.logLines.length > 400) dlg.logLines.shift();
      }
      if (ev.type === 'progress' || ev.type === 'log') renderJobBox();
    },
    onState: (st) => { if (dlg) { dlg.state = st; renderJobBox(); } },
    onFinal: async (st) => {
      if (!dlg) return;
      dlg.state = st || dlg.state;
      renderJobBox();
      const status = dlg.state && dlg.state.status;
      if (status === 'done') {
        const r = dlg.state.result || {};
        toast(r.added ? `готово: +${nfmt(r.added)} фрагментов`
          : (r.skipped ? 'изменений нет — всё уже в индексе'
            : 'готово: индекс обновлён'));
        await reloadDialog();
        afterIndexChange();
      } else if (status === 'error') {
        toast('задание завершилось ошибкой — подробности в журнале');
      } else if (status === 'cancelled') {
        toast('задание отменено');
      }
      refreshJobs();
    },
    onError: () => toast('поток прогресса прервался — смотрите вкладку «Задания»')
  });
}

async function ingestFromDialog(rebuild) {
  if (!dlg || !dlg.slug) return;
  const job = await runIngest(dlg.slug, rebuild);
  if (job) attachJob(job);
}

// ------------------------------------------------------------------ запуск

export function initSources() {
  document.addEventListener('kb:sources-refresh', refreshSources);
  document.addEventListener('kb:source-open', (e) => {
    const slug = e.detail && e.detail.slug;
    openSourceDialog(slug || null);
  });
}
