// Мастер первого запуска: диагностика → провайдер и модель → индекс → первый источник.
// Показывается сам, когда индекс пуст или чего-то критично не хватает; позже
// открывается кнопкой «настройки базы» на вкладке «Источники».

import { $, api, el, escapeHtml, nfmt, toast } from './util.js';
import { watchJob, jobView } from './jobs.js';

let wiz = null;                 // { overlay, step, state, jobId, logLines, state2 }
const LEVEL = { ok: ['ok', 'ок'], warn: ['warn', 'внимание'], fail: ['bad', 'ошибка'] };

const STEP_TITLES = ['Проверка окружения', 'Провайдер и модель', 'Индекс', 'Первый источник', 'Языки', 'Исследование', 'Анализ'];

// Шаблоны правил синтеза и фразы отказа: правятся на шаге «Языки»
const PROMPT_FIELDS = [
  ['language', 'Правило языка ответа', '{language} — название языка, {code} — код'],
  ['language_auto', 'Правило для «как в вопросе»', 'когда язык синтеза — auto'],
  ['quote_on', 'Цитаты с переводом', '{target} — на что переводить'],
  ['quote_off', 'Цитаты в оригинале', 'когда перевод выключен']
];
const REFUSAL_FIELDS = [
  ['no_answer', 'нет ответа'],
  ['no_answer_empty', 'поиск пуст'],
  ['no_answer_document', 'нет в документе']
];

// ------------------------------------------------------------------ модалка

function shell() {
  close(true, true);
  const overlay = el('div', 'overlay wizard');
  overlay.innerHTML =
    '<div class="dialog wide" role="dialog" aria-modal="true">' +
    '<div class="dlg-head"><b>Настройка базы знаний</b><span class="mini" id="wizStepName"></span>' +
    '<span class="grow"></span><button class="btn ghost icon" data-close title="Закрыть">✕</button></div>' +
    '<div class="wiz-steps" id="wizSteps"></div>' +
    '<div class="dlg-body" id="wizBody"></div>' +
    '<div class="dlg-foot" id="wizFoot"></div></div>';
  overlay.addEventListener('click', (e) => {
    if (e.target === overlay || e.target.closest('[data-close]')) close(false);
  });
  overlay.addEventListener('input', onEdit);
  overlay.addEventListener('change', onEdit);
  document.addEventListener('keydown', onEsc);
  document.body.appendChild(overlay);
  wiz = { overlay, step: 1, state: null, jobId: '', logLines: [], jobState: null, touched: false };
  return overlay;
}

function onEsc(e) {
  if (e.key !== 'Escape' || !wiz) return;
  const bar = wiz.overlay.querySelector('#wizDirty');
  if (bar) { bar.remove(); return; }      // Esc отменяет и сам вопрос: форма остаётся
  close(false);
}

// ------------------------------------------------------------------ несохранённые правки

// Флаг «в форме что-то вводили» ставится любым вводом внутри мастера и снимается
// только успешным сохранением. Закрытие по клику мимо формы, по ✕ или Esc больше
// не выбрасывает правки молча: сначала явный выбор.
function onEdit() {
  if (wiz) wiz.touched = true;
}

function markClean() {
  if (!wiz) return;
  wiz.touched = false;
  const bar = wiz.overlay.querySelector('#wizDirty');
  if (bar) bar.remove();
}

function hasEdits() {
  return Boolean(wiz && wiz.touched);
}

// Плашка над кнопками диалога. «Сохранить и закрыть» переиспользует кнопку самого
// шага (#wSave/#lgSave/#rsSave): второй реализации сохранения быть не должно.
function askDiscard(markDismissed) {
  if (!wiz) return;
  const dlg = wiz.overlay.querySelector('.dialog');
  if (!dlg || dlg.querySelector('#wizDirty')) return;
  const saveBtn = dlg.querySelector('#wSave, #lgSave, #rsSave, #anSave');
  const bar = el('div', 'dlg-dirty');
  bar.id = 'wizDirty';
  bar.innerHTML = '<span class="msg"><b>Есть несохранённые изменения.</b>' +
    '<span class="mini">поля формы отличаются от записанного в project.yaml</span></span>' +
    '<span class="acts">' +
    (saveBtn ? '<button class="btn primary" data-act="save">Сохранить и закрыть</button>' : '') +
    '<button class="btn" data-act="back">Вернуться к форме</button>' +
    '<button class="btn ghost" data-act="drop">Закрыть без сохранения</button></span>';
  dlg.insertBefore(bar, dlg.querySelector('.dlg-foot'));
  bar.querySelector('[data-act="back"]').onclick = () => bar.remove();
  bar.querySelector('[data-act="drop"]').onclick = () => close(markDismissed, true);
  const saveAndClose = bar.querySelector('[data-act="save"]');
  if (saveAndClose) {
    saveAndClose.onclick = async () => {
      saveAndClose.disabled = true;
      saveBtn.click();
      // сохранение шага асинхронное и перерисовывает форму — ждём, пока оно снимет флаг
      for (let i = 0; i < 40 && wiz && wiz.touched; i += 1) {
        await new Promise((done) => setTimeout(done, 150));
      }
      if (!wiz) return;
      if (wiz.touched) { saveAndClose.disabled = false; return; }  // не сохранилось
      close(markDismissed, true);
    };
  }
}

