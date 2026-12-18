// Левая панель: лента вопросов и выдачи. Два вида одного ответа —
// «Фрагменты» (без модели) и «Синтез» (с цитатами), переключаются без перезагрузки.
import {
  $, el, api, qs, state, sourceLabel, sourceShort, ruDate, nfmt, toast, errorBlock,
  skeleton, renderRich, escapeHtml, attachHistory, highlightHtml
} from './util.js';
import { reveal, openChunk } from './tree.js';

let lastMessage = null;      // DOM последнего ответа
let lastQuery = '';
let eventSource = null;
let qHistory = { remember: () => {} };   // история запросов поля ввода (↑/↓)

// ------------------------------------------------------------------ рендер

function hitCard(hit, index) {
  const card = el('div', 'hit');
  card.dataset.id = hit.id;
  // карточки должны принимать программный фокус: после поиска фокус ставится
  // на первый найденный фрагмент, и лента остаётся на нём, а не на конце выдачи
  card.tabIndex = -1;
  const head = el('div', 'hit-h');
  // имя документа — ссылка на первоисточник из книги-реестра (если он известен)
  const titleHtml = hit.url
    ? `<a class="hit-l" href="${escapeHtml(hit.url)}" target="_blank" rel="noopener">${escapeHtml(hit.title)}</a>`
    : escapeHtml(hit.title);
  head.innerHTML =
    `<span class="hit-n">${index + 1}</span>` +
    `<span class="hit-t" title="${escapeHtml(hit.label || hit.title)}">${titleHtml}</span>` +
    `<span class="tag">${escapeHtml(sourceShort(hit.source))}</span>` +
    (hit.same_doc ? '<span class="tag" title="этот документ уже был на странице выше">тот же документ</span>' : '') +
    `<span class="score">${hit.cos != null ? Number(hit.cos).toFixed(2) : ''}</span>`;
  card.appendChild(head);

  if (hit.section) {
    const sec = el('div', 'hit-sec');
    sec.innerHTML = '<b>Раздел:</b> ' + escapeHtml(hit.section);
    card.appendChild(sec);
  }
  // сниппет — начала чанка с окном вокруг первого совпадения; слова запроса подсвечены,
  // чтобы найденное место читалось без пролистывания всего фрагмента
  if (hit.snippet) {
    const snip = el('div', 'hit-snip');
    snip.innerHTML = highlightHtml(hit.snippet, lastQuery);
    snip.dataset.snip = hit.snippet;
    card.appendChild(snip);
  }

  // участники чата: кто и сколько сообщений внутри фрагмента
  if (hit.speakers && hit.speakers.length) {
    const spk = el('div', 'hit-spk');
    spk.innerHTML = 'участники: ' + hit.speakers.slice(0, 4)
      .map((s) => `<b>${escapeHtml(s.name)}</b> ${s.msgs}`).join(' · ');
    card.appendChild(spk);
  } else if (hit.attachments && hit.attachments.length) {
    const att = el('div', 'hit-spk');
    att.innerHTML = `вложений: <b>${hit.attachments.length}</b> — ` +
      escapeHtml(hit.attachments.slice(0, 2).map((a) => a.name || a).join(', '));
    card.appendChild(att);
  }

  // «шире» прикрепляет к карточке соседние фрагменты документа: «часть 1» к показанной «части 2»
  addNeighbours(card, hit.neighbours);

  const acts = el('div', 'hit-a');
  const treeBtn = el('button', null, 'В дереве');
  treeBtn.onclick = () => reveal(hit);
  acts.appendChild(treeBtn);
  if (hit.url) {
    const a = document.createElement('a');
    a.className = 'btn tiny';
    a.href = hit.url;
    a.target = '_blank';
    a.rel = 'noopener';
    a.textContent = 'Источник ↗';
    acts.appendChild(a);
  }
  const meta = [hit.fr ? 'ФР ' + hit.fr : '', hit.date ? ruDate(hit.date) : ''].filter(Boolean).join(' · ');
  if (meta) acts.appendChild(el('span', 'hit-note', meta));
  card.appendChild(acts);
  return card;
}

// ------------------------------------------------- лента: «искать далее» и «шире»
// Обе кнопки продолжают ОДНУ И ТУ ЖЕ выдачу: сервер ранжирует список с фиксированной
// глубиной и отдаёт срез, поэтому страницы стыкуются и голова не переставляется.

function addNeighbours(card, list) {
  if (!card || !list || !list.length || card.querySelector('.hit-nb')) return;
  const nb = el('div', 'hit-spk hit-nb');
  nb.innerHTML = 'рядом в документе: ' + list
    .map((x) => `<a href="#" data-id="${x.id}">${
      escapeHtml(String(x.label || x.id).slice(0, 70))}</a>`)
    .join(' · ');
  nb.querySelectorAll('a').forEach((a) => {
    a.onclick = (e) => { e.preventDefault(); openChunk(+a.dataset.id); };
  });
  card.appendChild(nb);
}

function feedQuery(params, offset, wider) {
  return qs({ ...params, offset: offset || 0, wider: wider ? 1 : '' });
}

function feedFooter(box, data) {
  const foot = el('div', 'hit-a feed-foot');
  const shown = (data.hits || []).length;
  const total = data.total != null ? data.total : shown;
  const done = data.done != null ? data.done : (data.offset || 0) + shown;
  foot.appendChild(el('span', 'hit-note', `показано ${done} из ${total} прошедших порог`));
  if (done < total) {
    const more = el('button', null, `Искать далее (ещё ${total - done})`);
    more.onclick = () => feedMore(box, !!(box._feed && box._feed.wider));
    foot.appendChild(more);
  }
  const wide = el('button', null, 'Шире: порог 0.35 + рядом лежащие фрагменты');
  wide.onclick = () => feedMore(box, true);
  foot.appendChild(wide);
  return foot;
}

