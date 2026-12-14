// Режим «Анализ»: две отдельные кнопки в строке фильтров.
//
//   1. «Заполнить фильтр по запросу» — многоязычный скрининг по каждому источнику
//      с текущими фильтрами панели. Результат кладётся В ОТБОР документов (тот же
//      фильтр ◻, что набирается в дереве), показывается список и смета. Ни одного
//      платного вызова модели на этом шаге нет.
//   2. «Анализ подобранных документов» — в модель уходит ровно то, что осталось в
//      отборе: каждый документ целиком, отдельным вызовом, параллельно. В конце —
//      сводный отчёт по аспектам и список рассмотренных, но нерелевантных документов.
//
// Опция «сохранять добавленные вручную»: при заполнении фильтра документы, которые
// пользователь выбрал сам, остаются, даже если поиск их не нашёл. Снятая галочка —
// фильтр заменяется результатом поиска целиком.
import {
  $, api, qs, state, el, toast, nfmt, errorBlock, escapeHtml, renderRich
} from './util.js';
import { currentParams, pushBot, setWho, stageLine } from './chat.js';

let es = null;
let screenEs = null;

const query = () => ($('#q') ? $('#q').value : '').trim();

function keepManual() {
  const box = $('#anKeep');
  return box ? box.checked : true;
}

const money = (n) => '$' + Number(n || 0).toFixed(4);

function stageText(pending, text) {
  if (!pending || !pending.parentElement) return;
  const line = pending.querySelector('.stage span:last-child');
  if (line) line.textContent = text;
}

// --------------------------------------------------------------- шаг 1: скрининг

function fillDocs(list, keep) {
  if (!keep) state.docs.clear();
  for (const it of list || []) {
    if (!it || !it.key) continue;
    state.docs.set(it.key, {
      source: String(it.source || ''),
      docId: String(it.doc_id == null ? '' : it.doc_id),
      title: String(it.title || '')
    });
  }
  // плашки отбора и подсветка дерева перерисовываются по этому событию (app.js/tree.js)
  document.dispatchEvent(new CustomEvent('kb:docs-changed'));
  return state.docs.size;
}

function planBlock(data) {
  const box = el('div', 'view-an');
  const est = data.estimate || {};
  const docs = data.docs || [];
  const head = el('div', 'an-head');
  head.innerHTML = `<b>В отбор добавлено документов: ${docs.length}</b>` +
    `<div class="mini">кандидатов ${nfmt(data.candidates || 0)} · отброшено по порогу ` +
    `${nfmt(data.dropped || 0)} · поисков ${nfmt(data.searches || 0)} · ${data.elapsed ?? '—'} с` +
    `</div>`;
  box.appendChild(head);

  const estBox = el('div', 'an-est');
  estBox.innerHTML = `Оценка следующего шага: <b>≈ ${est.seconds ?? '—'} с</b> при параллельности ` +
    `${est.parallelism ?? '—'}, токенов ≈ ${nfmt(est.tokens_in || 0)} вход / ` +
    `${nfmt(est.tokens_out || 0)} выход, стоимость ≈ <b>${money(est.cost_usd)}</b>` +
    `<div class="mini">модель анализа ${escapeHtml(est.model || '')}, сводка ${escapeHtml(est.synth_model || '')}</div>`;
  box.appendChild(estBox);

  const list = el('div', 'an-list');
  docs.forEach((it, i) => {
    const row = el('div', 'an-row');
    const sections = (it.sections || []).join(', ') || '—';
    row.innerHTML = `<span class="n">${i + 1}</span>` +
      `<span class="ttl" title="${escapeHtml(it.title || '')}">${escapeHtml(it.title || it.doc_id || '')}</span>` +
      `<span class="src">${escapeHtml(it.source || '')}</span>` +
      `<span class="mini sec" title="${escapeHtml(sections)}">${escapeHtml(sections)}</span>` +
      `<span class="mini num">cos ${it.best_cos ?? '—'} · фрагм. ${it.hits ?? 0}</span>`;
    list.appendChild(row);
  });
  box.appendChild(list);
  box.appendChild(el('div', 'mini an-hint',
    'Документы лежат в отборе ◻ — лишние уберите в дереве или в панели отбора, ' +
    'нужные добавьте там же, затем нажмите «Анализ подобранных документов».'));
  return box;
}