function close(markDismissed, force) {
  if (!wiz) return;
  if (!force && hasEdits()) { askDiscard(markDismissed); return; }
  if (wiz.jobId) { try { wiz.jobId = ''; } catch (e) { /* ok */ } }
  wiz.overlay.remove();
  wiz = null;
  document.removeEventListener('keydown', onEsc);
  if (markDismissed) {
    api('/api/setup/dismiss', { method: 'POST', body: JSON.stringify({ value: true }) }).catch(() => {});
  }
}

export async function openWizard(step) {
  shell();
  await loadState();
  go(step || 1);
}

async function loadState() {
  try {
    wiz.state = await api('/api/setup/state');
  } catch (e) {
    wiz.state = { checks: [], settings: {}, counts: {} };
    toast('диагностика не загрузилась: ' + (e.message || e));
  }
}

function go(step) {
  if (!wiz) return;
  wiz.step = step;
  wiz.overlay.querySelector('#wizStepName').textContent = STEP_TITLES[step - 1] || '';
  const steps = wiz.overlay.querySelector('#wizSteps');
  steps.innerHTML = STEP_TITLES.map((title, i) => {
    const n = i + 1;
    const cls = n === step ? 'on' : n < step ? 'done' : '';
    return `<button class="wstep ${cls}" data-step="${n}"><i>${n < step ? '✓' : n}</i>` +
      `<span>${escapeHtml(title)}</span></button>`;
  }).join('');
  steps.querySelectorAll('[data-step]').forEach((b) => {
    b.onclick = () => go(Number(b.dataset.step));
  });
  if (step === 1) drawChecks();
  else if (step === 2) drawProvider();
  else if (step === 3) drawIndex();
  else if (step === 4) drawFirstSource();
  else if (step === 5) drawLanguage();
  else if (step === 6) drawResearch();
  else drawAnalysis();
}

function nav(extraHtml, opts = {}) {
  const foot = wiz.overlay.querySelector('#wizFoot');
  foot.innerHTML = extraHtml +
    '<span class="grow"></span>' +
    (wiz.step > 1 ? '<button class="btn ghost" id="wPrev">Назад</button>' : '') +
    (wiz.step < STEP_TITLES.length ? '<button class="btn primary" id="wNext">Далее</button>'
      : '<button class="btn primary" id="wDone">Готово</button>') +
    '<button class="btn ghost" id="wSkip" title="Не показывать мастер при следующем запуске">' +
    'больше не показывать</button>';
  const prev = foot.querySelector('#wPrev');
  if (prev) prev.onclick = () => go(wiz.step - 1);
  const next = foot.querySelector('#wNext');
  if (next) next.onclick = () => { if (opts.beforeNext) opts.beforeNext(); go(wiz.step + 1); };
  const done = foot.querySelector('#wDone');
  if (done) done.onclick = () => { close(true); document.dispatchEvent(new CustomEvent('kb:sources-refresh')); };
  foot.querySelector('#wSkip').onclick = () => close(true);
}

// ------------------------------------------------------------------ шаг 1

function drawChecks() {
  const body = wiz.overlay.querySelector('#wizBody');
  const checks = (wiz.state && wiz.state.checks) || [];
  const fails = checks.filter((c) => c.level === 'fail').length;
  const warns = checks.filter((c) => c.level === 'warn').length;
  body.innerHTML =
    `<div class="wiz-intro">${fails ? '<b class="bad-text">Есть блокирующие пункты.</b> ' : ''}` +
    `Проверок ${checks.length}: ошибок ${fails}, замечаний ${warns}. ` +
    'Ключ и модель можно поправить на следующем шаге.</div>' +
    '<div class="checklist">' + checks.map((c) => {
      const [cls, text] = LEVEL[c.level] || ['idle', c.level];
      return `<div class="checkrow"><span class="dot ${cls}"></span>` +
        `<span class="ct">${escapeHtml(c.title)}</span>` +
        `<span class="cd">${escapeHtml(c.detail)}</span>` +
        `<span class="mini st">${escapeHtml(text)}</span></div>` +
        (c.action ? `<div class="mini actline">→ ${escapeHtml(c.action)}</div>` : '');
    }).join('') + '</div>';
  nav('<button class="btn ghost" id="wRecheck">Обновить проверки</button>');
  wiz.overlay.querySelector('#wRecheck').onclick = async () => {
    await loadState();
    drawChecks();
    toast('проверки обновлены');
  };
}

// ------------------------------------------------------------------ шаг 2