async function feedMore(box, wider) {
  const feed = box._feed;
  if (!feed || !feed.params || feed.busy) return;
  feed.busy = true;
  const old = box.querySelector('.feed-foot');
  if (old) old.remove();
  const wait = el('div', 'hit-note', wider ? 'ищу шире…' : 'догружаю…');
  box.appendChild(wait);
  try {
    const offset = wider ? 0 : feed.offset;
    const data = await api('/api/search?' + feedQuery(feed.params, offset, wider));
    const list = box.querySelector('.hits');
    const fresh = (data.hits || []).filter((h) => !feed.ids.includes(h.id));
    let n = feed.ids.length;
    fresh.forEach((hit) => list.appendChild(hitCard(hit, n++)));
    // «шире» дорисовывает соседей и к УЖЕ показанным карточкам: их id повторяются,
    // тел фрагментов сервер не меняет, добавляются только ссылки «рядом в документе»
    if (wider) {
      (data.hits || []).forEach((hit) => {
        addNeighbours(list.querySelector(`.hit[data-id="${hit.id}"]`), hit.neighbours);
      });
    }
    feed.ids = feed.ids.concat(fresh.map((h) => h.id));
    feed.offset = data.next_offset != null ? data.next_offset : offset + fresh.length;
    feed.wider = !!wider;
    wait.remove();
    if (!fresh.length) {
      const nbTotal = wider
        ? (data.hits || []).reduce((s, h) => s + (h.neighbours || []).length, 0) : 0;
      box.appendChild(el('div', 'hit-note', wider
        ? (nbTotal ? `добавлены ссылки на соседние фрагменты: ${nbTotal}`
                   : 'шире ничего нового не добавило')
        : 'новых фрагментов нет'));
    }
    box.appendChild(feedFooter(box, { ...data, offset: offset, done: feed.ids.length,
      hits: fresh, total: data.total }));
    if (fullMode) applyFullMode(true);
  } catch (e) {
    wait.textContent = 'ошибка: ' + (e.message || e);
  } finally {
    feed.busy = false;
  }
}

// --------------------------------------------- возврат ленты к первому фрагменту
// После ответа прокручиваем ленту к НАЧАЛУ выдачи и ставим фокус на первый найденный
// фрагмент. Раньше scrollTop = scrollHeight показывал конец выдачи, и первый результат
// каждый раз приходилось искать прокруткой назад.
function focusFirstHit(box) {
  if (!box) return;
  const thread = $('#thread');
  const card = box.querySelector('.hit');
  if (card) {
    card.tabIndex = -1;
    card.focus({ preventScroll: true });
  }
  if (thread) {
    const top = box.getBoundingClientRect().top - thread.getBoundingClientRect().top + thread.scrollTop;
    thread.scrollTop = Math.max(0, top - 6);
  }
}

function fragsBlock(data) {
  const box = el('div', 'view-frags bubble');
  if (!data.hits || !data.hits.length) {
    box.appendChild(el('div', 'empty-s', 'Ничего не найдено. Попробуйте другой код или формулировку, ' +
      'снять фильтры источников или расширить период.'));
    return box;
  }
  const list = el('div', 'hits');
  data.hits.forEach((hit, i) => list.appendChild(hitCard(hit, i)));
  box.appendChild(list);

  const metrics = el('div', 'metrics');
  const parts = [
    `<span><b>${data.hits.length}</b> фрагм.</span>`,
    `<span><b>${data.ms != null ? (data.ms / 1000).toFixed(1) : '—'} с</b>${data.cached ? ' · кэш' : ''}</span>`,
    '<span>BM25 + вектор</span>'
  ];
  const bySource = {};
  data.hits.forEach((hit) => { bySource[hit.source] = (bySource[hit.source] || 0) + 1; });
  parts.push('<span>' + Object.entries(bySource)
    .map(([k, v]) => `${escapeHtml(sourceLabel(k))} ${v}`).join(' · ') + '</span>');
  if (data.from || data.to) {
    parts.push('<span>период: ' + [data.from ? ruDate(data.from) : '…',
      data.to ? ruDate(data.to) : 'сегодня'].join(' — ') + '</span>');
  }
  metrics.innerHTML = parts.join('');
  box.appendChild(metrics);

  // лента: кнопки «искать далее / шире» — только там, где сервер вернул глубину выдачи
  if (data.total != null) {
    const shown = (data.hits || []).length;
    // offset — это НАЧАЛО следующей страницы, а не текущей: на нём стоит кнопка «дальше»
    box._feed = { params: data._params || null,
                  offset: data.next_offset != null ? data.next_offset : (data.offset || 0) + shown,
                  ids: (data.hits || []).map((h) => h.id), wider: !!data.wider };
    if (box._feed.params) box.appendChild(feedFooter(box, data));
  }
  return box;
}

// [S1] в тексте ответа — ссылка на первоисточник, если адрес известен.
// renderRich размечает метки как .cite[data-src=N] без адреса: сам адрес знает
// сервер (блок источников), в тексте цитаты его нет. Работает и для «Синтеза»,
// и для «Исследования» — разметку делает один и тот же answerBlock.
//
// Ссылка ставится ВСЕГДА, даже когда внешнего адреса у источника нет (чаты
// Telegram: meta.url пуст у всех фрагментов). Тогда цитата ведёт внутрь базы —
// openChunk(ids[0]) открывает панель фрагмента. Иначе получалось, что половина
// цитат в ответе — просто текст в квадратных скобках, и проверить их нечем.
function citationHref(s) {
  if (!s) return null;
  const ids = (s.ids || []).filter((x) => x != null && x !== '');
  if (s.url) return { href: s.url, external: true, chunk: '' };
  if (ids.length) return { href: '#' + ids[0], external: false, chunk: String(ids[0]) };
  return null;
}