function screen() {
  const q = query();
  if (!q) { toast('сначала введите запрос в поле поиска'); return; }
  const btn = $('#anScreen');
  const label = btn.innerHTML;
  btn.disabled = true;
  btn.textContent = 'подбираю документы…';
  const msg = pushBot();
  setWho(msg, 'анализ · подбор документов');
  const pending = stageLine(msg, 'многоязычный поиск по источникам…');
  const params = { ...currentParams(q, state.k), keep: keepManual() ? 1 : 0 };

  // Поток, а не один ответ: скрининг по десяткам источников идёт десятки секунд,
  // и в строке статуса видно, какой источник ищется сейчас и сколько уже найдено.
  if (screenEs) { screenEs.close(); screenEs = null; }
  const stream = new EventSource('/api/analysis/screen?' + qs(params));
  screenEs = stream;
  let got = false;

  const finish = () => {
    stream.close();
    if (screenEs === stream) screenEs = null;
    btn.disabled = false;
    btn.innerHTML = label;
  };

  stream.addEventListener('stage', (ev) => {
    const d = JSON.parse(ev.data);
    stageText(pending, `скрининг: ${d.detail || 'поиск по источникам'}…`);
  });

  stream.addEventListener('progress', (ev) => {
    const d = JSON.parse(ev.data);
    if (d.phase === 'search') {
      stageText(pending, `ищу источник ${d.source} (${d.lang || 'вопрос'}: «${d.query}») · найдено документов: ${d.docs ?? 0}`);
    } else {
      stageText(pending, `проверено источников ${d.i}/${d.n}: ${d.source} · ` +
        `фрагментов ${d.step}/${d.steps} · найдено документов: ${d.docs ?? 0}`);
    }
  });

  stream.addEventListener('answer', (ev) => {
    const data = JSON.parse(ev.data);
    got = true;
    if (pending.parentElement) pending.remove();
    const total = fillDocs(data.docs, keepManual());
    const fromSearch = (data.docs || []).length;
    setWho(msg, `анализ · отбор: ${total} документов` +
      (total > fromSearch ? ` (${total - fromSearch} были добавлены вручную)` : ''));
    msg.appendChild(planBlock(data));
    for (const note of data.failed || []) {
      msg.appendChild(el('div', 'mini an-warn', note));
    }
    $('#thread').scrollTop = $('#thread').scrollHeight;
  });

  stream.addEventListener('error', (ev) => {
    if (!ev.data) return;             // сетевой обрыв приходит без data — его ловит onerror
    let message = 'скрининг прервался';
    try { message = JSON.parse(ev.data).message || message; } catch (e) { /* не наш кадр */ }
    if (pending.parentElement) pending.remove();
    msg.appendChild(errorBlock(message));
    finish();
  });

  stream.addEventListener('done', () => finish());

  stream.onerror = () => {
    // штатное закрытие после done обрабатывает обработчик done; здесь — именно обрыв
    if (screenEs !== stream) return;
    finish();
    if (!got) {
      if (pending.parentElement) pending.remove();
      msg.appendChild(errorBlock('поток скрининга прервался: сервер не ответил'));
    }
  };
}

// ------------------------------------------------------- шаг 2: анализ отбора