function drawProvider() {
  const s = (wiz.state && wiz.state.settings) || {};
  const body = wiz.overlay.querySelector('#wizBody');
  body.innerHTML =
    '<div class="wiz-intro">Ключ и модель сохраняются в <b>kb/.env</b> и действуют для веб-интерфейса, ' +
    'CLI и ночного прогона. Значение ключа наружу не выводится.</div>' +
    '<div class="two">' +
    `<label class="field"><span>Адрес провайдера</span><input id="wBase" value="${escapeHtml(s.api_base || '')}"></label>` +
    `<label class="field"><span>Модель эмбеддингов</span><input id="wModel" value="${escapeHtml(s.embed_model || '')}"></label>` +
    '</div>' +
    `<label class="field"><span>Ключ API ${s.api_key_present
      ? `<span class="mini ok-text">сохранён: ${escapeHtml(s.api_key_masked)} (${escapeHtml(s.api_key_source || '')})</span>`
      : '<span class="mini bad-text">не найден</span>'}</span>` +
    '<input id="wKey" type="password" autocomplete="off" placeholder="оставьте пустым, чтобы не менять"></label>' +
    '<div class="two">' +
    '<label class="field"><span>Режим поиска</span><select id="wBackend">' +
    ['auto', 'api', 'local'].map((m) => `<option value="${m}" ${(s.embed_backend === m) ? 'selected' : ''}>${m}</option>`).join('') +
    '</select></label>' +
    '<label class="field"><span>Режим сборки</span><select id="wBuild">' +
    ['api', 'local'].map((m) => `<option value="${m}" ${(s.build_backend === m) ? 'selected' : ''}>${m}</option>`).join('') +
    '</select></label></div>' +
    '<div id="probeBox" class="probebox"></div>';

  nav('<button class="btn" id="wProbe">Проверить связь</button>' +
      '<button class="btn primary" id="wSave">Сохранить</button>',
      { beforeNext: () => {} });
  const read = () => ({
    api_base: body.querySelector('#wBase').value.trim(),
    embed_model: body.querySelector('#wModel').value.trim(),
    api_key: body.querySelector('#wKey').value.trim(),
    embed_backend: body.querySelector('#wBackend').value,
    build_backend: body.querySelector('#wBuild').value
  });
  const root = wiz.overlay;
  root.querySelector('#wProbe').onclick = async () => {
    const v = read();
    const box = body.querySelector('#probeBox');
    box.innerHTML = '<div class="mini"><span class="spin"></span> проверяю провайдера…</div>';
    try {
      const r = await api('/api/setup/probe', { method: 'POST', body: JSON.stringify({
        api_base: v.api_base, model: v.embed_model, api_key: v.api_key }) });
      if (r.ok) {
        box.innerHTML = `<div class="mini ok-text">связь есть: ${escapeHtml(r.model)} → ${r.dim} измерений, ${r.ms} мс</div>`;
      } else {
        box.innerHTML = `<div class="err">${escapeHtml(r.error || 'провайдер не ответил')}</div>`;
      }
    } catch (e) {
      box.innerHTML = `<div class="err">${escapeHtml(e.message || e)}</div>`;
    }
  };
  root.querySelector('#wSave').onclick = async () => {
    const v = read();
    const payload = { api_base: v.api_base, embed_model: v.embed_model,
      embed_backend: v.embed_backend, build_backend: v.build_backend };
    if (v.api_key) payload.api_key = v.api_key;
    try {
      const r = await api('/api/setup/settings', { method: 'POST', body: JSON.stringify(payload) });
      toast('сохранено: ' + (r.saved || []).join(', '));
      body.querySelector('#wKey').value = '';
      await loadState();
      drawProvider();
      markClean();
    } catch (e) { toast(e.message || 'не удалось сохранить'); }
  };
}

// ------------------------------------------------------------------ шаг 3

function drawIndex() {
  const body = wiz.overlay.querySelector('#wizBody');
  const chk = ((wiz.state && wiz.state.checks) || []).filter((c) => ['db', 'vectors', 'build'].includes(c.id));
  const chunks = (wiz.state && wiz.state.counts && wiz.state.counts.chunks) || 0;
  const ready = (wiz.state && wiz.state.build_ready) || {};
  const canBuild = Boolean(ready.has_corpus);
  body.innerHTML =
    '<div class="wiz-intro">Пустая база создаётся сразу — этого достаточно, чтобы загрузить первый источник. ' +
    'Полная сборка нужна, когда уже есть выгрузки ночных ингестов (Confluence, почта, чаты, ЧТЗ).</div>' +
    '<div class="checklist">' + chk.map((c) => {
      const [cls, text] = LEVEL[c.level] || ['idle', c.level];
      return `<div class="checkrow"><span class="dot ${cls}"></span><span class="ct">${escapeHtml(c.title)}</span>` +
        `<span class="cd">${escapeHtml(c.detail)}</span><span class="mini st">${escapeHtml(text)}</span></div>`;
    }).join('') + '</div>' +
    `<div class="mini">фрагментов в индексе: ${nfmt(chunks)}</div>` +
    `<div class="mini">${canBuild
      ? `готово к сборке: выгрузок ${(ready.corpora || []).length}, эпизоды ${ready.episodes ? 'есть' : 'нет'}`
      : 'выгрузок для полной сборки нет — источники загружаются вручную, ночной ингест наполнит корпуса'}</div>` +
    '<div id="wizJob" class="jobbox"></div>';
  nav('<button class="btn" id="wInit">создать пустую базу</button>' +
      `<button class="btn" id="wBuildBtn" ${canBuild ? '' : 'disabled'} ` +
      `title="${canBuild ? 'Пересобрать все корпуса из выгрузок' : 'Нет выгрузок: сборка затёрла бы индекс'}">` +
      'собрать индекс полностью</button>');
  const root = wiz.overlay;
  root.querySelector('#wInit').onclick = async () => {
    try {
      const r = await api('/api/setup/init-db', { method: 'POST', body: '{}' });
      toast(r.created ? 'база создана' : 'база уже существует');
      await loadState();
      drawIndex();
    } catch (e) { toast(e.message || 'не удалось'); }
  };
  root.querySelector('#wBuildBtn').onclick = () => startBuild();
  if (wiz.jobId) renderWizJob();
}