function linkCitations(root, sources) {
  const byN = {};
  (sources || []).forEach((s) => { if (s) byN[Number(s.n)] = s; });
  root.querySelectorAll('.cite[data-src]').forEach((node) => {
    if (node.tagName === 'A') return;           // модель уже дала [S1](адрес)
    const s = byN[Number(node.dataset.src)];
    const target = citationHref(s);
    if (!target) return;
    const a = document.createElement('a');
    a.className = 'cite';
    a.dataset.src = node.dataset.src;
    a.href = target.href;
    a.textContent = node.textContent;
    if (target.external) {
      a.target = '_blank';
      a.rel = 'noopener';
      a.title = 'Открыть источник S' + node.dataset.src;
    } else {
      a.dataset.chunk = target.chunk;
      a.title = 'Открыть фрагмент ' + target.chunk + ' в базе (S' + node.dataset.src + ')';
      a.onclick = (e) => { e.preventDefault(); openChunk(Number(target.chunk)); };
    }
    node.replaceWith(a);
  });
}

function answerBlock(data) {
  const box = el('div', 'view-answer bubble');
  const text = el('div');
  text.innerHTML = renderRich(data.answer || '');
  linkCitations(text, data.sources);
  box.appendChild(text);

  if (data.sources && data.sources.length) {
    const srcs = el('div', 'sources');
    data.sources.forEach((s) => {
      const row = el('div', 'src');
      const meta = [
        s.chtz ? s.chtz : sourceLabel(s.source),
        s.fr ? 'ФР ' + s.fr : '',
        s.page ? 'стр. ' + s.page : ''
      ].filter(Boolean).join(' · ');
      const ids = (s.ids || []).filter((x) => x != null && x !== '');
      const inner = citationHref(s);           // url источника либо первый фрагмент в базе
      const jumpAttr = (!s.url && inner)
        ? ` href="#${escapeHtml(inner.chunk)}" data-chunk="${escapeHtml(inner.chunk)}"`
          + ` title="Открыть фрагмент ${escapeHtml(inner.chunk)} в базе (S${s.n})"`
        : '';
      const kCls = (!s.url && inner) ? 'k cite-in' : 'k';
      const tCls = (!s.url && inner) ? 't cite-in' : 't';
      row.innerHTML = (s.url
          ? `<a class="k" href="${escapeHtml(s.url)}" target="_blank" rel="noopener" title="Открыть источник S${s.n}">S${s.n}</a>`
          : (jumpAttr ? `<a class="${kCls}"${jumpAttr}>S${s.n}</a>` : `<span class="k">S${s.n}</span>`)) + '<span>' +
        (s.url
          ? `<a class="t" href="${escapeHtml(s.url)}" target="_blank" rel="noopener">${escapeHtml(s.title || s.label)}</a>`
          : (jumpAttr ? `<a class="${tCls}"${jumpAttr}>${escapeHtml(s.title || s.label)}</a>`
                      : `<span class="t">${escapeHtml(s.title || s.label)}</span>`)) +
        (meta ? ' · ' + escapeHtml(meta) : '') +
        '</span>';
      // клик по плашке/названию источника без внешнего адреса открывает фрагмент
      row.querySelectorAll('a.cite-in').forEach((a) => {
        a.onclick = (e) => { e.preventDefault(); openChunk(Number(a.dataset.chunk)); };
      });
      if (s.url) {
        const a = document.createElement('a');
        a.className = 'u';
        a.href = s.url;
        a.target = '_blank';
        a.rel = 'noopener';
        a.textContent = '↗';
        row.appendChild(a);
      }
      // переход внутрь базы: внешней ссылки у источника может не быть вовсе
      // (у чатов Telegram url пустой, у писем бывает закрытый ящик), а посмотреть
      // сам фрагмент нужно — id приходят с сервера в `ids` (см. service._groups_payload).
      // Без этого в режиме «Синтез» лента фрагментов скрыта и внутрь базы попасть нечем.
      if (ids.length) {
        const jumps = el('span', 'src-jump');
        ids.slice(0, 4).forEach((id) => {
          const btn = el('button', 'btn tiny', 'фрагмент ' + id);
          btn.title = 'Открыть фрагмент ' + id + ' в панели фрагмента';
          btn.onclick = () => openChunk(Number(id));
          jumps.appendChild(btn);
        });
        if (ids.length > 4) jumps.appendChild(el('span', 'hit-note', '+' + (ids.length - 4)));
        row.appendChild(jumps);
      }
      srcs.appendChild(row);
    });
    box.appendChild(srcs);
  }

  const metrics = el('div', 'metrics');
  const usage = data.usage || {};
  const bits = [];
  if (usage.prompt_tokens != null) {
    const cached = (usage.prompt_tokens_details || {}).cached_tokens;
    bits.push(`<span><b>${nfmt(usage.prompt_tokens)}</b> in${cached ? ` (кэш ${nfmt(cached)})` : ''}</span>`);
  }
  if (usage.completion_tokens != null) bits.push(`<span><b>${nfmt(usage.completion_tokens)}</b> out</span>`);
  if (data.elapsed != null) bits.push(`<span><b>${Number(data.elapsed).toFixed(1)} с</b></span>`);
  if (data.ms != null) bits.push(`<span>всего <b>${(data.ms / 1000).toFixed(1)} с</b></span>`);
  if (data.cached) bits.push('<span>кэш</span>');
  // настройки синтеза, с которыми получен этот ответ: после смены языка в панели
  // старый ответ остаётся на прежнем языке, и это должно быть видно
  if (data.lang) {
    const l = (state.synthLangs || []).find((x) => x.code === data.lang);
    bits.push(`<span>язык: <b>${escapeHtml(l ? l.label : data.lang)}</b></span>`);
  }
  if (data.translate_citations) bits.push('<span>цитаты с переводом</span>');
  if (bits.length) {
    metrics.innerHTML = bits.join('');
    box.appendChild(metrics);
  }
  return box;
}

