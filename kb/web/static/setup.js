// Мастер первого запуска: диагностика → провайдер и модель → индекс → первый источник.
// Показывается сам, когда индекс пуст или чего-то критично не хватает; позже
// открывается кнопкой «настройки базы» на вкладке «Источники».

import { $, api, el, escapeHtml, nfmt, toast } from './util.js';
import { watchJob, jobView } from './jobs.js';

let wiz = null;                 // { overlay, step, state, jobId, logLines, state2 }
const LEVEL = { ok: ['ok', 'ок'], warn: ['warn', 'внимание'], fail: ['bad', 'ошибка'] };

const STEP_TITLES = ['Проверка окружения', 'Провайдер и модель', 'Индекс', 'Первый источник'];

// ------------------------------------------------------------------ модалка

function shell() {
  close(true);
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
  document.addEventListener('keydown', onEsc);
  document.body.appendChild(overlay);
  wiz = { overlay, step: 1, state: null, jobId: '', logLines: [], jobState: null };
  return overlay;
}

function onEsc(e) {
  if (e.key === 'Escape' && wiz) close(false);
}

function close(markDismissed) {
  if (!wiz) return;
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
  else drawFirstSource();
}

function nav(extraHtml, opts = {}) {
  const foot = wiz.overlay.querySelector('#wizFoot');
  foot.innerHTML = extraHtml +
    '<span class="grow"></span>' +
    (wiz.step > 1 ? '<button class="btn ghost" id="wPrev">Назад</button>' : '') +
    (wiz.step < 4 ? '<button class="btn primary" id="wNext">Далее</button>'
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
  const items = (wiz.state && wiz.state.counts && wiz.state.counts.sources) || 0;
  body.innerHTML =
    '<div class="wiz-intro">Дальше — источник: папка с документами проекта. ' +
    'Загрузите файлы (docx, pdf, md, txt, html, csv, json, rtf, xlsx) — база сама нарежет их ' +
    'на фрагменты, посчитает эмбеддинги и добавит в поиск.</div>' +
    `<div class="mini">источников в реестре: ${nfmt(items)}</div>` +
    '<ol class="wiz-next"><li>Создайте источник и загрузите 2–3 файла.</li>' +
    '<li>Проверьте поиск: код ФР, объект метаданных, формулировку из документа.</li>' +
    '<li>Ночной прогон (<b>python -m kb.night_run</b>) дополнит базу Confluence, почтой и чатами.</li></ol>';
  nav('<button class="btn primary" id="wNewSource">Создать источник</button>');
  wiz.overlay.querySelector('#wNewSource').onclick = () => {
    close(true);
    document.dispatchEvent(new CustomEvent('kb:source-open', { detail: { slug: '' } }));
  };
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