async function startBuild() {
  try {
    const data = await api('/api/index/build', { method: 'POST', body: '{}' });
    attachWizJob(data.job);
    toast('сборка индекса запущена — это минуты');
  } catch (e) { toast(e.message || 'не удалось запустить сборку'); }
}

function renderWizJob() {
  if (!wiz) return;
  const box = wiz.overlay.querySelector('#wizJob');
  if (!box) return;
  box.innerHTML = '';
  box.appendChild(jobView(wiz.jobState, { log: true, logLines: wiz.logLines }));
}

function attachWizJob(job) {
  if (!wiz || !job) return;
  wiz.jobId = job.id;
  wiz.jobState = job;
  renderWizJob();
  watchJob(job.id, {
    onEvent: (ev) => {
      if (!wiz) return;
      if (ev.type === 'log' && ev.line) {
        wiz.logLines.push(ev.line);
        if (wiz.logLines.length > 400) wiz.logLines.shift();
      }
      renderWizJob();
    },
    onState: (st) => { if (wiz) { wiz.jobState = st; renderWizJob(); } },
    onFinal: async (st) => {
      if (!wiz) return;
      wiz.jobState = st || wiz.jobState;
      renderWizJob();
      await loadState();
      if (wiz && wiz.step === 3) drawIndex();
      toast(st && st.status === 'done' ? 'индекс собран' : 'сборка не завершилась — смотрите журнал');
      document.dispatchEvent(new CustomEvent('kb:index-updated'));
    }
  });
}

// ------------------------------------------------------------------ шаг 4

function drawFirstSource() {
  const body = wiz.overlay.querySelector('#wizBody');
  const counts = (wiz.state && wiz.state.counts) || {};
  const items = counts.sources || 0;      // свои источники: папки, добавленные руками
  const corpora = counts.corpora || 0;    // корпуса из профиля проекта, уже в индексе
  // «источников в реестре: 0» на полной базе читалось как поломка: у проекта с профилем
  // (по профилю проекта) 27 корпусов приходят из project.yaml, а реестр пуст. Показываем оба числа.
  body.innerHTML =
    '<div class="wiz-intro">' +
    (corpora > 0
      ? `База уже наполнена: корпусов в индексе ${nfmt(corpora)}. `
      : 'Дальше — источник: папка с документами проекта. ') +
    'Загрузите файлы (docx, pdf, md, txt, html, csv, json, rtf, xlsx) — база сама нарежет их ' +
    'на фрагменты, посчитает эмбеддинги и добавит в поиск.</div>' +
    `<div class="mini">своих источников (папок): ${nfmt(items)} · корпусов в индексе: ${nfmt(corpora)}</div>` +
    '<ol class="wiz-next">' +
    (corpora > 0
      ? '<li>Свой источник нужен для папки с документами, которой нет в профиле проекта.</li>' +
        '<li>Проверьте поиск: код ФР, объект метаданных, формулировку из документа.</li>' +
        '<li>Ночной прогон (<b>python -m kb.night_run</b>) обновляет корпуса профиля: Confluence, почту, чаты.</li>'
      : '<li>Создайте источник и загрузите 2–3 файла.</li>' +
        '<li>Проверьте поиск: код ФР, объект метаданных, формулировку из документа.</li>' +
        '<li>Ночной прогон (<b>python -m kb.night_run</b>) дополнит базу Confluence, почтой и чатами.</li>') +
    '</ol>';
  nav('<button class="btn primary" id="wNewSource">Создать источник</button>');
  wiz.overlay.querySelector('#wNewSource').onclick = () => {
    close(true);
    document.dispatchEvent(new CustomEvent('kb:source-open', { detail: { slug: '' } }));
  };
}

// ------------------------------------------------------------------ шаг 5: языки

async function drawLanguage() {
  const body = wiz.overlay.querySelector('#wizBody');
  body.innerHTML = '<div class="loading">читаю языковые настройки…</div>';
  try {
    wiz.lang = await api('/api/settings/language');
  } catch (e) {
    body.innerHTML = `<div class="err">${escapeHtml(e.message || e)}</div>`;
    return;
  }
  if (wiz) renderLanguage();
}