// --------------------------------------------------- исследование: план и покрытие
// Режим «Исследование»: план (аспекты) показывается ВСЕГДА — иначе ответ выглядит
// обычным, только длиннее, и непонятно, почему часть темы не раскрыта.
function planBlock(plan) {
  const subs = (plan && plan.subqueries) || [];
  const box = el('div', 'view-plan bubble');
  const head = el('div', 'plan-h');
  head.innerHTML = `<b>План исследования</b> · аспектов: ${subs.length}` +
    (plan && plan.ai ? ' · <span class="plan-ai">ИИ-поиск</span>' : '') +
    (plan && plan.shape ? ' · ' + escapeHtml(plan.shape) : '');
  box.appendChild(head);
  subs.forEach((s, i) => {
    const row = el('div', 'plan-i');
    row.innerHTML = `<span class="plan-n">${i + 1}</span>` +
      `<span class="plan-a">${escapeHtml(s.aspect || 'аспект')}</span>` +
      `<span class="plan-q">«${escapeHtml(s.q || '')}»</span>`;
    box.appendChild(row);
  });
  if (plan && plan.reason) box.appendChild(el('div', 'hit-note', plan.reason));
  return box;
}

function coverageBlock(data) {
  const list = (data && data.coverage) || [];
  if (!list.length) return null;
  const ok = data.aspects_ok != null
    ? data.aspects_ok : list.filter((c) => c.state === 'ok').length;
  const box = el('div', 'view-cov bubble');
  const head = el('div', 'cov-h');
  head.innerHTML = `<b>Покрытие</b> · ${ok} из ${list.length} аспектов` +
    (ok < list.length ? ' · <span class="cov-warn">часть темы материалами не закрыта</span>' : '');
  box.appendChild(head);
  list.forEach((c) => {
    const mark = c.state === 'ok' ? `есть, фрагм. ${c.found}`
      : (c.state === 'skipped' ? 'не искалось (лимит времени)' : 'нет материалов');
    const row = el('div', 'cov-row ' + (c.state || ''));
    row.innerHTML = `<span class="cov-a">${escapeHtml(c.aspect || 'аспект')}</span>` +
      `<span class="cov-m">${escapeHtml(mark)}</span>`;
    if (c.queries && c.queries.length) row.title = c.queries.join(' · ');
    box.appendChild(row);
  });
  return box;
}

// ------------------------------------------------------------------ сообщения

