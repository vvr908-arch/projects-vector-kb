// Задания: список, живой прогресс, отмена.
// Задание живёт на сервере (kb/jobs.py), клиент подписывается на SSE-поток и
// перерисовывает прогресс. Один и тот же виджет используется в диалоге источника
// и на вкладке «Задания».

import { $, api, el, escapeHtml, toast, nfmt } from './util.js';

const PHASE_LABELS = {
  scan: 'поиск файлов',
  read: 'чтение выгрузки',
  parse: 'разбор и нарезка',
  write: 'запись фрагментов',
  embed: 'эмбеддинги',
  prepare: 'подготовка',
  cleanup: 'чистка прежних версий',
  fts: 'полнотекстовый индекс',
  codes: 'коды ФР/ФТ',
  finalize: 'фиксация состояния',
  build: 'сборка индекса',
  done: 'готово'
};

export const phaseLabel = (p) => PHASE_LABELS[p] || p || '';

export const STATUS_LABELS = {
  pending: 'в очереди', running: 'идёт', done: 'готово',
  error: 'ошибка', cancelled: 'отменено'
};

// --------------------------------------------------------------- живой прогресс

let streams = new Map();          // jobId → EventSource

export function watchJob(jobId, handlers = {}) {
  if (!jobId) return null;
  stopWatch(jobId);
  const since = handlers.since || 0;
  const src = new EventSource(`/api/jobs/${encodeURIComponent(jobId)}/stream?since=${since}`);
  streams.set(jobId, src);

  const onEvent = (ev) => {
    let payload = null;
    try { payload = JSON.parse(ev.data); } catch (e) { return; }
    const state = payload.state || payload;
    const event = payload.event || null;
    if (event && handlers.onEvent) handlers.onEvent(event, state);
    if (handlers.onState) handlers.onState(state);
  };
  src.addEventListener('job', onEvent);
  src.addEventListener('final', (ev) => {
    let state = null;
    try { state = JSON.parse(ev.data); } catch (e) { state = null; }
    stopWatch(jobId);
    if (handlers.onFinal) handlers.onFinal(state);
  });
  src.onerror = () => {
    // поток закрылся (сервер завершил ответ) — доспросим финальное состояние один раз
    stopWatch(jobId);
    api(`/api/jobs/${encodeURIComponent(jobId)}`)
      .then((state) => { if (handlers.onFinal) handlers.onFinal(state); })
      .catch(() => { if (handlers.onError) handlers.onError(); });
  };
  return src;
}

export function stopWatch(jobId) {
  const src = streams.get(jobId);
  if (src) {
    try { src.close(); } catch (e) { /* уже закрыт */ }
    streams.delete(jobId);
  }
}

// --------------------------------------------------------------- виджет

export function jobView(state, opts = {}) {
  const box = el('div', 'job' + (state && state.status === 'error' ? ' bad' : ''));
  if (!state) {
    box.innerHTML = '<div class="mini">задание не запущено</div>';
    return box;
  }
  const pctValue = Math.max(0, Math.min(100, Number(state.progress) || 0));
  const status = STATUS_LABELS[state.status] || state.status;
  box.innerHTML =
    `<div class="job-top"><span class="job-t">${escapeHtml(state.title || state.kind || 'задание')}</span>` +
    `<span class="grow"></span><span class="mini">${escapeHtml(phaseLabel(state.phase))}` +
    `${state.status === 'running' ? ' · ' + pctValue + '%' : ' · ' + escapeHtml(status)}</span></div>` +
    `<div class="prog"><i style="width:${pctValue}%"></i></div>` +
    `<div class="mini job-msg">${escapeHtml(state.message || '')}</div>`;
  if (state.error) {
    const err = el('div', 'err', state.error);
    box.appendChild(err);
  }
  if (opts.log) {
    const details = el('details', 'job-log');
    details.innerHTML = `<summary>журнал <span class="mini">${nfmt((opts.logLines || []).length)} строк</span></summary>` +
      `<pre>${escapeHtml((opts.logLines || []).join('\n'))}</pre>`;
    box.appendChild(details);
  }
  return box;
}

// --------------------------------------------------------------- вкладка

let pollTimer = null;
let lastJobs = [];

function renderJobsList(items) {
  const box = $('#jobs');
  if (!box) return;
  lastJobs = items || [];
  box.innerHTML = '';
  if (!lastJobs.length) {
    box.innerHTML = '<div class="empty-s" style="padding:10px">Фоновых заданий нет. ' +
      'Ингест источника, сборка индекса и чистка после удаления файла появляются здесь.</div>';
    return;
  }
  lastJobs.forEach((job) => {
    const card = jobView(job);
    card.dataset.job = job.id;
    const acts = el('div', 'job-acts');
    if (job.status === 'running' || job.status === 'pending') {
      const cancel = el('button', 'btn tiny ghost', 'отменить');
      cancel.onclick = async (e) => {
        e.stopPropagation();
        try { await api(`/api/jobs/${encodeURIComponent(job.id)}/cancel`, { method: 'POST', body: '{}' }); }
        catch (err) { toast(err.message || 'не удалось отменить'); }
      };
      acts.appendChild(cancel);
    }
    if (job.meta && job.meta.slug) {
      const open = el('button', 'btn tiny ghost', 'источник');
      open.onclick = (e) => {
        e.stopPropagation();
        document.dispatchEvent(new CustomEvent('kb:source-open', { detail: { slug: job.meta.slug } }));
      };
      acts.appendChild(open);
    }
    if (job.result && Object.keys(job.result).length) {
      const r = job.result;
      const line = el('div', 'mini', r.added ? `+${nfmt(r.added)} фрагм.`
        : (r.removed ? `−${nfmt(r.removed)} фрагм.` : 'без изменений') +
        (r.removed && r.added ? `, −${nfmt(r.removed)}` : '') +
        (r.chunks ? `, всего в источнике ${nfmt(r.chunks)}` : '') +
        (r.seconds ? ` · ${r.seconds} с` : ''));
      acts.appendChild(line);
    }
    if (acts.childNodes.length) card.appendChild(acts);
    box.appendChild(card);
  });
}

export async function refreshJobs() {
  try {
    const data = await api('/api/jobs');
    renderJobsList(data.items);
  } catch (e) { /* вкладка не критична */ }
}

function startPolling() {
  stopPolling();
  refreshJobs();
  pollTimer = setInterval(() => {
    if (lastJobs.some((j) => j.status === 'running' || j.status === 'pending')) refreshJobs();
  }, 2000);
}

function stopPolling() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = null;
}

export function initJobs() {
  document.addEventListener('kb:jobs-refresh', refreshJobs);
  document.addEventListener('kb:tab-jobs', startPolling);
  // при завершении задания список перерисовывается, даже если вкладка закрыта
  setInterval(() => {
    if (lastJobs.some((j) => j.status === 'running' || j.status === 'pending')) refreshJobs();
  }, 5000);
}