function renderLanguage() {
  if (!wiz || !wiz.lang) return;
  const s = wiz.lang;
  const langs = s.languages || [];
  const cross = s.cross_language || {};
  const body = wiz.overlay.querySelector('#wizBody');

  const langOptions = (selected) => (langs.length ? langs : [{ code: 'ru', label: 'русский' }])
    .map((l) => `<option value="${escapeHtml(l.code)}" ${l.code === selected ? 'selected' : ''}>` +
      `${escapeHtml(l.label)} · ${escapeHtml(l.code)}</option>`).join('');

  const langRows = langs.map((l) =>
    '<div class="langrow">' +
      `<input class="code" value="${escapeHtml(l.code)}" aria-label="код языка">` +
      `<input class="label" value="${escapeHtml(l.label)}" aria-label="название языка">` +
      '<button class="btn tiny ghost" data-del title="Удалить язык">×</button></div>').join('');

  const prompts = s.prompt || {};
  const promptFields = PROMPT_FIELDS.map(([key, label, hint]) =>
    '<label class="field">' +
      `<span>${escapeHtml(label)} <span class="hint">${escapeHtml(hint)}</span></span>` +
      `<textarea data-prompt="${key}" rows="3">${escapeHtml(prompts[key] || '')}</textarea></label>`).join('');

  const refusal = s.refusal || {};
  const refRows = langs.filter((l) => l.code !== 'auto').map((l) => {
    const vals = refusal[l.code] || {};
    return `<div class="refgrid" data-ref="${escapeHtml(l.code)}">` +
      `<span class="hd">${escapeHtml(l.code)}</span>` +
      REFUSAL_FIELDS.map(([key, title]) =>
        `<input data-phrase="${key}" value="${escapeHtml(vals[key] || '')}" title="${escapeHtml(title)}">`).join('') +
      '</div>';
  }).join('');

  const terms = Object.entries(cross.term_map || {})
    .map(([k, v]) => `${k} = ${v}`).join('\n');

  body.innerHTML =
    '<div class="wiz-intro">Язык ответа, перевод цитат, список языков, правила промпта, ' +
    'служебные фразы отказа и кросс-языковой поиск. Всё сохраняется в <b>project.yaml</b> ' +
    'и действует одинаково в панели, CLI и боте.</div>' +

    '<div class="two">' +
      `<label class="field"><span>Язык ответа по умолчанию</span><select id="lgMain">${langOptions(s.language)}</select></label>` +
      '<label class="field"><span>Цитаты</span>' +
        `<label class="chk"><input type="checkbox" id="lgQuotes" ${s.translate_citations ? 'checked' : ''}> ` +
        'переводить цитаты на язык ответа</label>' +
      '</label>' +
    '</div>' +

    '<div class="wiz-sub">Языки для выбора <span class="mini">код — 2–8 латинских букв, «auto» — язык вопроса</span></div>' +
    `<div class="langs" id="lgLangs">${langRows}</div>` +
    '<button class="btn tiny" id="lgAdd">+ язык</button>' +

    '<details class="wiz-det"><summary>Правила промпта <span class="mini">текст, который уходит модели</span></summary>' +
      promptFields + '</details>' +

    '<details class="wiz-det"><summary>Служебные фразы отказа <span class="mini">пишет код, а не модель</span></summary>' +
      '<div class="refgrid"><span class="hd"></span>' +
      REFUSAL_FIELDS.map(([, title]) => `<span class="hd">${escapeHtml(title)}</span>`).join('') + '</div>' +
      (refRows || '<div class="mini">языков нет</div>') +
      '<div class="mini">Незаполненный язык получает английский вариант; все три поля строки ' +
      'заполняются вместе.</div></details>' +

    '<details class="wiz-det"><summary>Кросс-языковой поиск <span class="mini">перевод запроса на язык корпуса</span></summary>' +
      `<label class="chk"><input type="checkbox" id="lgCrossOn" ${cross.enabled ? 'checked' : ''}> ` +
      'искать запрос на другом языке через перевод</label>' +
      '<div class="two">' +
        `<label class="field"><span>Языки корпуса <span class="hint">через запятую</span></span>` +
        `<input id="lgCrossLangs" value="${escapeHtml((cross.languages || []).join(', '))}"></label>` +
        `<label class="field"><span>Целевой язык перевода</span><select id="lgCrossTarget">${langOptions(cross.target_lang)}</select></label>` +
      '</div>' +
      '<div class="two">' +
        '<label class="field"><span>Применять к</span><select id="lgCrossApply">' +
          `<option value="all" ${cross.apply_to !== 'definition' ? 'selected' : ''}>к любым запросам</option>` +
          `<option value="definition" ${cross.apply_to === 'definition' ? 'selected' : ''}>только к запросам-определениям</option>` +
        '</select></label>' +
        `<label class="field"><span>Модель перевода <span class="hint">пусто — модель ответов</span></span>` +
        `<input id="lgCrossModel" value="${escapeHtml(cross.model || '')}"></label>` +
      '</div>' +
      '<label class="field"><span>Промпт перевода <span class="hint">{target_language}, {text}</span></span>' +
        `<textarea id="lgCrossPrompt" rows="3">${escapeHtml(cross.prompt || '')}</textarea></label>` +
      '<label class="field"><span>Словарь терминов <span class="hint">по строке «термин = перевод»; срабатывает раньше модели</span></span>' +
        `<textarea id="lgTerms" rows="3">${escapeHtml(terms)}</textarea></label>` +
    '</details>';

  nav('<button class="btn" id="lgSave">Сохранить</button>' +
      '<button class="btn" id="lgReset" title="Перечитать из project.yaml">Отменить правки</button>');

  const bindDel = (root) => root.querySelectorAll('[data-del]').forEach((b) => {
    b.onclick = () => b.closest('.langrow').remove();
  });
  bindDel(body);
  body.querySelector('#lgAdd').onclick = () => {
    const row = document.createElement('div');
    row.className = 'langrow';
    row.innerHTML = '<input class="code" placeholder="en" aria-label="код языка">' +
      '<input class="label" placeholder="английский" aria-label="название языка">' +
      '<button class="btn tiny ghost" data-del title="Удалить язык">×</button>';
    body.querySelector('#lgLangs').appendChild(row);
    bindDel(row);
    row.querySelector('.code').focus();
  };
  wiz.overlay.querySelector('#lgReset').onclick = () => drawLanguage();
  wiz.overlay.querySelector('#lgSave').onclick = () => saveLanguage();
}