export function pushUser(text) {
  const thread = $('#thread');
  const msg = el('div', 'msg user');
  msg.appendChild(el('span', 'who', 'Вопрос · ' + new Date().toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' })));
  msg.appendChild(el('div', 'bubble', text));
  thread.appendChild(msg);
  thread.scrollTop = thread.scrollHeight;
}

export function pushBot() {
  const thread = $('#thread');
  const msg = el('div', 'msg bot');
  msg.appendChild(el('span', 'who', 'Поиск'));
  thread.appendChild(msg);
  thread.scrollTop = thread.scrollHeight;
  lastMessage = msg;
  return msg;
}

export function setWho(msg, text) {
  const who = msg.querySelector('.who');
  if (who) who.textContent = text;
}

// Как база поняла запрос: режим «определение» и перевод (кросс-язык). Показываем это
// рядом с числом фрагментов — иначе непонятно, почему выдача изменилась после
// переформулировки вопроса.
function planNote(plan) {
  if (!plan) return '';
  const bits = [];
  if (plan.intent === 'definition' && plan.term) bits.push('определение: «' + plan.term + '»');
  if (plan.translated && plan.alt_query) bits.push('перевод: «' + plan.alt_query + '»');
  return bits.length ? ' · ' + bits.join(' · ') : '';
}

export function stageLine(msg, label) {
  const wrap = el('div', 'bubble');
  const line = el('div', 'stage');
  line.innerHTML = '<span class="spin"></span><span>' + escapeHtml(label) + '</span>';
  wrap.appendChild(line);
  msg.appendChild(wrap);
  return wrap;
}

// ------------------------------------------------------------------ запросы

// авторов можно указать несколько через запятую: «Игорь Борискин, Мария Михайлова»
function splitAuthorList(value) {
  return (value || '').split(',').map((s) => s.trim()).filter(Boolean);
}

export function currentParams(query, k) {
  // все корпуса — это отсутствие фильтра: с явным списком всех source гибридный поиск
  // уходит в «почтовый» режим и перестаёт опираться на коды ЧТЗ/ФР
  const all = state.sources.length > 0 && state.selected.size >= state.sources.length;
  const sources = all ? null : (state.selected.size ? Array.from(state.selected) : ['__none__']);
  return {
    q: query,
    k: k,
    source: sources,
    project: state.project,
    from: state.from,
    to: state.to,
    author: splitAuthorList(state.author),
    role: state.authorRole || '',
    att: state.onlyAtt ? 1 : '',
    // «ИИ-поиск»: флаг действует в режиме «Исследование» — план строит модель,
    // аспекты определяются по смыслу вопроса. В прочих режимах сервер его игнорирует.
    ai: state.aiSearch ? 1 : '',
    // язык синтеза и перевод цитат: 0 — явное «выключено», пусто — значение профиля
    lang: state.lang || '',
    tq: state.translateQuotes ? 1 : 0,
    chat: state.chat,
    section: state.section,
    // единый фильтр подчинённых (чаты, разделы, реестры) — несколько значений
    // и только те, чей источник сейчас выбран: снятый источник не должен оставлять
    // висящий фильтр, обнуляющий выдачу
    under: Array.from(state.under || []).filter((k) => {
      const pre = String(k).split(':')[0];
      const src = (pre === 'section' || pre === 'doc' || pre === 'file') ? 'confluence' : pre;
      if (!sources) return true;
      return sources.some((s) => String(s) === src ||
        (src === 'confluence' && String(s).startsWith('confluence')));
    }),
    // отбор по конкретным документам: «источник\x1fключ» из дерева панели.
    // Пусто — искать по всему выбранному корпусу, как раньше.
    docs: Array.from(state.docs ? state.docs.keys() : [])
  };
}

async function searchOnly(query, msg) {
  const pending = stageLine(msg, 'ищу по базе…');
  try {
    const params = currentParams(query, state.k);
    const data = await api('/api/search?' + qs(params));
    pending.remove();
    data._params = params;      // лента: те же фильтры для «искать далее» и «шире»
    data.from = state.from;
    data.to = state.to;
    setWho(msg, `${data.hits.length} фрагм. · ${(data.ms / 1000).toFixed(2)} с${data.cached ? ' · из кэша' : ''}` +
      (data.degraded ? ' · только лексика: нет векторов' : '') + planNote(data.plan));
    msg.appendChild(fragsBlock(data));
    // режим «целиком» применяем ПОСЛЕ вставки в DOM: раньше вызов шёл из fragsBlock,
    // когда блока ещё не было в документе, и новые ответы приходили обрезанными
    if (fullMode) applyFullMode(true);
    if (!state.last) state.last = {};
    state.last.hits = data.hits;
    state.last.query = query;
    focusFirstHit(msg.querySelector('.view-frags'));
  } catch (e) {
    pending.remove();
    setWho(msg, 'ошибка поиска');
    msg.appendChild(errorBlock(String(e.message || e)));
  }
}

function askStream(query, msg, stageText) {
  if (eventSource) { eventSource.close(); eventSource = null; }
  const pending = stageLine(msg, stageText || 'ищу по базе…');
  const url = '/api/ask/stream?' + qs(currentParams(query, state.k));
  const es = new EventSource(url);
  eventSource = es;
  let hitsBox = null;

  es.addEventListener('stage', (ev) => {
    const d = JSON.parse(ev.data);
    if (d.stage === 'search') {
      pending.querySelector('.stage span:last-child').textContent = 'ищу по базе…';
    } else if (d.stage === 'synth') {
      pending.querySelector('.stage span:last-child').textContent =
        `нашёл ${d.found} фрагм., синтезирую ответ…`;
    }
  });

  es.addEventListener('hits', (ev) => {
    const d = JSON.parse(ev.data);
    if (pending.parentElement) pending.remove();
    setWho(msg, `${d.hits.length} фрагм. · ${(d.ms / 1000).toFixed(2)} с · синтез` +
      (d.degraded ? ' · только лексика: нет векторов' : '') + planNote(d.plan));
    d.from = state.from;
    d.to = state.to;
    // при переключении «Фрагменты → Синтез» выдача уже на экране: второй такой же
    // список под ней не нужен — берём существующий блок и только обновляем данные
    const existing = msg.querySelector('.view-frags');
    hitsBox = existing || fragsBlock(d);
    if (!existing) {
      msg.appendChild(hitsBox);
      focusFirstHit(hitsBox);
    }
    if (!state.last) state.last = {};
    state.last.hits = d.hits;
    state.last.query = query;
  });

  es.addEventListener('answer', (ev) => {
    const d = JSON.parse(ev.data);
    msg.appendChild(answerBlock(d));
    if (!state.last) state.last = {};
    state.last.ask = d;
    setWho(msg, `ответ · ${d.found ? 'по ' + (d.sources ? d.sources.length : 0) + ' источникам' : 'нет данных'} · ` +
      `${(d.elapsed != null ? Number(d.elapsed).toFixed(1) : '—')} с`);
    // синтез дописывается ПОД выдачей: показываем его начало, а не конец ответа
    focusFirstHit(msg.querySelector('.view-answer'));
  });

  es.addEventListener('error', (ev) => {
    // Сетевой обрыв тоже приходит событием 'error', но без data: его разбирает onerror
    // ниже. Раньше этот обработчик ловил его первым и показывал «поток прервался»,
    // скрывая настоящую причину (и серверное сообщение, если оно было).
    if (!ev.data) return;
    let message = 'поток прервался';
    try { message = JSON.parse(ev.data).message || message; } catch (e) { /* не наш кадр */ }
    es.close();
    eventSource = null;
    if (pending.parentElement) pending.remove();
    msg.appendChild(errorBlock(message));
  });

  es.addEventListener('done', () => {
    es.close();
    eventSource = null;
  });

  es.onerror = () => {
    if (es.readyState === EventSource.CLOSED) return;
    es.close();
    eventSource = null;
    if (pending.parentElement) pending.remove();
    if (!msg.querySelector('.view-answer')) {
      msg.appendChild(errorBlock('соединение с сервером прервалось — запустите вопрос заново. ' +
        'Если повторяется: откройте окно «База знаний — веб-панель», там причина ' +
        'последней ошибки (трейс python).'));
    }
  };
}

// ------------------------------------------------------------- режим «исследование»
// Тот же SSE, но кадров больше: plan → progress × N → hits → answer. План
// показывается всегда (решение пользователя), покрытие — и до ответа, и после:
// если материалов нет по части аспектов, это должно быть видно, а не выясняться
// из текста модели.
function researchStream(query, msg) {
  if (eventSource) { eventSource.close(); eventSource = null; }
  const ai = !!state.aiSearch;
  const pending = stageLine(msg, ai ? 'ИИ разбирает запрос на аспекты…'
                                    : 'разбираю вопрос на аспекты…');
  const url = '/api/research/stream?' + qs(currentParams(query, state.k));
  const es = new EventSource(url);
  eventSource = es;
  let planShown = false;

  const line = () => pending.querySelector('.stage span:last-child');

  es.addEventListener('stage', (ev) => {
    const d = JSON.parse(ev.data);
    if (!pending.parentElement) return;
    if (d.stage === 'plan') {
      line().textContent = ai ? 'ИИ определяет аспекты по смыслу…'
                              : 'разбираю вопрос на аспекты…';
    }
    else if (d.stage === 'search') line().textContent = 'ищу по аспектам…';
    else if (d.stage === 'synth') {
      line().textContent = `нашёл ${d.found} фрагм., синтезирую ответ по разделам…`;
    }
  });

  es.addEventListener('plan', (ev) => {
    const d = JSON.parse(ev.data);
    const box = planBlock(d);
    const old = msg.querySelector('.view-plan');
    if (old) old.replaceWith(box);
    else msg.appendChild(box);
    planShown = true;
  });

  es.addEventListener('progress', (ev) => {
    const d = JSON.parse(ev.data);
    if (!pending.parentElement) return;
    line().textContent = `ищу ${d.i}/${d.n}: «${d.q}»` + (d.refine ? ' · уточнение' : '');
  });

  es.addEventListener('hits', (ev) => {
    const d = JSON.parse(ev.data);
    if (pending.parentElement) pending.remove();
    if (!d.hits || !d.hits.length) {
      setWho(msg, 'исследование · ничего не найдено');
      return;
    }
    setWho(msg, `${d.hits.length} фрагм. · исследование${planShown ? '' : ''}`);
    if (!msg.querySelector('.view-frags')) {
      d.from = state.from;
      d.to = state.to;
      const box = fragsBlock(d);
      msg.appendChild(box);
      if (fullMode) applyFullMode(true);
      focusFirstHit(box);
      if (!state.last) state.last = {};
      state.last.hits = d.hits;
      state.last.query = query;
    }
    const cov = coverageBlock(d);
    if (cov) {
      const old = msg.querySelector('.view-cov');
      if (old) old.replaceWith(cov);
      else msg.appendChild(cov);
    }
  });

  es.addEventListener('answer', (ev) => {
    const d = JSON.parse(ev.data);
    if (pending.parentElement) pending.remove();
    msg.appendChild(answerBlock(d));
    const cov = coverageBlock(d);
    if (cov) {
      const old = msg.querySelector('.view-cov');
      if (old) old.replaceWith(cov);
      else msg.appendChild(cov);
    }
    if (!state.last) state.last = {};
    state.last.ask = d;
    state.last.research = d;
    const cov_note = d.aspects_total
      ? ` · аспектов ${d.aspects_ok} из ${d.aspects_total}` : '';
    setWho(msg, `исследование · ${d.found ? 'ответ по ' + (d.sources ? d.sources.length : 0) + ' источникам' : 'нет данных'}` +
      cov_note + ` · ${(d.elapsed != null ? Number(d.elapsed).toFixed(1) : '—')} с` +
      (d.partial ? ' · часть аспектов без материалов' : ''));
    focusFirstHit(msg.querySelector('.view-answer'));
  });

  es.addEventListener('error', (ev) => {
    // сетевой обрыв приходит без data — его разбирает onerror ниже
    if (!ev.data) return;
    let message = 'поток прервался';
    try { message = JSON.parse(ev.data).message || message; } catch (e) { /* не наш кадр */ }
    es.close();
    eventSource = null;
    if (pending.parentElement) pending.remove();
    msg.appendChild(errorBlock(message));
  });

  es.addEventListener('done', () => {
    es.close();
    eventSource = null;
  });

  es.onerror = () => {
    if (es.readyState === EventSource.CLOSED) return;
    es.close();
    eventSource = null;
    if (pending.parentElement) pending.remove();
    if (!msg.querySelector('.view-answer')) {
      msg.appendChild(errorBlock('соединение с сервером прервалось — запустите исследование ' +
        'заново. Если повторяется: откройте окно «База знаний — веб-панель», там причина ' +
        'последней ошибки (трейс python).'));
    }
  };
}

// ------------------------------------------------------- карточка требования (/fr)
// `/fr <код>` даёт тот же ответ, что бот и TUI: реестр ФР мастер-файла, наличие ЧТЗ
// со ссылкой на первоисточник и обсуждения кода в чатах/почте/встречах. Раньше ввод
// уходил синтезом модели, хотя подсказка в композере обещала карточку требования.
// Ключ поиска понимает и латиницу, и кириллицу: /fr и /ФР — одно и то же.
// В JS \b не работает с кириллицей (она не входит в \w), поэтому границу слова
// задаём явно — пробелом или концом строки, иначе «/ФР СЕБ18» не распознаётся.
const FR_RE = /^\/(?:fr|фр)(?:\s+|$)(.*)$/i;

function frLink(text, url) {
  if (!url) return document.createTextNode(text);
  const a = document.createElement('a');
  a.className = 'u';
  a.href = url;
  a.target = '_blank';
  a.rel = 'noopener';
  a.textContent = text;
  return a;
}

function frBlock(data) {
  const box = el('div', 'view-fr bubble');
  if (!data.found) {
    box.appendChild(el('div', 'empty-s', data.error ||
      `по коду ${data.code || ''} ни реестра ФР, ни ЧТЗ не нашлось`));
    return box;
  }
  const m = data.master || {};
  const head = el('div', 'fr-head');
  const pairs = [m.ft ? 'ФТ ' + m.ft : '', m.fr ? 'ФР ' + m.fr : ''].filter(Boolean);
  head.innerHTML = `<b>${escapeHtml(data.code)}</b>` +
    (pairs.length ? ' · ' + escapeHtml(pairs.join(' · ')) : '');
  box.appendChild(head);

  const bits = [m.name, m.cls, m.object].filter(Boolean);
  if (bits.length) box.appendChild(el('div', 'fr-meta', bits.join(' · ')));

  // ЧТЗ по коду не заведено — показываем саму формулировку и комментарий с учётом
  // замечаний ТА (как в /fr бота): иначе карточка отвечает «ЧТЗ не заведено» и не даёт
  // понять, о каком требовании речь. У части записей «Первоначальное описание» пусто —
  // тогда берём «Концепцию реализации», иначе карточка состояла бы из одного названия.
  if (m && /^не реализован/.test(data.verdict || '')) {
    const desc = m.formulation || m.concept;
    if (desc) {
      const row = el('div', 'fr-desc');
      row.innerHTML = `<span class="k">${m.formulation ? 'Формулировка ФР' : 'Описание ФР (концепция реализации)'}:</span> ` +
        escapeHtml(desc);
      box.appendChild(row);
    }
    if (m.ta_comment) {
      const row = el('div', 'fr-desc');
      row.innerHTML = '<span class="k">Комментарий с учётом замечаний ТА:</span> ' +
        escapeHtml(m.ta_comment);
      box.appendChild(row);
    }
  }

  const verdict = el('div', 'fr-verdict');
  verdict.appendChild(document.createTextNode('ЧТЗ: '));
  verdict.appendChild(frLink(data.verdict || '—', data.url));
  box.appendChild(verdict);

  // переходы внутрь базы: запись реестра ФР из мастер-файла, текст ЧТЗ, сводная карточка
  // доработки. Раньше переход был только у состава доработки, хотя остальные слои тоже
  // лежат в индексе фрагментами
  const jumps = [
    [data.master_id, 'Мастер-файл'],
    [data.chtz_chunk_id, 'Текст ЧТЗ'],
    [data.card_id, 'Состав доработки']
  ].filter(([id]) => id);
  if (jumps.length) {
    const row = el('div', 'fr-jump');
    jumps.forEach(([id, label]) => {
      const btn = el('button', 'btn tiny', label + ' → фрагмент ' + id);
      btn.onclick = () => openChunk(Number(id));
      row.appendChild(btn);
    });
    box.appendChild(row);
  }
  if ((data.mentions || []).length) {
    const row = el('div', 'fr-meta');
    row.appendChild(document.createTextNode('Упоминается в ЧТЗ: '));
    data.mentions.forEach((x, i) => {
      if (i) row.appendChild(document.createTextNode(' · '));
      row.appendChild(frLink(x.code, x.url));
    });
    box.appendChild(row);
  }
  if (m.doc_title) {
    box.appendChild(el('div', 'fr-meta',
      'Мастер-файл: ' + (data.master_file || '') + ' → ' + m.doc_title));
  }
  const disc = data.discussions || [];
  if (disc.length) {
    box.appendChild(el('div', 'fr-sec', 'Обсуждения'));
    disc.forEach((d) => {
      const row = el('div', 'fr-disc');
      const who = [d.date, d.origin, d.author].filter(Boolean).join(' · ');
      row.innerHTML = `<span class="k">${escapeHtml(who)}</span> «` +
        escapeHtml(String(d.snippet || '').slice(0, 240)) + '»';
      if (d.url) row.appendChild(frLink(' ↗', d.url));
      box.appendChild(row);
    });
  } else {
    box.appendChild(el('div', 'fr-meta', 'Обсуждений по коду не найдено'));
  }
  return box;
}

async function frCard(code, msg) {
  const key = (code || '').trim().split(/\s+/)[0];
  if (!key) {
    setWho(msg, 'карточка требования');
    msg.appendChild(el('div', 'bubble',
      'Укажите код: /fr ПРД43 или /ФР ТПП03 — покажу ФТ/ФР, наличие ЧТЗ и обсуждения.'));
    return;
  }
  const pending = stageLine(msg, 'собираю карточку требования…');
  try {
    const data = await api('/api/fr/' + encodeURIComponent(key));
    pending.remove();
    setWho(msg, `карточка ${data.code || key}`);
    msg.appendChild(frBlock(data));
    $('#thread').scrollTop = $('#thread').scrollHeight;
  } catch (e) {
    pending.remove();
    setWho(msg, 'ошибка карточки');
    msg.appendChild(errorBlock(String(e.message || e)));
  }
}

export function send() {
  const ta = $('#q');
  const text = ta.value.trim();
  if (!text) return;
  // карточка требования не зависит от фильтров корпусов: команду разбираем до проверки выбора
  const frMatch = text.match(FR_RE);
  if (frMatch) {
    $('#empty')?.remove();
    pushUser(text);
    qHistory.remember(text);
    lastQuery = text;
    ta.value = '';
    ta.style.height = '32px';
    const msg = pushBot();
    setWho(msg, 'карточка требования');
    frCard(frMatch[1] || '', msg);
    return;
  }
  if (!state.selected.size) { toast('Не выбран ни один источник: нажмите «ВСЁ» или включите корпус'); return; }
  $('#empty')?.remove();
  pushUser(text);
  qHistory.remember(text);
  const msg = pushBot();
  lastQuery = text;
  state.highlight = text;      // карточка фрагмента подсвечивает те же слова, что и выдача
  ta.value = '';
  ta.style.height = '32px';
  if (state.mode === 'research') researchStream(text, msg);
  else if (state.mode === 'ask') askStream(text, msg);
  else searchOnly(text, msg);
}

// переключение режима: показываем то, что уже есть; синтез досчитываем по требованию
const MODES = {
  frags: {
    hint: 'BM25 + bge-m3, без модели',
    composer: 'модель не вызывается',
    placeholder: 'Найти фрагменты по базе: код ФР, объект, формулировка…'
  },
  ask: {
    hint: 'синтез ответа моделью, цитаты обязательны',
    composer: 'вызов модели, цитаты',
    placeholder: 'Спросить по базе: код ФР, объект, договорённость…'
  },
  research: {
    hint: 'исследование: план из нескольких поисков, ответ по разделам',
    composer: '2–3 вызова модели, план и покрытие',
    placeholder: 'Исследовательский вопрос: что известно про … и чего в базе не хватает'
  }
};

export function applyMode(mode, { rerun = true } = {}) {
  if (!MODES[mode]) mode = 'frags';
  state.mode = mode;
  document.body.dataset.mode = mode;
  document.querySelectorAll('#modeSeg button').forEach((b) => {
    b.classList.toggle('on', b.dataset.mode === mode);
  });
  $('#modeHint').textContent = (mode === 'research' && state.aiSearch)
    ? 'ИИ-поиск: аспекты определяет модель по смыслу вопроса'
    : MODES[mode].hint;
  // «ИИ-поиск» — свойство только исследования: в других режимах кнопку убираем,
  // иначе включённый флаг выглядит работающим, хотя сервер его игнорирует
  const aiBtn = $('#aiToggle');
  if (aiBtn) {
    aiBtn.hidden = mode !== 'research';
    aiBtn.classList.toggle('on', !!state.aiSearch);
    aiBtn.setAttribute('aria-checked', state.aiSearch ? 'true' : 'false');
  }
  $('#composerMode').textContent = MODES[mode].composer;
  // строка «выбрано» показывает язык синтеза только в режиме «Синтез»: сообщаем
  // панели о смене режима, чтобы она перерисовала подпись (syncScope в app.js)
  document.dispatchEvent(new CustomEvent('kb:mode-changed', { detail: { mode } }));
  $('#q').placeholder = MODES[mode].placeholder;

  if (!rerun || !lastMessage || !lastQuery) return;
  // исследование при переключении НЕ перезапускаем: это 2–3 вызова модели.
  // Пользователь нажмёт Enter — тогда и пойдёт.
  if (mode === 'research') return;
  if (mode === 'ask' && !lastMessage.querySelector('.view-answer')) {
    // фрагменты уже есть — синтез идёт поверх них (поиск возьмётся из кэша сервера).
    // Плашку создаёт сам askStream: раньше она добавлялась здесь отдельно, а снимал её
    // только обработчик 'hits' внутри потока — своя плашка оставалась крутиться навсегда.
    askStream(lastQuery, lastMessage, 'синтезирую по найденным фрагментам…');
  }
}

// -------------------------------------------------------------- флаг «ИИ-поиск»
// Свойство режима «Исследование»: план строит модель, и аспекты она называет сама
// по смыслу вопроса, а не по списку research.facets. Флаг уходит в запрос как `ai`;
// при выключенном флаге путь прежний — шаблонный план с аспектами профиля.
function applyAiSearch(on) {
  state.aiSearch = !!on;
  const btn = $('#aiToggle');
  if (btn) {
    btn.classList.toggle('on', state.aiSearch);
    btn.setAttribute('aria-checked', state.aiSearch ? 'true' : 'false');
  }
  if (state.mode === 'research') {
    $('#modeHint').textContent = state.aiSearch
      ? 'ИИ-поиск: аспекты определяет модель по смыслу вопроса'
      : MODES.research.hint;
  }
  try { localStorage.setItem('kb.ai', state.aiSearch ? '1' : '0'); } catch (e) { /* приватный режим */ }
}

// ------------------------------------------------- режим «показывать целиком»
// В выдаче по умолчанию сниппет обрезан; по кнопке подгружаем полный текст фрагмента
// (тот же /api/chunk, что и карточка) и разворачиваем его в карточке выдачи.
let fullMode = false;
const fullTextCache = new Map();

async function applyFullMode(on) {
  fullMode = on;
  const btn = $('#fullToggle');
  if (btn) {
    btn.classList.toggle('on', on);
    btn.setAttribute('aria-checked', on ? 'true' : 'false');
  }
  try { localStorage.setItem('kb.full', on ? '1' : '0'); } catch (e) { /* приватный режим */ }
  const cards = [...document.querySelectorAll('.hits .hit')];
  for (const card of cards) {
    const id = Number(card.dataset.id);
    const snip = card.querySelector('.hit-snip');
    if (!id || !snip) continue;
    if (!snip.dataset.snip) snip.dataset.snip = snip.textContent;
    if (!on) {
      snip.innerHTML = highlightHtml(snip.dataset.snip, lastQuery);
      snip.classList.remove('full');
      continue;
    }
    let text = fullTextCache.get(id);
    if (text == null) {
      try {
        const d = await api('/api/chunk?' + qs({ id }));
        text = d.text || '';
      } catch (e) {
        text = snip.dataset.snip || '';
      }
      fullTextCache.set(id, text);
    }
    snip.innerHTML = highlightHtml(text, lastQuery);   // в полном тексте — тот же подсвет
    snip.classList.add('full');
  }
}

export function initChat() {
  $('#modeSeg').addEventListener('click', (e) => {
    const btn = e.target.closest('button');
    if (btn) applyMode(btn.dataset.mode);
  });
  $('#fullToggle').onclick = () => applyFullMode(!fullMode);
  try {
    if (localStorage.getItem('kb.full') === '1') applyFullMode(true);
    // «ИИ-поиск» — запомненный выбор: применим до первого переключения режима,
    // чтобы кнопка и подсказка сразу показывали действительное состояние
    if (localStorage.getItem('kb.ai') === '1') applyAiSearch(true);
  } catch (e) { /* приватный режим */ }
  $('#aiToggle').onclick = () => applyAiSearch(!state.aiSearch);
  $('#send').onclick = send;
  // После поиска фокус стоит на первом найденном фрагменте — и печатный символ,
  // набранный в этот момент, должен попасть в поле вопроса, а не потеряться.
  $('#thread').addEventListener('keydown', (e) => {
    if (e.ctrlKey || e.altKey || e.metaKey) return;
    if (e.key.length !== 1) return;            // только печатные символы
    const ta = $('#q');
    if (!ta) return;
    e.preventDefault();
    ta.focus();
    ta.value += e.key;
    ta.dispatchEvent(new Event('input', { bubbles: true }));
  });
  $('#q').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); }
  });
  // ↑/↓ в поле запроса листают историю отправленных поисков: повторить тот же запрос
  // с другими отборами или по другим источникам, не перепечатывая
  qHistory = attachHistory($('#q'), 'kb.qhist', { multiline: true });
  $('#q').addEventListener('input', (e) => {
    const ta = e.target;
    ta.style.height = '32px';
    ta.style.height = Math.min(120, ta.scrollHeight) + 'px';
  });

  const asks = $('#asks');
  const samples = [
    'Как заполняется серия и дата годности при поступлении?',
    'Что изменилось в требованиях по ФР ТПП03?',
    'Кто отвечает за заведение справочника статей расходов?'
  ];
  samples.forEach((text) => {
    const chip = el('span', 'ask', text.length > 42 ? text.slice(0, 40) + '…' : text);
    chip.title = text;
    chip.dataset.q = text;
    asks.appendChild(chip);
  });
  asks.addEventListener('click', (e) => {
    const chip = e.target.closest('.ask');
    if (!chip) return;
    $('#q').value = chip.dataset.q || chip.title || chip.textContent;
    send();
  });

  // deep-link на фрагмент: /?chunk=6741 — так в боте оформлены ссылки «[S1]» для
  // источников без внешнего адреса (чаты Telegram). Без этого ссылка из Telegram
  // открывала бы панель, но не сам фрагмент.
  try {
    const cid = Number(new URLSearchParams(location.search).get('chunk') || 0);
    if (cid > 0) openChunk(cid);
  } catch (e) { /* старый браузер без URLSearchParams — панель просто откроется */ }
}