// Панель сохранённого прогона: отчёт можно пересобрать, не платя за анализ документов
// заново — на диске лежат результаты всех субагентов.
function runBar(data, msg) {
  const bar = el('div', 'an-runbar');
  const cached = Number(data.cached || 0);
  bar.innerHTML = `<span class="mini">прогон сохранён: ${escapeHtml(data.run_id || '—')}` +
    (cached ? ` · разборов из кэша: ${cached}` : '') + '</span>' +
    '<span class="grow"></span>' +
    '<select class="sel" id="anReModel" title="Модель сводки при пересборке">' +
    '<option value="">как в профиле</option>' +
    '<option value="deepseek-v4-flash">быстрая</option>' +
    '<option value="deepseek-v4-flash-thinking">думающая</option></select>' +
    '<button class="btn tiny" id="anReBtn" title="Собрать отчёт заново по сохранённым результатам документов">Пересобрать отчёт</button>';
  const btn = bar.querySelector('#anReBtn');
  if (!data.run_id) { btn.disabled = true; btn.title = 'прогон не сохранён'; }
  btn.onclick = async () => {
    btn.disabled = true;
    const label = btn.textContent;
    btn.textContent = 'пересобираю…';
    try {
      const out = await api('/api/analysis/resynth', {
        method: 'POST',
        body: JSON.stringify({ id: data.run_id, model: bar.querySelector('#anReModel').value })
      });
      let rep = msg.querySelector('.view-answer');
      if (!rep) { rep = el('div', 'view-answer'); msg.insertBefore(rep, bar); }
      rep.innerHTML = out.report ? renderRich(out.report)
        : '<div class="err">сводка пуста: ' + escapeHtml(out.report_error || 'причина неизвестна') + '</div>';
      const st = out.stats || {};
      toast(`отчёт пересобран: ${st.model || '—'}, ${st.seconds ?? '—'} с, $${Number(st.cost_usd || 0).toFixed(4)}`);
    } catch (e) {
      toast('пересборка не удалась: ' + (e.message || e));
    } finally {
      btn.disabled = false;
      btn.textContent = label;
    }
  };
  return bar;
}

function statsTable(results) {
  const table = el('table', 'an-stats');
  const head = '<thead><tr><th>документ</th><th>релев.</th><th>ток. вх</th>' +
    '<th>ток. вых</th><th>время, с</th><th>$</th></tr></thead>';
  const rows = (results || []).map((r) => {
    const s = r.stats || {};
    const mark = r.relevant === true ? 'да' : r.relevant === false ? 'нет'
      : (r.error ? 'ошибка' : '—');
    return '<tr>' +
      `<td>${escapeHtml(String(r.title || r.doc_id || '').slice(0, 70))}` +
      ` <span class="mini">${escapeHtml(r.source || '')}${r.cached ? ' · кэш' : ''}</span></td>` +
      `<td class="c${mark === 'нет' ? ' no' : ''}">${mark}</td>` +
      `<td class="num">${nfmt(s.tokens_in || 0)}</td>` +
      `<td class="num">${nfmt(s.tokens_out || 0)}</td>` +
      `<td class="num">${s.seconds ?? '—'}</td>` +
      `<td class="num">${money(s.cost_usd)}</td></tr>`;
  }).join('');
  table.innerHTML = head + '<tbody>' + rows + '</tbody>';
  return table;
}