function readLanguage() {
  const body = wiz.overlay.querySelector('#wizBody');
  const languages = Array.from(body.querySelectorAll('#lgLangs .langrow')).map((row) => ({
    code: row.querySelector('.code').value.trim(),
    label: row.querySelector('.label').value.trim()
  })).filter((x) => x.code || x.label);

  const prompt = {};
  PROMPT_FIELDS.forEach(([key]) => {
    prompt[key] = body.querySelector(`[data-prompt="${key}"]`).value.trim();
  });

  const refusal = {};
  body.querySelectorAll('[data-ref]').forEach((row) => {
    refusal[row.dataset.ref] = {};
    REFUSAL_FIELDS.forEach(([key]) => {
      refusal[row.dataset.ref][key] = row.querySelector(`[data-phrase="${key}"]`).value.trim();
    });
  });

  const termMap = {};
  body.querySelector('#lgTerms').value.split('\n').forEach((line) => {
    const i = line.indexOf('=');
    if (i > 0) termMap[line.slice(0, i).trim()] = line.slice(i + 1).trim();
  });

  return {
    language: body.querySelector('#lgMain').value,
    translate_citations: body.querySelector('#lgQuotes').checked,
    languages,
    prompt,
    refusal,
    cross_language: {
      enabled: body.querySelector('#lgCrossOn').checked,
      languages: body.querySelector('#lgCrossLangs').value.split(/[,;\s]+/).filter(Boolean),
      target_lang: body.querySelector('#lgCrossTarget').value,
      apply_to: body.querySelector('#lgCrossApply').value,
      model: body.querySelector('#lgCrossModel').value.trim(),
      prompt: body.querySelector('#lgCrossPrompt').value.trim(),
      term_map: termMap
    }
  };
}

async function saveLanguage() {
  if (!wiz) return;
  const payload = readLanguage();
  if (!payload.languages.length) { toast('список языков пуст'); return; }
  const bad = Object.entries(payload.refusal).filter(([, v]) => {
    const filled = REFUSAL_FIELDS.filter(([key]) => v[key]).length;
    return filled > 0 && filled < REFUSAL_FIELDS.length;
  });
  if (bad.length) {
    toast('фразы отказа: заполните все три поля или ни одного — ' + bad.map(([c]) => c).join(', '));
    return;
  }
  payload.refusal = Object.fromEntries(Object.entries(payload.refusal)
    .filter(([, v]) => REFUSAL_FIELDS.every(([key]) => v[key])));
  try {
    wiz.lang = await api('/api/settings/language', { method: 'POST', body: JSON.stringify(payload) });
    renderLanguage();
    markClean();
    toast('языковые настройки сохранены в project.yaml');
    // быстрые контролы в строке фильтров должны увидеть новый набор языков
    document.dispatchEvent(new CustomEvent('kb:language-changed'));
  } catch (e) {
    toast(e.message || 'не удалось сохранить языковые настройки');
  }
}

// ------------------------------------------------------------------ шаг 6: исследование

async function drawResearch() {
  const body = wiz.overlay.querySelector('#wizBody');
  body.innerHTML = '<div class="loading">читаю настройки исследования…</div>';
  try {
    wiz.research = await api('/api/settings/research');
  } catch (e) {
    body.innerHTML = `<div class="err">${escapeHtml(e.message || e)}</div>`;
    return;
  }
  if (wiz) renderResearch();
}

function renderResearch() {
  if (!wiz || !wiz.research) return;
  const s = wiz.research;
  const prompts = s.prompt || {};
  const body = wiz.overlay.querySelector('#wizBody');
  const numField = (id, label, value, hint, step) =>
    '<label class="field">' +
      `<span>${escapeHtml(label)}${hint ? ` <span class="hint">${escapeHtml(hint)}</span>` : ''}</span>` +
      `<input id="${id}" type="number" min="0" step="${step || 1}" value="${escapeHtml(value)}"></label>`;

  body.innerHTML =
    '<div class="wiz-intro">Режим «исследование»: вопрос разбирается на аспекты, по каждому ' +
    'идёт отдельный поиск, ответ строится по разделам. Промпты уходят модели как есть — ' +
    'правьте их здесь, они сохраняются в <b>project.yaml</b> (секция <code>research:</code>) ' +
    'и действуют в панели, CLI, боте и TUI.</div>' +

    '<div class="two">' +
      `<label class="chk"><input type="checkbox" id="rsOn" ${s.enabled ? 'checked' : ''}> ` +
      'режим доступен в интерфейсах</label>' +
      `<label class="chk"><input type="checkbox" id="rsBot" ${s.bot ? 'checked' : ''}> ` +
      'команда /research в Telegram-боте</label>' +
    '</div>' +

    '<div class="two">' +
      numField('rsMaxQ', 'Аспектов в плане', s.max_subqueries, '2–8') +
      numField('rsK', 'Фрагментов на подзапрос', s.k_per_query) +
    '</div>' +
    '<div class="two">' +
      numField('rsMaxFrag', 'Всего фрагментов в контексте', s.max_fragments) +
      numField('rsPerDoc', 'Не больше одного документа', s.max_per_doc) +
    '</div>' +
    '<div class="two">' +
      numField('rsRefine', 'Уточняющих проходов', s.refine_rounds, '0 — выключить') +
      numField('rsBudget', 'Лимит времени, с', s.time_budget_s, '', 10) +
    '</div>' +

    '<div class="two">' +
      '<label class="field"><span>Модель плана <span class="hint">пусто — llm.cheap_model</span></span>' +
      `<input id="rsPlanModel" value="${escapeHtml(s.plan_model || '')}"></label>` +
      '<label class="field"><span>Модель синтеза <span class="hint">пусто — llm.chat_model</span></span>' +
      `<input id="rsSynthModel" value="${escapeHtml(s.synth_model || '')}"></label>` +
    '</div>' +

    '<label class="field"><span>Аспекты <span class="hint">через запятую — подсказки ' +
    'планировщику и основа чернового плана; при ИИ-поиске не используются</span></span>' +
    `<input id="rsFacets" value="${escapeHtml((s.facets || []).join(', '))}"></label>` +

    '<details class="wiz-det" open><summary>Промпт плана ' +
    '<span class="mini">плейсхолдеры: {question}, {max}, {facets}</span></summary>' +
    `<textarea id="rsPlanPrompt" rows="10">${escapeHtml(prompts.plan || '')}</textarea>` +
    '<div class="mini">Плейсхолдер {question} обязателен: без него режим дописывает вопрос сам, ' +
    'но формулировка задания остаётся вашей.</div></details>' +

    '<details class="wiz-det"><summary>Промпт ИИ-поиска ' +
    '<span class="mini">плейсхолдеры: {question}, {max}, {INTRO}</span></summary>' +
    `<textarea id="rsPlanAiPrompt" rows="12">${escapeHtml(prompts.plan_ai || '')}</textarea>` +
    '<div class="mini">Работает при включённом флаге «ИИ-поиск» в режиме «Исследование»: ' +
    'аспекты определяет модель по смыслу вопроса, поэтому список «Аспекты» выше в этом режиме ' +
    'не используется и плейсхолдер {facets} здесь не подставляется. {question} обязателен.</div></details>' +

    '<details class="wiz-det"><summary>Промпт синтеза ' +
    '<span class="mini">{INTRO}, {NO_ANSWER}, {QUOTE_RULES}, {LANG_RULES}</span></summary>' +
    `<textarea id="rsPrompt" rows="14">${escapeHtml(prompts.synth || '')}</textarea>` +
    '<div class="mini">Плейсхолдеры языка и цитат подставляются из настроек шага «Языки» — ' +
    'не удаляйте их, иначе правила языка и перевода цитат перестанут действовать.</div></details>';

  nav('<button class="btn primary" id="rsSave">Сохранить</button>' +
      '<button class="btn" id="rsReset" title="Перечитать из project.yaml">Отменить правки</button>');
  wiz.overlay.querySelector('#rsReset').onclick = () => drawResearch();
  wiz.overlay.querySelector('#rsSave').onclick = () => saveResearch();
}

function readResearch() {
  const body = wiz.overlay.querySelector('#wizBody');
  const val = (id) => body.querySelector('#' + id).value.trim();
  const int = (id, fallback) => {
    const n = Number(val(id));
    return Number.isFinite(n) ? Math.max(0, Math.round(n)) : fallback;
  };
  const budget = Number(val('rsBudget'));
  return {
    enabled: body.querySelector('#rsOn').checked,
    bot: body.querySelector('#rsBot').checked,
    max_subqueries: int('rsMaxQ', 5) || 5,
    k_per_query: int('rsK', 4) || 4,
    max_fragments: int('rsMaxFrag', 20) || 20,
    max_per_doc: int('rsPerDoc', 2) || 2,
    refine_rounds: int('rsRefine', 0),
    time_budget_s: Number.isFinite(budget) && budget > 0 ? budget : 150,
    plan_model: val('rsPlanModel'),
    synth_model: val('rsSynthModel'),
    facets: val('rsFacets').split(/[,;\n]+/).map((x) => x.trim()).filter(Boolean),
    prompt: { plan: val('rsPlanPrompt'), synth: val('rsPrompt'),
              plan_ai: val('rsPlanAiPrompt') }
  };
}

async function saveResearch() {
  if (!wiz) return;
  const payload = readResearch();
  if (!payload.facets.length) { toast('список аспектов пуст: укажите хотя бы один'); return; }
  if (!payload.prompt.plan || !payload.prompt.synth || !payload.prompt.plan_ai) {
    toast('промпты плана, ИИ-поиска и синтеза не могут быть пустыми');
    return;
  }
  try {
    wiz.research = await api('/api/settings/research',
                             { method: 'POST', body: JSON.stringify(payload) });
    renderResearch();
    markClean();
    toast('настройки исследования сохранены в project.yaml');
  } catch (e) {
    toast(e.message || 'не удалось сохранить настройки исследования');
  }
}

// ------------------------------------------------------------------ шаг 7: анализ документов