// Находки по документам: то, что модель вытащила из каждого релевантного документа.
// Показываем отдельными сворачиваемыми блоками — сводка может быть краткой или вовсе
// не собраться, а результаты анализа терять нельзя.
function findingsBlock(results) {
  const box = el('div', 'an-finds');
  const rel = (results || []).filter((r) => r.relevant !== false && !r.error
    && (r.findings || []).length);
  if (!rel.length) return box;
  box.appendChild(el('div', 'an-finds-head', 'Находки по документам'));
  rel.forEach((r) => {
    const det = document.createElement('details');
    det.className = 'an-find';
    const sum = document.createElement('summary');
    sum.innerHTML = `${escapeHtml(String(r.title || r.doc_id || '').slice(0, 90))}` +
      ` <span class="mini">${escapeHtml(r.source || '')} · находок ${r.findings.length}` +
      ` · ${escapeHtml(r.mode || '')}</span>`;
    det.appendChild(sum);
    r.findings.forEach((f) => {
      const row = el('div', 'an-find-row');
      row.innerHTML = `<span class="asp">${escapeHtml(f.aspect || '—')}</span>` +
        `<span class="txt">${escapeHtml(f.finding || '')}` +
        (f.quote ? `<span class="q">«${escapeHtml(String(f.quote).slice(0, 300))}»</span>` : '') +
        '</span>';
      det.appendChild(row);
    });
    if (r.summary) det.appendChild(el('div', 'mini an-find-sum', r.summary));
    box.appendChild(det);
  });
  return box;
}

function run() {
  const q = query();
  if (!q) { toast('нужен запрос: по нему модель решает, есть ли в документе ответ'); return; }
  const keys = Array.from(state.docs ? state.docs.keys() : []);
  if (!keys.length) {
    toast('отбор пуст: сначала «Заполнить фильтр по запросу» или добавьте документы в дереве (◻)');
    return;
  }
  if (es) { es.close(); es = null; }
  const msg = pushBot();
  setWho(msg, `анализ · ${keys.length} документов`);
  const pending = stageLine(msg, 'готовлю документы из отбора…');
  const params = { q, docs: keys, parallel: state.anParallel || '' };
  const stream = new EventSource('/api/analysis/stream?' + qs(params));
  es = stream;

  stream.addEventListener('stage', (ev) => {
    const d = JSON.parse(ev.data);
    if (d.stage === 'screen') stageText(pending, 'читаю документы из отбора…');
    else if (d.stage === 'analysis') {
      stageText(pending, `анализирую ${d.docs} документов параллельно (${d.parallelism} сразу)…`);
    } else if (d.stage === 'synth') stageText(pending, 'свожу результаты в единый отчёт…');
  });

  stream.addEventListener('progress', (ev) => {
    const d = JSON.parse(ev.data);
    stageText(pending, `проанализировано ${d.i}/${d.n}: ${String(d.doc || '').slice(0, 60)}`);
  });

  stream.addEventListener('doc', (ev) => {
    const d = JSON.parse(ev.data);
    const s = d.stats || {};
    let box = msg.querySelector('.an-live');
    if (!box) { box = el('div', 'an-live'); msg.appendChild(box); }
    const row = el('div', 'an-live-row');
    const mark = d.relevant === false ? '✗' : (d.relevant ? '✓' : '·');
    row.innerHTML = `<span class="mk">${mark}</span>` +
      `<span class="ttl">${escapeHtml(String(d.title || d.doc_id || '').slice(0, 70))}</span>` +
      `<span class="mini">${escapeHtml(d.source || '')} · ${s.seconds ?? '—'} с · ` +
      `${nfmt(s.tokens_in || 0)}→${nfmt(s.tokens_out || 0)} ток. · ${money(s.cost_usd)}</span>`;
    box.appendChild(row);
    $('#thread').scrollTop = $('#thread').scrollHeight;
  });

  stream.addEventListener('answer', (ev) => {
    const d = JSON.parse(ev.data);
    if (pending.parentElement) pending.remove();
    // повторный ответ (реконнект EventSource, повторная отправка кадра) не должен
    // задваивать блоки: сначала убираем всё, что нарисовано прошлым ответом
    for (const sel of ['.view-answer', '.an-finds', 'table.an-stats', '.an-rejected', '.an-runbar']) {
      msg.querySelectorAll(sel).forEach((node) => node.remove());
    }
    const live = msg.querySelector('.an-live');
    if (live) live.remove();
    if (d.error) {
      msg.appendChild(errorBlock(String(d.error)));
    } else {
      if (d.report) {
        const rep = el('div', 'view-answer');
        rep.innerHTML = renderRich(d.report);
        msg.appendChild(rep);
      } else {
        // пустой экран вместо ответа — это и был баг: говорим прямо, что именно не так
        msg.appendChild(errorBlock(d.report_error
          || 'сводка не получена: ни один документ не признан релевантным'));
      }
      if (d.report_fallback) {
        msg.appendChild(el('div', 'mini an-warn', 'отчёт собран без модели: ' + d.report_fallback));
      }
      msg.appendChild(findingsBlock(d.results));
      msg.appendChild(statsTable(d.results));
      msg.appendChild(runBar(d, msg));
      if ((d.rejected || []).length) {
        const rej = el('div', 'an-rejected');
        rej.innerHTML = '<b>Рассмотрены и признаны нерелевантными</b>' +
          d.rejected.map((r) => `<div class="an-rej-row"><span class="mk">✗</span>` +
            `${escapeHtml(String(r.title || ''))} <span class="mini">${escapeHtml(r.source || '')} · ` +
            `${escapeHtml(String(r.reason || 'ответа нет'))}</span></div>`).join('');
        msg.appendChild(rej);
      }
    }
    const totals = d.totals || {};
    const results = d.results || [];
    const rel = results.filter((r) => r.relevant === true).length;
    setWho(msg, `анализ · релевантны ${rel} из ${results.length}` +
      (d.cached ? ` · из кэша ${d.cached}` : '') +
      ` · ${d.elapsed ?? 0} с · ${money(totals.cost_usd)} · ` +
      `токенов ${nfmt(totals.tokens_in || 0)}/${nfmt(totals.tokens_out || 0)}`);
    $('#thread').scrollTop = $('#thread').scrollHeight;
  });

  stream.onerror = () => {
    // штатное закрытие после done обрабатывает обработчик done; здесь — именно обрыв.
    // Закрываем поток: иначе EventSource сам переподключится и прогон пойдёт заново,
    // уже за деньги, а результат задвоится.
    if (es === stream) { stream.close(); es = null; }
  };

  stream.addEventListener('error', (ev) => {
    // сетевой обрыв приходит без data — его обрабатывает onerror ниже
    if (!ev.data) return;
    let message = 'поток анализа прервался';
    try { message = JSON.parse(ev.data).message || message; } catch (e) { /* не наш кадр */ }
    stream.close();
    es = null;
    if (pending.parentElement) pending.remove();
    msg.appendChild(errorBlock(message));
  });

  stream.addEventListener('done', () => {
    stream.close();
    es = null;
  });
}