// Режим «анализ» (кнопки «Заполнить фильтр по запросу» и «Анализ подобранных документов»)
// живёт на секции профиля analysis, а не research: свои шаблоны промптов и свои лимиты.
// Правятся здесь, сохраняются в project.yaml (analysis.prompt.doc / analysis.prompt.synth).
async function drawAnalysis() {
  const body = wiz.overlay.querySelector('#wizBody');
  body.innerHTML = '<div class="loading">читаю настройки анализа…</div>';
  try {
    wiz.analysis = await api('/api/settings/analysis');
  } catch (e) {
    body.innerHTML = `<div class="err">${escapeHtml(e.message || e)}</div>`;
    return;
  }
  if (wiz) renderAnalysis();
}

function renderAnalysis() {
  if (!wiz || !wiz.analysis) return;
  const s = wiz.analysis;
  const prompts = s.prompt || {};
  const body = wiz.overlay.querySelector('#wizBody');

  body.innerHTML =
    '<div class="wiz-intro">Режим «анализ»: кнопка <b>«Анализ подобранных документов»</b> ' +
    'отправляет в модель каждый документ из отбора целиком, отдельным вызовом, а затем ' +
    'собирает сводный отчёт по аспектам. Промпты ниже сохраняются в <b>project.yaml</b> ' +
    '(секция <code>analysis:</code>) и действуют сразу — перезапуск не нужен; кэш разборов ' +
    'после правки шаблона не переиспользуется.</div>' +

    '<div class="two">' +
      '<label class="field"><span>Предложений в summary на документ ' +
      '<span class="hint">1–12; больше — развёрнутее разбор каждого документа</span></span>' +
      `<input id="anSentences" type="number" min="1" max="12" step="1" ` +
      `value="${escapeHtml(String(s.summary_sentences || 3))}"></label>` +
      '<span></span>' +
    '</div>' +

    '<details class="wiz-det" open><summary>Промпт разбора одного документа ' +
    '<span class="mini">{question} {aspects} {language} {summary_sentences} {document}</span>' +
    '</summary>' +
    `<textarea id="anPromptDoc" rows="14">${escapeHtml(prompts.doc || '')}</textarea>` +
    '<div class="mini">Плейсхолдер {document} обязателен: вместо него подставляется текст ' +
    'документа. {QUOTE_RULES} — правило цитат из настроек шага «Языки» (перевод цитат ' +
    'включён или нет), {summary_sentences} — число из поля выше. Отсутствующие ' +
    'плейсхолдеры язык/цитаты/развёрнутость дописываются к промпту автоматически.</div></details>' +

    '<details class="wiz-det"><summary>Промпт сводного отчёта ' +
    '<span class="mini">{question} {aspects} {language} {results}</span></summary>' +
    `<textarea id="anPromptSynth" rows="14">${escapeHtml(prompts.synth || '')}</textarea>` +
    '<div class="mini">Сюда приходят только результативные находки ({results}); документы, ' +
    'признанные нерелевантными, в модель не уходят — раздел о них дописывает программа ' +
    'в конце отчёта.</div></details>';

  nav('<button class="btn primary" id="anSave">Сохранить</button>' +
      '<button class="btn" id="anReset" title="Перечитать из project.yaml">Отменить правки</button>');
  wiz.overlay.querySelector('#anReset').onclick = () => drawAnalysis();
  wiz.overlay.querySelector('#anSave').onclick = () => saveAnalysis();
}

function readAnalysis() {
  const body = wiz.overlay.querySelector('#wizBody');
  const val = (id) => body.querySelector('#' + id).value.trim();
  const sentences = Number(val('anSentences'));
  return {
    summary_sentences: Number.isFinite(sentences) ? Math.round(sentences) : 3,
    prompt: { doc: val('anPromptDoc'), synth: val('anPromptSynth') }
  };
}

async function saveAnalysis() {
  if (!wiz) return;
  const payload = readAnalysis();
  if (!(payload.summary_sentences >= 1 && payload.summary_sentences <= 12)) {
    toast('предложений в summary: от 1 до 12');
    return;
  }
  if (!payload.prompt.doc || !payload.prompt.synth) {
    toast('промпт разбора документа и промпт сводного отчёта не могут быть пустыми');
    return;
  }
  if (!payload.prompt.doc.includes('{document}')) {
    toast('в промпте разбора нет плейсхолдера {document}: документ не попадёт в запрос');
    return;
  }
  try {
    wiz.analysis = await api('/api/settings/analysis',
                             { method: 'POST', body: JSON.stringify(payload) });
    renderAnalysis();
    markClean();
    toast('промпты анализа сохранены в project.yaml');
  } catch (e) {
    toast(e.message || 'не удалось сохранить настройки анализа');
  }
}

// ------------------------------------------------------------------ запуск

export function initSetup() {
  document.addEventListener('kb:setup-open', () => openWizard(1));
  document.addEventListener('kb:index-build', () => {
    openWizard(3).then(() => {
      const ready = (wiz && wiz.state && wiz.state.build_ready) || {};
      if (ready.has_corpus) startBuild();
      else toast('полная сборка недоступна: нет выгрузок — наполните источник или запустите ночной ингест');
    });
  });
  api('/api/setup/state').then((state) => {
    if (state && state.needs_wizard) openWizard(1);
  }).catch(() => { /* мастер не должен ломать загрузку страницы */ });
}