export function initAnalysis() {
  const screenBtn = $('#anScreen');
  const runBtn = $('#anRun');
  if (!screenBtn || !runBtn) return;
  screenBtn.onclick = () => screen();
  runBtn.onclick = () => run();

  // «Анализ» активен, когда в отборе есть документы; подсказка об этом — в title
  const sync = () => {
    const n = state.docs ? state.docs.size : 0;
    runBtn.classList.toggle('on', n > 0);
    runBtn.title = n
      ? `Проанализировать ${n} документов из отбора: каждый целиком, параллельно, со сметой в конце`
      : 'Сначала заполните отбор: «Заполнить фильтр по запросу» или ◻ в дереве';
    // подбор документов — общая функция, а не часть «Анализа»: отбор ограничивает
    // и «Исследование», и обычный поиск, поэтому подсказка говорит об этом прямо
    screenBtn.title = 'Многоязычный поиск по каждому источнику с текущими фильтрами: ' +
      'заполнить отбор документов и показать смету. Работает в любом режиме — ' +
      'отбор ограничивает и «Исследование», и «Фрагменты»' +
      (n ? ` (сейчас в отборе: ${n}, галочка ниже решает, сохранять ли их)` : '');
  };
  document.addEventListener('kb:docs-changed', sync);
  document.addEventListener('kb:docs-pruned', sync);
  sync();
}
