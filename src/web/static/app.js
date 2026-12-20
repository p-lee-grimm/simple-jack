'use strict';
// Веб-интерфейс к Claude из бота. Без сборки и зависимостей.
// Сервер — src/web/server.py; живые обновления диалога — SSE (снимок + дельты).

const $ = (id) => document.getElementById(id);
const h = (tag, cls, text) => {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (text != null) el.textContent = text;
  return el;
};
const esc = (s) => { const d = document.createElement('div'); d.textContent = s; return d.innerHTML; };
const isTouch = matchMedia('(pointer: coarse)').matches;

async function api(path, opts = {}) {
  const init = { method: opts.method || 'GET', headers: {}, credentials: 'same-origin' };
  if (opts.body instanceof FormData) init.body = opts.body;
  else if (opts.body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(opts.body);
  }
  const r = await fetch(path, init);
  let data = null;
  try { data = await r.json(); } catch (_) { /* пусто */ }
  if (r.status === 401 && path !== 'api/login') { showLogin(); throw new Error('unauthorized'); }
  if (!r.ok) throw new Error((data && data.error) || `Ошибка ${r.status}`);
  return data;
}

// ---------- вход ----------

const login = { emoji: [], code: [], len: 6, busy: false };

async function showLogin() {
  closeStream();
  $('boot').hidden = true;
  $('app').hidden = true;
  $('login').hidden = false;
  if (!login.emoji.length) {
    const cfg = await api('api/config');
    login.emoji = cfg.emoji;
    login.len = cfg.codeLen;
    const grid = $('emoji-grid');
    cfg.emoji.forEach((e, i) => {
      const b = h('button', 'emoji-key', e);
      b.type = 'button';
      b.addEventListener('click', () => pressEmoji(i));
      grid.appendChild(b);
    });
  }
  login.code = [];
  renderSlots();
}

function renderSlots() {
  const slots = $('otp-slots');
  slots.textContent = '';
  for (let i = 0; i < login.len; i++) {
    const s = h('span', 'slot' + (i === login.code.length ? ' current' : ''));
    s.textContent = i < login.code.length ? login.emoji[login.code[i]] : '';
    slots.appendChild(s);
  }
}

function pressEmoji(i) {
  if (login.busy || login.code.length >= login.len) return;
  $('login-error').textContent = '';
  login.code.push(i);
  renderSlots();
  if (navigator.vibrate) navigator.vibrate(8);
  if (login.code.length === login.len) submitCode();
}

async function submitCode() {
  login.busy = true;
  $('otp-slots').classList.add('checking');
  try {
    await api('api/login', { method: 'POST', body: { code: login.code } });
    $('login').hidden = true;
    await boot();
  } catch (e) {
    $('login-error').textContent = e.message;
    $('otp-slots').classList.add('shake');
    setTimeout(() => $('otp-slots').classList.remove('shake'), 500);
    login.code = [];
    renderSlots();
  } finally {
    login.busy = false;
    $('otp-slots').classList.remove('checking');
  }
}

$('otp-back').addEventListener('click', () => { login.code.pop(); renderSlots(); });
$('otp-clear').addEventListener('click', () => { login.code = []; renderSlots(); });

// ---------- состояние приложения ----------

const st = {
  me: null,
  convs: [],
  id: null,          // открытый диалог
  es: null,          // EventSource
  ready: null,       // промис первого снимка
  state: 'idle',
  activity: '',
  started: null,
  live: [],          // блоки текущего куска ответа
  liveEl: null,
  pending: new Map(),
  suggestion: '',    // подсказка CLI, что написать дальше
  attachments: [],
  uploading: 0,
  telegramBusy: false,
  stick: true,
};

async function boot() {
  try {
    st.me = await api('api/me');
  } catch (e) {
    if (e.message !== 'unauthorized') { $('boot').textContent = e.message; }
    return;
  }
  $('boot').hidden = true;
  $('login').hidden = true;
  $('app').hidden = false;
  $('who').textContent = st.me.username;
  $('open-usage').hidden = !st.me.is_owner;
  fillSelect($('model'), st.me.models, st.me.model, 'модель: по умолч.');
  fillSelect($('effort'), st.me.efforts, st.me.effort, 'effort: по умолч.');
  $('empty-hint').textContent = st.me.is_owner
    ? 'Те же диалоги, что в боте. Опасные действия Claude спросит здесь кнопками.'
    : 'Те же диалоги, что в боте. Claude работает в твоей личной папке.';
  await refreshConvs();
  route();
  setupPush();
}

// ---------- PWA и пуши ----------

const pushOk = 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window;
let swReg = null;

async function setupPush() {
  if (!('serviceWorker' in navigator)) return;
  try { swReg = await navigator.serviceWorker.register('sw.js'); } catch (_) { return; }
  navigator.serviceWorker.addEventListener('message', (e) => { if (e.data && e.data.open) location.href = e.data.open; });
  if (!pushOk) {
    if (/iPhone|iPad/.test(navigator.userAgent)) { $('push-toggle').hidden = false; $('push-toggle').dataset.ios = '1'; }
    return;
  }
  const sub = await swReg.pushManager.getSubscription();
  setPushButton(!!sub && Notification.permission === 'granted');
}

function setPushButton(on) {
  const b = $('push-toggle');
  b.hidden = false;
  b.textContent = on ? '🔕 Выключить уведомления' : '🔔 Включить уведомления';
  b.dataset.on = on ? '1' : '';
}

function b64ToBytes(b64) {
  const s = atob(b64.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - (b64.length % 4)) % 4));
  return Uint8Array.from(s, (c) => c.charCodeAt(0));
}

$('push-toggle').addEventListener('click', async () => {
  if ($('push-toggle').dataset.ios) { toast('На iPhone: «Поделиться» → «На экран Домой», открой оттуда и включи уведомления'); return; }
  if (!swReg) return;
  const b = $('push-toggle');
  b.disabled = true;
  try {
    const existing = await swReg.pushManager.getSubscription();
    if (b.dataset.on) {
      if (existing) {
        await api('api/push/subscribe', { method: 'POST', body: { unsubscribe: true, endpoint: existing.endpoint } });
        await existing.unsubscribe();
      }
      setPushButton(false);
      return;
    }
    if (await Notification.requestPermission() !== 'granted') {
      toast('Уведомления запрещены в настройках браузера');
      return;
    }
    const { key } = await api('api/push/key');
    const sub = existing || await swReg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64ToBytes(key) });
    await api('api/push/subscribe', { method: 'POST', body: { subscription: sub.toJSON() } });
    setPushButton(true);
    toast('Готово: напишу, когда Claude ответит или что-то спросит');
  } catch (e) {
    toast(/iPhone|iPad/.test(navigator.userAgent) && !navigator.standalone
      ? 'На iPhone: «Поделиться» → «На экран Домой», и включи уведомления оттуда'
      : 'Не получилось: ' + e.message);
  } finally {
    b.disabled = false;
  }
});

function fillSelect(sel, values, current, defLabel) {
  sel.textContent = '';
  const def = h('option', null, defLabel);
  def.value = '';
  sel.appendChild(def);
  for (const v of values) {
    const o = h('option', null, v);
    o.value = v;
    sel.appendChild(o);
  }
  sel.value = current || '';
}

for (const key of ['model', 'effort']) {
  $(key).addEventListener('change', async (ev) => {
    try {
      st.me = await api('api/prefs', { method: 'POST', body: { [key]: ev.target.value || null } });
      if (st.state === 'running') toast('Применится со следующего ответа');
    } catch (e) { toast(e.message); }
  });
}

// ---------- список диалогов ----------

async function refreshConvs() {
  try { st.convs = await api('api/conversations'); } catch (_) { return; }
  renderConvs();
}

// ---------- время ----------
// ts сообщений — ISO без пояса во времени сервера (UTC); ts блоков — секунды epoch

function parseTs(ts) {
  if (ts == null || ts === '') return null;
  const d = typeof ts === 'number' ? new Date(ts * 1000)
    : new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(ts) ? ts : ts + 'Z');
  return isNaN(d) ? null : d;
}

// «14:05» сегодня, «вчера 14:05», «19 дек 14:05»
function clock(d) {
  const t = d.toLocaleTimeString('ru', { hour: '2-digit', minute: '2-digit' });
  const day = new Date(d); day.setHours(0, 0, 0, 0);
  const today = new Date(); today.setHours(0, 0, 0, 0);
  const days = Math.round((today - day) / 86400000);
  if (days === 0) return t;
  if (days === 1) return 'вчера ' + t;
  return d.toLocaleDateString('ru', { day: 'numeric', month: 'short' }).replace('.', '') + ' ' + t;
}

function fullTime(d) {
  return d.toLocaleString('ru', { day: 'numeric', month: 'long', year: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit' });
}

function spanText(sec) {
  sec = Math.round(sec);
  if (sec < 60) return `${sec} с`;
  if (sec < 3600) return `${Math.floor(sec / 60)}:${String(sec % 60).padStart(2, '0')}`;
  return `${Math.floor(sec / 3600)} ч ${Math.floor(sec % 3600 / 60)} мин`;
}

function timeEl(ts, cls) {
  const d = parseTs(ts);
  if (!d) return null;
  const el = h('time', cls, clock(d));
  el.dateTime = d.toISOString();
  el.title = fullTime(d);
  return el;
}

function relTime(iso) {
  const d = new Date(iso);
  const diff = (Date.now() - d.getTime()) / 1000;
  if (diff < 60) return 'сейчас';
  if (diff < 3600) return `${Math.floor(diff / 60)} мин`;
  if (diff < 86400 && d.getDate() === new Date().getDate()) return d.toLocaleTimeString('ru', { hour: '2-digit', minute: '2-digit' });
  return d.toLocaleDateString('ru', { day: 'numeric', month: 'short' });
}

function renderConvs() {
  if ($('search').value.trim().length >= 2) return;  // показан поиск
  const list = $('conv-list');
  list.textContent = '';
  if (!st.convs.length) {
    list.appendChild(h('div', 'conv-empty muted', 'Диалогов пока нет'));
    return;
  }
  for (const c of st.convs) {
    const a = h('a', 'conv' + (c.id === st.id ? ' active' : ''));
    a.href = '#' + c.id;
    const t = h('span', 'conv-title', c.title || 'Без названия');
    const meta = h('span', 'conv-meta');
    if (c.running) meta.appendChild(h('span', 'dot-running'));
    meta.appendChild(document.createTextNode((c.source === 'web' ? '' : '✈ ') + relTime(c.updated)));
    a.title = c.source === 'web' ? 'Последнее сообщение — из веба' : 'Последнее сообщение — из Telegram';
    a.append(t, meta);
    a.addEventListener('click', () => closeSidebar());
    list.appendChild(a);
  }
}

setInterval(() => { if (!document.hidden && st.me) refreshConvs(); }, 15000);

// ---------- поиск ----------

let searchTimer = 0;
$('search').addEventListener('input', () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(runSearch, 300);
});
$('search').addEventListener('keydown', (e) => { if (e.key === 'Escape') { $('search').value = ''; runSearch(); } });

async function runSearch() {
  const q = $('search').value.trim();
  if (q.length < 2) { renderConvs(); return; }
  let res;
  try { res = await api('api/search?q=' + encodeURIComponent(q)); } catch (_) { return; }
  if ($('search').value.trim() !== q) return;
  const list = $('conv-list');
  list.textContent = '';
  if (!res.length) { list.appendChild(h('div', 'conv-empty muted', 'Ничего не нашлось')); return; }
  for (const r of res) {
    const a = h('a', 'conv search-hit');
    a.href = '#' + r.id;
    const top = h('div', 'search-top');
    top.append(h('span', 'conv-title', r.title || 'Без названия'), h('span', 'conv-meta', relTime(r.updated)));
    a.appendChild(top);
    for (const hit of r.hits.slice(0, 2)) {
      const sn = h('div', 'search-snippet');
      sn.innerHTML = (hit.role === 'user' ? 'Ты: ' : '') + esc(hit.snippet).replace(
        new RegExp(q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'gi'), (m) => `<mark>${m}</mark>`);
      a.appendChild(sn);
    }
    a.addEventListener('click', () => {
      st.jumpTo = r.hits.length ? r.hits[0].idx : null;
      closeSidebar();
      if (location.hash === '#' + r.id) openConv(r.id);
    });
    list.appendChild(a);
  }
}

// ---------- маршрутизация ----------

window.addEventListener('hashchange', route);

function route() {
  const id = location.hash.slice(1);
  if (id === 'connections') {
    openConnections();
    if (!st.es && st.id === null) newConv();
    return;
  }
  $('connections').hidden = true;
  if (id === st.id && st.es) return;
  if (id) openConv(id); else newConv();
}

function newConv() {
  closeStream();
  st.id = null;
  resetLive();
  $('thread').textContent = '';
  $('empty').hidden = false;
  $('title').textContent = 'Новый диалог';
  $('rename').hidden = $('delete').hidden = true;
  setFiles([]);
  setBanner('');
  setState('idle', '');
  renderConvs();
  if (!isTouch) $('input').focus();
}

$('new-chat').addEventListener('click', () => {
  closeSidebar();
  if (location.hash) location.hash = ''; else newConv();
});

function closeStream() {
  if (st.es) { st.es.close(); st.es = null; }
}

function openConv(id) {
  closeStream();
  st.id = id;
  resetLive();
  $('empty').hidden = true;
  $('thread').textContent = '';
  $('rename').hidden = $('delete').hidden = false;
  setFiles([]);
  loadFiles();
  renderConvs();
  let resolveReady;
  st.ready = new Promise((r) => { resolveReady = r; });
  const es = new EventSource(`api/conversations/${encodeURIComponent(id)}/events`);
  st.es = es;
  let failures = 0;
  es.onmessage = (m) => {
    failures = 0;
    const ev = JSON.parse(m.data);
    if (ev.type === 'snapshot') { applySnapshot(ev); resolveReady(); } else handleEvent(ev);
  };
  es.onerror = async () => {
    if (es !== st.es) return;
    failures++;
    if (failures >= 2) {
      // 401/404 EventSource не различает — спросим сервер явно
      try {
        await api('api/me');
        if (es.readyState === EventSource.CLOSED) {
          if (!st.convs.some((c) => c.id === id)) { toast('Диалог не найден'); location.hash = ''; }
          else setTimeout(() => { if (st.id === id) openConv(id); }, 2000);
        }
      } catch (_) { /* showLogin уже вызван */ }
    }
  };
}

// ---------- отрисовка диалога ----------

function resetLive() {
  st.suggestion = '';
  st.live = [];
  st.liveEl = null;
  st.pending.clear();
}

function applySnapshot(s) {
  const thread = $('thread');
  thread.textContent = '';
  resetLive();
  $('title').textContent = s.title || 'Диалог';
  s.messages.forEach((m, i) => { const el = renderMessage(m); el.dataset.idx = i; thread.appendChild(el); });
  st.live = s.blocks || [];
  if (st.live.length) ensureLiveEl();
  for (const p of s.pending) addPending(p);
  setState(s.state, s.activity, s.started);
  setTgBusy(s.telegram_busy);
  setSuggestion(s.suggestion);
  st.stick = true;
  scrollDown(true);
  if (st.jumpTo != null) {
    const el = thread.querySelector(`[data-idx="${st.jumpTo}"]`);
    st.jumpTo = null;
    if (el) {
      st.stick = false;
      el.scrollIntoView({ block: 'center' });
      el.classList.add('found');
      setTimeout(() => el.classList.remove('found'), 2500);
    }
  }
}

function handleEvent(ev) {
  switch (ev.type) {
    case 'delta': {
      const el = ensureLiveEl();
      let last = st.live[st.live.length - 1];
      if (!last || last.type !== 'text') { last = { type: 'text', text: '', ts: Date.now() / 1000 }; st.live.push(last); }
      last.text += ev.text;
      scheduleLiveRender(el);
      break;
    }
    case 'tool':
      st.live.push(ev.block);
      renderLive(ensureLiveEl());
      break;
    case 'tool_result': {
      const b = st.live.find((x) => x.id === ev.id);
      if (b) { b.result = ev.result; b.is_error = ev.is_error; b.end = ev.end; renderLive(ensureLiveEl()); }
      break;
    }
    case 'flushed': {
      const el = renderMessage(ev.message);
      if (st.liveEl) st.liveEl.replaceWith(el); else insertBeforeTyping(el);
      st.live = [];
      st.liveEl = null;
      break;
    }
    case 'user':
      insertBeforeTyping(renderMessage(ev.message));
      st.stick = true;
      break;
    case 'pending': addPending(ev.item); break;
    case 'resolved': removePending(ev.id); break;
    case 'state': setState(ev.state, ev.activity, ev.started); break;
    case 'activity': setActivity(ev.activity); break;
    case 'suggestion': setSuggestion(ev.text); break;
    case 'tg_busy': setTgBusy(ev.value, ev.started); if (!ev.value) loadFiles(); break;
    case 'error': insertBeforeTyping(h('div', 'notice error', ev.text)); break;
    case 'turn_end':
      if (ev.stopped) insertBeforeTyping(h('div', 'notice', 'Остановлено'));
      refreshConvs();
      loadFiles();
      break;
  }
  scrollDown();
}

// Порядок в ленте: история → живой кусок ответа → карточки разрешений → «генерирует…»
function insertBeforeTyping(el) {
  const thread = $('thread');
  const anchor = thread.querySelector(':scope > .pending-card, :scope > .typing');
  if (anchor) thread.insertBefore(el, anchor); else thread.appendChild(el);
}

function ensureLiveEl() {
  if (!st.liveEl) {
    st.liveEl = h('div', 'msg assistant');
    insertBeforeTyping(st.liveEl);
    renderLive(st.liveEl);
  }
  return st.liveEl;
}

let liveRaf = 0;
function scheduleLiveRender(el) {
  if (liveRaf) return;
  liveRaf = requestAnimationFrame(() => { liveRaf = 0; renderLive(el); scrollDown(); });
}

function renderLive(el) {
  // перерисовываем только последний текстовый блок, если структура не менялась
  const n = st.live.length;
  if (el.childElementCount === n && n && st.live[n - 1].type === 'text') {
    el.lastElementChild.replaceWith(renderBlock(st.live[n - 1]));  // со временем блока
    return;
  }
  el.textContent = '';
  for (const b of st.live) el.appendChild(renderBlock(b));
}

function renderBlock(b) {
  if (b.type === 'text') {
    const d = h('div', 'md');
    d.innerHTML = md(b.text);
    const t = timeEl(b.ts, 'block-time');
    if (t) d.prepend(t);
    return d;
  }
  const det = h('details', 'tool' + (b.is_error ? ' failed' : '') + (b.result === undefined ? ' running' : ''));
  const sum = h('summary');
  sum.appendChild(h('span', 'tool-icon', toolIcon(b.name)));
  sum.appendChild(h('span', 'tool-name', b.name));
  if (b.summary) sum.appendChild(h('span', 'tool-sum', b.summary));
  const t = timeEl(b.ts, 'tool-time');
  if (t) {
    // долгий шаг — ещё и сколько длился
    if (b.end && b.end - b.ts >= 5) t.textContent += ' · ' + spanText(b.end - b.ts);
    sum.appendChild(t);
  }
  det.appendChild(sum);
  if (b.detail) det.appendChild(h('pre', 'tool-detail', b.detail));
  if (b.result) det.appendChild(h('pre', 'tool-result', b.result));
  return det;
}

function toolIcon(name) {
  return ({ Bash: '⌘', Read: '📄', Write: '✏️', Edit: '✏️', Glob: '🔍', Grep: '🔍', WebSearch: '🌐',
    WebFetch: '🌐', Task: '📦', Agent: '📦', TodoWrite: '☑', AskUserQuestion: '❓' })[name] || '🔧';
}

function fileUrl(path) { return 'api/file?path=' + encodeURIComponent(path); }
const IMG_RE = /\.(png|jpe?g|gif|webp)$/i;
// без кавычек в подписи и пути: они идут в атрибуты, а esc() кавычки не экранирует
const MD_IMG_RE = /!\[([^\]\n"]*)\]\(([^\s)"]+)\)/g;

function renderMessage(m) {
  if (m.role === 'user') {
    const wrap = h('div', 'msg user');
    const bubble = h('div', 'bubble');
    if (m.attachments && m.attachments.length) {
      const att = h('div', 'msg-att');
      for (const a of m.attachments) {
        if (a.is_image) {
          const img = h('img');
          img.src = fileUrl(a.path);
          img.alt = a.name;
          img.loading = 'lazy';
          const link = h('a');
          link.href = fileUrl(a.path);
          link.target = '_blank';
          link.appendChild(img);
          att.appendChild(link);
        } else att.appendChild(fileChip(a.path, a.name));
      }
      bubble.appendChild(att);
    }
    if (m.text) {
      const ut = h('div', 'user-text');
      ut.innerHTML = linkify(esc(m.text));
      bubble.appendChild(ut);
    }
    wrap.appendChild(bubble);
    const meta = h('div', 'msg-meta');
    const t = timeEl(m.ts, 'msg-time');
    if (t) meta.appendChild(t);
    if (m.source === 'telegram') meta.appendChild(h('span', null, '✈ из Telegram'));
    if (m.injected) meta.appendChild(h('span', null, 'дописано по ходу'));
    if (meta.childElementCount) wrap.appendChild(meta);
    return wrap;
  }
  const el = h('div', 'msg assistant');
  const blocks = m.blocks && m.blocks.length ? m.blocks : [{ type: 'text', text: m.text || '' }];
  for (const b of blocks) el.appendChild(renderBlock(b));
  if (m.files && m.files.length) {
    const f = h('div', 'files');
    // картинки, уже вставленные в текст через ![](путь), второй раз не показываем
    const shown = new Set(blocks.filter((b) => b.type === 'text').flatMap((b) => [...(b.text || '').matchAll(MD_IMG_RE)].map((x) => x[2])));
    const pics = m.files.filter((p) => IMG_RE.test(p) && !shown.has(p));
    const rest = m.files.filter((p) => !IMG_RE.test(p));
    if (pics.length) {
      const g = h('div', 'msg-images');
      for (const p of pics) g.appendChild(imageLink(p, p.split('/').pop()));
      el.appendChild(g);
    }
    if (rest.length) {
      f.appendChild(h('div', 'files-title muted', 'Файлы'));
      for (const p of rest) f.appendChild(fileChip(p, p.split('/').pop()));
      el.appendChild(f);
    }
  }
  const text = blocks.filter((b) => b.type === 'text').map((b) => b.text).join('\n\n').trim();
  if (text) {
    const actions = h('div', 'msg-actions');
    if (!blocks.some((b) => b.ts)) { const t = timeEl(m.ts, 'msg-time'); if (t) actions.appendChild(t); }
    const copy = h('button', 'btn-ghost small', 'Копировать');
    copy.type = 'button';
    copy.addEventListener('click', () => copyText(text, copy));
    actions.appendChild(copy);
    if (m.source === 'telegram') actions.appendChild(h('span', 'muted small', '✈ из Telegram'));
    el.appendChild(actions);
  }
  return el;
}

// Картинка из папки (через api/file) — превью, по нажатию открывается целиком.
// Ссылка на скачивание рядом: на телефоне так проще сохранить, чем долгим нажатием.
function imageLink(path, name) {
  const fig = h('figure', 'msg-image');
  const a = h('a');
  a.href = fileUrl(path);
  a.target = '_blank';
  const img = h('img');
  img.src = fileUrl(path);
  img.alt = name;
  img.loading = 'lazy';
  img.addEventListener('error', () => fig.replaceWith(fileChip(path, name)));
  a.appendChild(img);
  const cap = h('figcaption', 'muted small');
  const dl = h('a', null, '⬇ ' + name);
  dl.href = fileUrl(path);
  dl.setAttribute('download', name);
  cap.appendChild(dl);
  fig.append(a, cap);
  return fig;
}

function fileChip(path, name) {
  const a = h('a', 'file-chip');
  a.href = fileUrl(path);
  if (!IMG_RE.test(name)) a.setAttribute('download', name);
  else a.target = '_blank';
  a.append(h('span', null, IMG_RE.test(name) ? '🖼' : '📎'), h('span', 'file-name', name));
  return a;
}

async function copyText(text, btn) {
  try {
    await navigator.clipboard.writeText(text);
    btn.textContent = 'Скопировано';
  } catch (_) { btn.textContent = 'Не вышло'; }
  setTimeout(() => { btn.textContent = 'Копировать'; }, 1500);
}

// ---------- состояние «генерирует» ----------

let timerId = 0;

function setState(state, activity, started) {
  st.state = state;
  if (started !== undefined) st.started = started;
  const running = state === 'running';
  $('stop').hidden = !running || st.telegramBusy;
  renderSuggestion();
  const thread = $('thread');
  let typing = thread.querySelector(':scope > .typing');
  if (running) {
    if (!typing) {
      typing = h('div', 'typing');
      typing.append(h('span', 'dots'), h('span', 'typing-text'), h('span', 'typing-time'));
      thread.appendChild(typing);
    }
    setActivity(activity);
    if (!timerId) timerId = setInterval(tick, 1000);
    tick();
  } else {
    if (typing) typing.remove();
    clearInterval(timerId);
    timerId = 0;
  }
  updateSend();
}

function setActivity(text) {
  st.activity = text;
  const t = $('thread').querySelector(':scope > .typing .typing-text');
  if (t) t.textContent = 'Claude генерирует ответ' + (text ? ' · ' + text : '…');
}

function tick() {
  const t = $('thread').querySelector(':scope > .typing .typing-time');
  if (!t || !st.started) return;
  const s = Math.max(0, Math.floor(Date.now() / 1000 - st.started));
  t.textContent = `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

// Диалог сейчас отвечает в боте: показать «генерирует» без кнопки «Стоп» (останавливать — там)
function setTgBusy(on, started) {
  st.telegramBusy = !!on;
  setBanner(on ? '✈ Claude отвечает в Telegram — написать отсюда можно будет после ответа.' : '');
  if (on) {
    setState('running', 'отвечает в Telegram', started || Date.now() / 1000);
  } else if (st.state === 'running' && !st.live.length && !st.pending.size) {
    setState('idle', '');
  }
  $('stop').hidden = st.state !== 'running' || st.telegramBusy;
}

function setBanner(text) {
  $('banner').hidden = !text;
  $('banner').textContent = text;
}

// ---------- разрешения и вопросы ----------

function addPending(item) {
  if (st.pending.has(item.id)) return;
  const card = item.kind === 'permission' ? permissionCard(item) : questionCard(item);
  card.dataset.id = item.id;
  st.pending.set(item.id, card);
  const typing = $('thread').querySelector(':scope > .typing');
  if (typing) $('thread').insertBefore(card, typing); else $('thread').appendChild(card);
  st.stick = true;
  scrollDown();
}

function removePending(id) {
  const card = st.pending.get(id);
  if (card) card.remove();
  st.pending.delete(id);
}

async function resolvePending(id, value, card) {
  card.querySelectorAll('button, input').forEach((b) => { b.disabled = true; });
  try {
    await api(`api/conversations/${encodeURIComponent(st.id)}/resolve`, { method: 'POST', body: { id, value } });
  } catch (e) {
    toast(e.message);
    card.querySelectorAll('button, input').forEach((b) => { b.disabled = false; });
  }
}

function permissionCard(item) {
  const card = h('div', 'pending-card');
  card.appendChild(h('div', 'pc-title', '🔐 Claude просит разрешение'));
  const tool = h('div', 'pc-tool');
  tool.append(h('b', null, item.tool), document.createTextNode(item.summary ? ' · ' + item.summary : ''));
  card.appendChild(tool);
  if (item.detail) card.appendChild(h('pre', 'tool-detail', item.detail));
  const row = h('div', 'pc-buttons');
  const levels = item.levels || ['once', 'session', 'always', 'deny'];
  for (const [value, label, cls] of [['once', 'Разрешить', 'primary'], ['session', 'Для этого диалога', ''],
    ['always', 'Всегда', ''], ['deny', 'Отклонить', 'danger']]) {
    if (!levels.includes(value)) continue;
    const b = h('button', 'btn ' + cls, label);
    b.type = 'button';
    b.addEventListener('click', () => resolvePending(item.id, value, card));
    row.appendChild(b);
  }
  card.appendChild(row);
  return card;
}

function questionCard(item) {
  const card = h('div', 'pending-card question');
  card.appendChild(h('div', 'pc-title', '❓ Claude спрашивает'));
  const answers = {};
  const qs = item.questions || [];
  const submit = h('button', 'btn primary', 'Ответить');
  submit.type = 'button';
  const check = () => { submit.disabled = qs.some((q) => !answers[q.question]); };
  qs.forEach((q, qi) => {
    const box = h('div', 'q');
    if (q.header) box.appendChild(h('div', 'q-header', q.header));
    box.appendChild(h('div', 'q-text', q.question));
    const opts = h('div', 'q-opts');
    const picked = new Set();
    const other = h('input', 'q-other');
    other.placeholder = 'Свой ответ…';
    const sync = () => {
      const vals = [...picked];
      if (other.value.trim()) vals.push(other.value.trim());
      answers[q.question] = vals.join(', ');
      check();
    };
    (q.options || []).forEach((o, oi) => {
      const b = h('button', 'opt');
      b.type = 'button';
      b.appendChild(h('span', 'opt-label', o.label));
      if (o.description) b.appendChild(h('span', 'opt-desc', o.description));
      b.addEventListener('click', () => {
        if (q.multiSelect) {
          if (picked.has(o.label)) picked.delete(o.label); else picked.add(o.label);
          b.classList.toggle('on', picked.has(o.label));
        } else {
          picked.clear();
          picked.add(o.label);
          other.value = '';
          opts.querySelectorAll('.opt').forEach((x) => x.classList.remove('on'));
          b.classList.add('on');
        }
        sync();
        if (!q.multiSelect && qs.length === 1) resolvePending(item.id, { ...answers }, card);
      });
      opts.appendChild(b);
    });
    other.addEventListener('input', () => {
      if (!q.multiSelect && other.value.trim()) { picked.clear(); opts.querySelectorAll('.opt').forEach((x) => x.classList.remove('on')); }
      sync();
    });
    other.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !submit.disabled) { e.preventDefault(); submit.click(); } });
    box.append(opts, other);
    card.appendChild(box);
    void qi;
  });
  const row = h('div', 'pc-buttons');
  submit.addEventListener('click', () => resolvePending(item.id, { ...answers }, card));
  const skip = h('button', 'btn', 'Не отвечать');
  skip.type = 'button';
  skip.addEventListener('click', () => resolvePending(item.id, null, card));
  row.append(submit, skip);
  card.appendChild(row);
  check();
  return card;
}

// ---------- отправка ----------

const input = $('input');

function autosize() {
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, window.innerHeight * 0.4) + 'px';
}
input.addEventListener('input', () => { autosize(); updateSend(); renderSuggestion(); });
input.addEventListener('keydown', (e) => {
  if (e.key === 'Tab' && !e.shiftKey && suggestionShown()) {
    e.preventDefault();
    acceptSuggestion();
    return;
  }
  if (e.key === 'Enter' && !e.shiftKey && !isTouch && !e.isComposing) {
    e.preventDefault();
    if (suggestionShown() && !st.attachments.length) acceptSuggestion();  // Enter по пустому полю — отправить подсказку
    $('composer').requestSubmit();
  }
});

// ---------- подсказка продолжения (как в консольном Claude) ----------
// CLI после ответа предлагает следующую реплику: в пустом поле она видна вместо плейсхолдера,
// Tab — вставить, Enter по пустому полю — сразу отправить; на телефоне — кнопка «Вставить».

function suggestionShown() {
  return !!(st.suggestion && st.id && st.state !== 'running' && !st.telegramBusy && !input.value);
}

function setSuggestion(text) {
  st.suggestion = text || '';
  renderSuggestion();
}

function renderSuggestion() {
  const show = suggestionShown();
  input.placeholder = show ? st.suggestion
    : st.state === 'running' ? 'Дописать — Claude учтёт по ходу…' : 'Напиши Claude…';
  input.classList.toggle('suggesting', show);
  $('suggest').hidden = !show;
}

function acceptSuggestion() {
  input.value = st.suggestion;
  autosize();
  updateSend();
  renderSuggestion();
  input.focus();
  input.setSelectionRange(input.value.length, input.value.length);
}

$('suggest').textContent = isTouch ? '↪ Вставить' : 'Tab — вставить';
$('suggest').title = isTouch ? 'Вставить подсказку в поле' : 'Tab — вставить в поле, Enter — сразу отправить';
$('suggest').addEventListener('click', acceptSuggestion);

function updateSend() {
  const has = input.value.trim() || st.attachments.length;
  $('send').disabled = !has || st.uploading > 0;
}

$('composer').addEventListener('submit', async (e) => {
  e.preventDefault();
  const text = input.value;
  const attachments = st.attachments.slice();
  if ((!text.trim() && !attachments.length) || st.uploading) return;
  $('send').disabled = true;
  try {
    if (!st.id) {
      const c = await api('api/conversations', { method: 'POST' });
      location.hash = c.id;  // → route() → openConv()
      if (st.id !== c.id) openConv(c.id);
    }
    await st.ready;
    input.value = '';
    st.attachments = [];
    renderAttachments();
    autosize();
    await api(`api/conversations/${encodeURIComponent(st.id)}/messages`, { method: 'POST', body: { text, attachments } });
    refreshConvs();
  } catch (err) {
    if (!input.value) { input.value = text; st.attachments = attachments; renderAttachments(); autosize(); }
    toast(err.message);
  } finally {
    updateSend();
  }
});

$('stop').addEventListener('click', async () => {
  if (!st.id) return;
  setActivity('Останавливаю…');
  try { await api(`api/conversations/${encodeURIComponent(st.id)}/stop`, { method: 'POST' }); } catch (e) { toast(e.message); }
});

// ---------- голос: запись → Groq Whisper → текст в поле ввода ----------

const mic = { rec: null, chunks: [], started: 0, timer: 0 };
if (navigator.mediaDevices && window.MediaRecorder) $('mic').hidden = false;

$('mic').addEventListener('click', async () => {
  const b = $('mic');
  if (mic.rec) { mic.rec.stop(); return; }
  let stream;
  try { stream = await navigator.mediaDevices.getUserMedia({ audio: true }); } catch (_) {
    toast('Нет доступа к микрофону — разреши его в настройках браузера');
    return;
  }
  const type = ['audio/webm;codecs=opus', 'audio/mp4', 'audio/ogg'].find((t) => MediaRecorder.isTypeSupported(t)) || '';
  mic.rec = new MediaRecorder(stream, type ? { mimeType: type } : undefined);
  mic.chunks = [];
  mic.rec.ondataavailable = (e) => { if (e.data.size) mic.chunks.push(e.data); };
  mic.rec.onstop = async () => {
    stream.getTracks().forEach((t) => t.stop());
    clearInterval(mic.timer);
    const blob = new Blob(mic.chunks, { type: mic.rec.mimeType || 'audio/webm' });
    mic.rec = null;
    b.classList.remove('recording');
    b.textContent = '⏳';
    b.disabled = true;
    try {
      const ext = (blob.type.split('/')[1] || 'webm').split(';')[0].replace('mp4', 'm4a');
      const fd = new FormData();
      fd.append('audio', blob, 'voice.' + ext);
      const { text } = await api('api/transcribe', { method: 'POST', body: fd });
      if (!text) toast('Не расслышал слов');
      else {
        input.value = (input.value.trim() ? input.value.trimEnd() + ' ' : '') + text;
        autosize();
        updateSend();
        input.focus();
      }
    } catch (e) { toast(e.message); }
    finally { b.textContent = '🎤'; b.disabled = false; b.title = 'Надиктовать'; }
  };
  mic.rec.start();
  mic.started = Date.now();
  b.classList.add('recording');
  const tick = () => {
    const s = Math.floor((Date.now() - mic.started) / 1000);
    b.textContent = `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
    if (s >= 600) mic.rec && mic.rec.stop();  // 10 минут — хватит
  };
  tick();
  mic.timer = setInterval(tick, 500);
  b.title = 'Нажми, чтобы закончить';
});

// ---------- вложения ----------

$('attach').addEventListener('click', () => $('file-input').click());
$('file-input').addEventListener('change', (e) => { for (const f of e.target.files) uploadFile(f); e.target.value = ''; });

input.addEventListener('paste', (e) => {
  const files = [...(e.clipboardData?.files || [])];
  if (!files.length) return;
  e.preventDefault();
  for (const f of files) {
    const stamp = new Date().toISOString().replace(/[-:T]/g, '').slice(0, 14);
    const ext = (f.type.split('/')[1] || 'bin').replace('jpeg', 'jpg');
    uploadFile(f.name && f.name !== 'image.png' ? f : new File([f], `paste-${stamp}.${ext}`, { type: f.type }));
  }
});

let dragDepth = 0;
const main = $('main');
main.addEventListener('dragenter', (e) => { if (e.dataTransfer.types.includes('Files')) { dragDepth++; $('drop').hidden = false; } });
main.addEventListener('dragleave', () => { if (--dragDepth <= 0) { dragDepth = 0; $('drop').hidden = true; } });
main.addEventListener('dragover', (e) => { if (e.dataTransfer.types.includes('Files')) e.preventDefault(); });
main.addEventListener('drop', (e) => {
  e.preventDefault();
  dragDepth = 0;
  $('drop').hidden = true;
  for (const f of e.dataTransfer.files) uploadFile(f);
});

async function uploadFile(file) {
  const chip = { name: file.name, progress: true, preview: file.type.startsWith('image/') ? URL.createObjectURL(file) : null };
  st.attachments.push(chip);
  st.uploading++;
  renderAttachments();
  updateSend();
  try {
    const fd = new FormData();
    fd.append('file', file, file.name);
    const res = await api('api/upload', { method: 'POST', body: fd });
    Object.assign(chip, res, { progress: false });
  } catch (e) {
    st.attachments = st.attachments.filter((a) => a !== chip);
    toast(`${file.name}: ${e.message}`);
  } finally {
    st.uploading--;
    renderAttachments();
    updateSend();
  }
}

function renderAttachments() {
  const box = $('attachments');
  box.textContent = '';
  for (const a of st.attachments) {
    const c = h('div', 'att' + (a.progress ? ' loading' : ''));
    if (a.preview) { const img = h('img'); img.src = a.preview; img.alt = ''; c.appendChild(img); }
    else c.appendChild(h('span', 'att-icon', '📎'));
    c.appendChild(h('span', 'att-name', a.name));
    const x = h('button', 'att-x', '✕');
    x.type = 'button';
    x.title = 'Убрать';
    x.addEventListener('click', () => { st.attachments = st.attachments.filter((b) => b !== a); renderAttachments(); updateSend(); });
    c.appendChild(x);
    box.appendChild(c);
  }
}

// ---------- подключения ----------

async function openConnections() {
  closeSidebar();
  $('connections').hidden = false;
  const list = $('conn-list');
  list.textContent = '';
  list.appendChild(h('div', 'muted small', 'Загружаю…'));
  let items;
  try { items = await api('api/connections'); } catch (e) { list.textContent = e.message; return; }
  list.textContent = '';
  for (const c of items) {
    const row = h('div', 'conn');
    const info = h('div', 'conn-info');
    info.appendChild(h('div', 'conn-title', c.title));
    let status = c.connected ? 'Подключено' + (c.account ? ` · ${c.account}` : '') : c.description;
    if (c.broken) status = 'Доступ истёк — переподключи';
    else if (c.needs_upgrade) status = 'Появились Календарь и Почта — переподключи, чтобы их разрешить';
    const redo = c.broken || c.needs_upgrade;
    info.appendChild(h('div', 'conn-status small ' + (redo ? 'bad' : c.connected ? 'good' : 'muted'), status));
    row.appendChild(info);
    const btn = h('button', 'btn ' + (c.connected && !redo ? '' : 'primary'),
      redo ? 'Переподключить' : c.connected ? 'Отключить' : 'Подключить');
    btn.type = 'button';
    btn.addEventListener('click', async () => {
      btn.disabled = true;
      try {
        if (c.connected && !redo) {
          if (!confirm(`Отключить ${c.title}? Claude перестанет его видеть.`)) { btn.disabled = false; return; }
          await api(`api/connections/${c.key}/disconnect`, { method: 'POST' });
          openConnections();
        } else {
          const r = await api(`api/connections/${c.key}/start`, { method: 'POST' });
          location.href = r.url;
        }
      } catch (e) { toast(e.message); btn.disabled = false; }
    });
    row.appendChild(btn);
    list.appendChild(row);
  }
}

function closeConnections() {
  $('connections').hidden = true;
  if (location.hash === '#connections') history.replaceState(null, '', st.id ? '#' + st.id : location.pathname);
}
$('open-connections').addEventListener('click', () => { location.hash = 'connections'; });
$('conn-close').addEventListener('click', closeConnections);
$('connections').addEventListener('click', (e) => { if (e.target.id === 'connections') closeConnections(); });

// ---------- подсказки на пустом экране ----------

const STARTERS = [
  ['🌳', 'Исследовать родословную', 'Помоги исследовать историю моей семьи. Вот что я знаю: '],
  ['📜', 'Прочитать старый документ', 'Прочитай старый документ (прикреплю фото): что в нём написано, о ком и когда? '],
  ['⏰', 'Поставить напоминание', 'Напомни мне '],
  ['✍️', 'Помочь с текстом', 'Помоги написать '],
];
(function renderStarters() {
  const box = $('starters');
  for (const [icon, title, text] of STARTERS) {
    const b = h('button', 'starter');
    b.type = 'button';
    b.append(h('span', 'starter-icon', icon), h('span', null, title));
    b.addEventListener('click', () => {
      input.value = text;
      autosize();
      updateSend();
      input.focus();
      input.setSelectionRange(text.length, text.length);
    });
    box.appendChild(b);
  }
})();

// ---------- тема ----------

const THEMES = [['auto', '🌓 Тема: как в системе'], ['light', '☀️ Тема: светлая'], ['dark', '🌙 Тема: тёмная']];
function showTheme() {
  const cur = window.ccwTheme ? window.ccwTheme.get() : 'auto';
  $('theme-toggle').textContent = (THEMES.find(([k]) => k === cur) || THEMES[0])[1];
}
$('theme-toggle').addEventListener('click', () => {
  const cur = window.ccwTheme.get();
  const next = THEMES[(THEMES.findIndex(([k]) => k === cur) + 1) % THEMES.length][0];
  window.ccwTheme.set(next);
  showTheme();
});
showTheme();

// ---------- публикации ----------

async function openPublished() {
  closeSidebar();
  $('published').hidden = false;
  const list = $('pub-list');
  list.textContent = '';
  let items;
  try { items = await api('api/published'); } catch (e) { list.textContent = e.message; return; }
  if (!items.length) { list.appendChild(h('div', 'muted small', 'Пока ничего не опубликовано.')); return; }
  for (const p of items) {
    const row = h('div', 'conn');
    const info = h('div', 'conn-info');
    const link = h('a', 'conn-title', p.title || p.name);
    link.href = p.url; link.target = '_blank'; link.rel = 'noopener';
    info.appendChild(link);
    info.appendChild(h('div', 'conn-status small muted',
      `${new Date(p.updated * 1000).toLocaleDateString('ru', { day: 'numeric', month: 'short' })} · просмотров ${p.hits || 0}`));
    const copy = h('button', 'btn', 'Ссылка');
    copy.type = 'button';
    copy.addEventListener('click', async () => {
      try { await navigator.clipboard.writeText(p.url); toast('Ссылка скопирована'); } catch (_) { prompt('Ссылка:', p.url); }
    });
    const del = h('button', 'btn danger', 'Снять');
    del.type = 'button';
    del.addEventListener('click', async () => {
      if (!confirm(`Снять публикацию «${p.name}»? Ссылка перестанет открываться.`)) return;
      try { await api(`api/published/${p.token}`, { method: 'DELETE' }); openPublished(); } catch (e) { toast(e.message); }
    });
    const btns = h('div', 'pub-btns');
    btns.append(copy, del);
    row.append(info, btns);
    list.appendChild(row);
  }
}
$('open-published').addEventListener('click', openPublished);
$('pub-close').addEventListener('click', () => { $('published').hidden = true; });
$('published').addEventListener('click', (e) => { if (e.target.id === 'published') e.target.hidden = true; });

// ---------- файлы диалога (📁 справа сверху) ----------
// Всё, что ходы этого диалога создали или изменили в папке (и из веба, и из Telegram).
// Удалённые с диска пропадают сами; удалить/опубликовать можно только файл из этого списка.

let filesSeq = 0;

async function loadFiles() {
  const id = st.id;
  if (!id) return;
  const seq = ++filesSeq;
  try {
    const r = await api(`api/conversations/${encodeURIComponent(id)}/files`);
    if (seq === filesSeq && st.id === id) setFiles(r.files);
  } catch (_) { /* панель — не главное */ }
}

function humanSize(n) {
  if (n < 1024) return `${n} Б`;
  if (n < 1024 * 1024) return `${Math.round(n / 1024)} КБ`;
  return `${(n / 1024 / 1024).toFixed(1)} МБ`;
}

function setFiles(files) {
  st.files = files || [];
  $('files-btn').hidden = !st.files.length;
  $('files-count').textContent = st.files.length;
  if (!st.files.length) toggleFiles(false);
  const list = $('files-list');
  list.textContent = '';
  for (const f of st.files) list.appendChild(fileRow(f));
}

function fileRow(f) {
  const row = h('div', 'file-row');
  const info = h('div', 'file-row-info');
  const a = h('a', 'file-row-name', f.name);
  a.href = fileUrl(f.path);
  a.target = '_blank';
  a.title = f.rel;
  if (!IMG_RE.test(f.path)) a.setAttribute('download', f.name);
  const when = new Date(f.mtime * 1000).toLocaleString('ru', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
  const meta = h('div', 'small muted', `${humanSize(f.size)} · ${when}`);
  info.append(a, meta);
  if (f.url) {
    const pub = h('a', 'small file-row-pub', '🌐 ' + f.url.replace(/^https?:\/\//, ''));
    pub.href = f.url; pub.target = '_blank'; pub.rel = 'noopener';
    info.appendChild(pub);
  }
  const btns = h('div', 'file-row-btns');
  const dl = h('a', 'icon-btn', '⬇');
  dl.href = fileUrl(f.path); dl.title = 'Скачать'; dl.setAttribute('download', f.name);
  const share = h('button', 'icon-btn', '🔗');
  share.type = 'button';
  share.title = f.url ? 'Обновить публикацию и скопировать ссылку' : 'Опубликовать по ссылке';
  share.addEventListener('click', () => shareFile(f));
  const del = h('button', 'icon-btn danger', '🗑');
  del.type = 'button'; del.title = 'Удалить файл';
  del.addEventListener('click', () => deleteFile(f));
  btns.append(dl, share, del);
  row.append(info, btns);
  return row;
}

async function shareFile(f) {
  if (!f.url && !confirm(`Опубликовать «${f.name}»? Открыть сможет любой, у кого есть ссылка.`)) return;
  try {
    const r = await api(`api/conversations/${encodeURIComponent(st.id)}/files/publish`, { method: 'POST', body: { path: f.path } });
    try { await navigator.clipboard.writeText(r.url); toast(r.updated ? 'Обновлено, ссылка скопирована' : 'Опубликовано, ссылка скопирована'); }
    catch (_) { prompt('Ссылка:', r.url); }
    loadFiles();
  } catch (e) { toast(e.message); }
}

async function deleteFile(f) {
  if (!confirm(`Удалить файл «${f.name}» из папки? Вернуть его не получится.` +
    (f.url ? '\nОпубликованная копия по ссылке останется — её можно снять в «Публикациях».' : ''))) return;
  try {
    await api(`api/conversations/${encodeURIComponent(st.id)}/files?path=${encodeURIComponent(f.path)}`, { method: 'DELETE' });
    toast('Файл удалён');
    loadFiles();
  } catch (e) { toast(e.message); }
}

function toggleFiles(open) {
  const pop = $('files-pop');
  pop.hidden = !open;
  $('files-btn').setAttribute('aria-expanded', String(open));
  if (open) loadFiles();
}
$('files-btn').addEventListener('click', (e) => { e.stopPropagation(); toggleFiles($('files-pop').hidden); });
$('files-close').addEventListener('click', () => toggleFiles(false));
document.addEventListener('click', (e) => {
  if (!$('files-pop').hidden && !$('files-pop').contains(e.target)) toggleFiles(false);
});
document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !$('files-pop').hidden) toggleFiles(false); });

// ---------- переименование / удаление ----------

async function renameConv() {
  if (!st.id) return;
  const title = prompt('Название диалога (пусто — по первому сообщению):', $('title').textContent);
  if (title === null) return;
  try {
    const r = await api(`api/conversations/${encodeURIComponent(st.id)}`, { method: 'PATCH', body: { title } });
    $('title').textContent = r.title;
    refreshConvs();
  } catch (e) { toast(e.message); }
}
$('rename').addEventListener('click', renameConv);
$('title').addEventListener('click', renameConv);

$('delete').addEventListener('click', async () => {
  if (!st.id || !confirm('Удалить диалог? В боте он тоже пропадёт.')) return;
  try {
    await api(`api/conversations/${encodeURIComponent(st.id)}`, { method: 'DELETE' });
    location.hash = '';
    refreshConvs();
  } catch (e) { toast(e.message); }
});

$('logout').addEventListener('click', async () => {
  try { await api('api/logout', { method: 'POST' }); } catch (_) { /* всё равно на вход */ }
  st.me = null;
  showLogin();
});

// ---------- просмотр картинок ----------
// Любая ссылка на картинку из папки (api/file?path=….png) открывается не во вкладке, а в окне
// поверх страницы; ←/→ и свайп листают картинки того же места (лента диалога или «Файлы
// диалога»). Ctrl/⌘-клик — по-старому в новой вкладке. «Назад» на телефоне закрывает окно.

const viewer = { list: [], i: 0, pushed: false };

function imagePathOf(href) {
  try {
    const u = new URL(href, location.href);
    if (!u.pathname.endsWith('/api/file')) return null;
    const p = u.searchParams.get('path');
    return p && IMG_RE.test(p) ? p : null;
  } catch (_) { return null; }
}

document.addEventListener('click', (e) => {
  if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
  const a = e.target.closest('a[href]');
  if (!a || a.hasAttribute('download') || a.closest('#viewer')) return;
  const path = imagePathOf(a.getAttribute('href'));
  if (!path) return;
  e.preventDefault();
  // галерея — все картинки того же места, по порядку и без повторов
  const scope = a.closest('#thread, #files-list') || document;
  const list = [];
  for (const x of scope.querySelectorAll('a[href]')) {
    const p = !x.hasAttribute('download') && imagePathOf(x.getAttribute('href'));
    if (p && !list.includes(p)) list.push(p);
  }
  openViewer(list.length ? list : [path], Math.max(0, list.indexOf(path)));
});

function openViewer(list, i) {
  viewer.list = list;
  $('viewer').hidden = false;
  document.body.classList.add('viewer-open');
  if (!viewer.pushed) { history.pushState({ viewer: true }, ''); viewer.pushed = true; }
  showViewerImage(i);
  $('viewer').focus({ preventScroll: true });  // клавиши — окну, без рамки фокуса на кнопке
}

function closeViewer(fromHistory) {
  if ($('viewer').hidden) return;
  $('viewer').hidden = true;
  $('viewer').classList.remove('zoomed');
  $('viewer-img').removeAttribute('src');
  document.body.classList.remove('viewer-open');
  if (viewer.pushed) { viewer.pushed = false; if (!fromHistory) history.back(); }
}
window.addEventListener('popstate', () => { if (viewer.pushed) { viewer.pushed = false; closeViewer(true); } });

function showViewerImage(i) {
  const n = viewer.list.length;
  viewer.i = (i + n) % n;
  const path = viewer.list[viewer.i];
  const name = path.split('/').pop();
  const img = $('viewer-img');
  $('viewer').classList.remove('zoomed', 'zoomable');
  $('viewer-error').hidden = true;
  $('viewer-spin').hidden = false;
  img.hidden = true;
  img.alt = name;
  img.onload = () => {
    $('viewer-spin').hidden = true;
    img.hidden = false;
    markZoomable();
  };
  img.onerror = () => { $('viewer-spin').hidden = true; $('viewer-error').hidden = false; };
  img.src = fileUrl(path);
  $('viewer-name').textContent = name;
  $('viewer-name').title = path;
  $('viewer-count').textContent = n > 1 ? `${viewer.i + 1} / ${n}` : '';
  $('viewer-open').href = fileUrl(path);
  $('viewer-dl').href = fileUrl(path);
  $('viewer-dl').setAttribute('download', name);
  $('viewer-prev').hidden = $('viewer-next').hidden = n < 2;
  for (const d of [-1, 1]) if (n > 1) new Image().src = fileUrl(viewer.list[(viewer.i + d + n) % n]);  // соседей заранее
}

// увеличивать есть смысл, только если картинка ужата под экран
function markZoomable() {
  const img = $('viewer-img'), v = $('viewer');
  if (v.classList.contains('zoomed')) return;
  v.classList.toggle('zoomable', img.naturalWidth > img.clientWidth + 1 || img.naturalHeight > img.clientHeight + 1);
}
window.addEventListener('resize', () => { if (!$('viewer').hidden) markZoomable(); });

$('viewer-close').addEventListener('click', () => closeViewer());
$('viewer-prev').addEventListener('click', () => showViewerImage(viewer.i - 1));
$('viewer-next').addEventListener('click', () => showViewerImage(viewer.i + 1));
// щелчок мимо картинки — закрыть; по картинке — крупно/вписать (к точке щелчка)
$('viewer-stage').addEventListener('click', (e) => {
  const img = $('viewer-img');
  if (e.target !== img) { if (!e.target.closest('.viewer-error')) closeViewer(); return; }
  const v = $('viewer');
  markZoomable();
  if (!v.classList.contains('zoomable') && !v.classList.contains('zoomed')) return;
  const r = img.getBoundingClientRect();
  const fx = (e.clientX - r.left) / r.width, fy = (e.clientY - r.top) / r.height;
  v.classList.toggle('zoomed');
  if (v.classList.contains('zoomed')) {
    const stage = $('viewer-stage');
    stage.scrollLeft = fx * img.naturalWidth - stage.clientWidth / 2;
    stage.scrollTop = fy * img.naturalHeight - stage.clientHeight / 2;
  }
});
window.addEventListener('keydown', (e) => {
  if ($('viewer').hidden) return;
  if (e.key === 'Escape') { e.stopPropagation(); e.preventDefault(); closeViewer(); }
  else if (e.key === 'ArrowLeft') { e.preventDefault(); showViewerImage(viewer.i - 1); }
  else if (e.key === 'ArrowRight') { e.preventDefault(); showViewerImage(viewer.i + 1); }
}, true);
// свайп: влево/вправо — листать, вниз — закрыть (если не увеличено)
(function viewerSwipe() {
  let x0 = null, y0 = 0;
  const stage = $('viewer-stage');
  stage.addEventListener('touchstart', (e) => {
    if (e.touches.length !== 1 || $('viewer').classList.contains('zoomed')) { x0 = null; return; }
    x0 = e.touches[0].clientX; y0 = e.touches[0].clientY;
  }, { passive: true });
  stage.addEventListener('touchend', (e) => {
    if (x0 === null) return;
    const dx = e.changedTouches[0].clientX - x0, dy = e.changedTouches[0].clientY - y0;
    x0 = null;
    if (Math.abs(dx) > 50 && Math.abs(dx) > Math.abs(dy) * 1.5 && viewer.list.length > 1) showViewerImage(viewer.i + (dx < 0 ? 1 : -1));
    else if (dy > 90 && Math.abs(dy) > Math.abs(dx) * 1.5) closeViewer();
  });
})();

// ---------- боковая панель, прокрутка, тосты ----------

function closeSidebar() { document.body.classList.remove('sidebar-open'); }

// Ширина панели диалогов (на компьютере): тянуть за правый край, двойной щелчок — как было
(function sidebarResizer() {
  const KEY = 'sidebarWidth';
  const root = document.documentElement;
  const clamp = (w) => Math.round(Math.max(200, Math.min(w, 600, window.innerWidth * 0.6)));
  const saved = parseInt(localStorage.getItem(KEY), 10);
  if (saved) root.style.setProperty('--side-w', clamp(saved) + 'px');
  const handle = $('side-resizer');
  const side = $('sidebar');
  handle.addEventListener('pointerdown', (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    handle.setPointerCapture(e.pointerId);
    document.body.classList.add('resizing');
    const left = side.getBoundingClientRect().left;
    const move = (ev) => root.style.setProperty('--side-w', clamp(ev.clientX - left) + 'px');
    const up = () => {
      handle.removeEventListener('pointermove', move);
      document.body.classList.remove('resizing');
      localStorage.setItem(KEY, parseInt(side.getBoundingClientRect().width, 10));
    };
    handle.addEventListener('pointermove', move);
    handle.addEventListener('pointerup', up, { once: true });
    handle.addEventListener('pointercancel', up, { once: true });
  });
  handle.addEventListener('dblclick', () => { root.style.removeProperty('--side-w'); localStorage.removeItem(KEY); });
})();
$('sidebar-open').addEventListener('click', () => document.body.classList.add('sidebar-open'));
$('sidebar-close').addEventListener('click', closeSidebar);
$('scrim').addEventListener('click', closeSidebar);

const scroller = $('scroll');
scroller.addEventListener('scroll', () => {
  const gap = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight;
  st.stick = gap < 80;
  $('to-bottom').hidden = st.stick;
});
$('to-bottom').addEventListener('click', () => { st.stick = true; scrollDown(true); });

function scrollDown(force) {
  if (force || st.stick) scroller.scrollTop = scroller.scrollHeight;
}

let toastEl = null;
function toast(text) {
  if (!toastEl) { toastEl = h('div', 'toast'); document.body.appendChild(toastEl); }
  toastEl.textContent = text;
  toastEl.classList.add('show');
  clearTimeout(toastEl._t);
  toastEl._t = setTimeout(() => toastEl.classList.remove('show'), 3500);
}

// ---------- Markdown (свой, маленький; всё экранируется до разметки) ----------

function md(src) {
  const lines = String(src || '').replace(/\r\n?/g, '\n').split('\n');
  const out = [];
  let i = 0;
  let para = [];
  const flush = () => { if (para.length) { out.push('<p>' + inline(para.join('\n')).replace(/\n/g, '<br>') + '</p>'); para = []; } };
  while (i < lines.length) {
    const line = lines[i];
    const fence = line.match(/^\s*(```+|~~~+)\s*([\w+#.-]*)/);
    if (fence) {
      flush();
      const mark = fence[1];
      const body = [];
      i++;
      while (i < lines.length && !lines[i].trim().startsWith(mark)) body.push(lines[i++]);
      i++;
      out.push(`<div class="code"><div class="code-head"><span>${esc(fence[2] || 'код')}</span><button type="button" class="code-copy">Копировать</button></div><pre><code>${esc(body.join('\n'))}</code></pre></div>`);
      continue;
    }
    if (!line.trim()) { flush(); i++; continue; }
    const hd = line.match(/^(#{1,6})\s+(.*)$/);
    if (hd) { flush(); const n = Math.min(hd[1].length + 1, 6); out.push(`<h${n}>${inline(hd[2])}</h${n}>`); i++; continue; }
    if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(line)) { flush(); out.push('<hr>'); i++; continue; }
    if (/^\s*>/.test(line)) {
      flush();
      const q = [];
      while (i < lines.length && /^\s*>/.test(lines[i])) q.push(lines[i++].replace(/^\s*>\s?/, ''));
      out.push('<blockquote>' + md(q.join('\n')) + '</blockquote>');
      continue;
    }
    if (/^\s*\|.*\|\s*$/.test(line) && i + 1 < lines.length && /^\s*\|?\s*:?-{2,}/.test(lines[i + 1])) {
      flush();
      const cells = (l) => l.trim().replace(/^\||\|$/g, '').split('|').map((c) => c.trim());
      const head = cells(line);
      i += 2;
      let t = '<div class="table"><table><thead><tr>' + head.map((c) => `<th>${inline(c)}</th>`).join('') + '</tr></thead><tbody>';
      while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) t += '<tr>' + cells(lines[i++]).map((c) => `<td>${inline(c)}</td>`).join('') + '</tr>';
      out.push(t + '</tbody></table></div>');
      continue;
    }
    const li = line.match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/);
    if (li) {
      flush();
      const ordered = /\d/.test(li[2]);
      const items = [];
      while (i < lines.length) {
        const m = lines[i].match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/);
        if (m && m[1].length <= li[1].length + 1) { items.push([m[3]]); i++; continue; }
        if (items.length && lines[i].trim() && /^\s{2,}/.test(lines[i])) { items[items.length - 1].push(lines[i].replace(/^\s{2,4}/, '')); i++; continue; }
        break;
      }
      const tag = ordered ? 'ol' : 'ul';
      const start = ordered ? parseInt(li[2], 10) : 1;
      out.push(`<${tag}${ordered && start !== 1 ? ` start="${start}"` : ''}>` + items.map((it) => {
        const nested = it.length > 1 ? md(it.slice(1).join('\n')) : '';
        let first = inline(it[0]);
        first = first.replace(/^\[( |x)\]\s/i, (_, x) => (x.trim() ? '☑ ' : '☐ '));
        return `<li>${first}${nested}</li>`;
      }).join('') + `</${tag}>`);
      continue;
    }
    para.push(line);
    i++;
  }
  flush();
  return out.join('');
}

// Ссылки: http(s)://… где угодно (не только после пробела) и адреса нашего сайта без схемы.
// Текст уже экранирован esc(): кавычки он не трогает, поэтому они в URL не входят.
const URL_RE = /(https?:\/\/|\ba-maksimov\.me\/)[^\s<>"'«»“”]*[^\s<>"'«»“”.,;:!?)\]]/g;
const anchor = (url, text) => `<a href="${url.startsWith('http') ? url : 'https://' + url}" target="_blank" rel="noopener noreferrer">${text || url}</a>`;

// Для уже экранированного обычного текста (сообщения пользователя).
function linkify(escaped) {
  return escaped.replace(URL_RE, (u) => anchor(u));
}

function inline(s) {
  // код и ссылки прячем в заглушки, пока работает разметка: иначе «_» и «*» из адреса
  // превращались в курсив прямо внутри href
  const keep = [];
  const stash = (html) => { keep.push(html); return `\u0000${keep.length - 1}\u0000`; };
  let t = esc(s).replace(/`([^`\n]+)`/g, (_, c) => {
    const m = c.match(/^(https?:\/\/|a-maksimov\.me\/)\S+$/);
    return stash(m ? `<code>${anchor(c)}</code>` : `<code>${c}</code>`);
  });
  // ![подпись](/абсолютный/путь.png) — картинка из папки; внешние адреса не грузим
  t = t.replace(MD_IMG_RE, (all, alt, p) => {
    if (!p.startsWith('/') || !IMG_RE.test(p)) return all;
    const raw = p.replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
    const url = fileUrl(raw);
    return stash(`<a class="md-img" href="${url}" target="_blank"><img src="${url}" alt="${alt}" loading="lazy"></a>`);
  });
  t = t.replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, (_, txt, url) => stash(anchor(url, txt)));
  t = t.replace(URL_RE, (u) => stash(anchor(u)));
  t = t.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>').replace(/__([^_\n]+)__/g, '<strong>$1</strong>');
  t = t.replace(/(^|[^*\w])\*([^*\n]+)\*(?!\w)/g, '$1<em>$2</em>').replace(/(^|[^_\w])_([^_\n]+)_(?!\w)/g, '$1<em>$2</em>');
  t = t.replace(/~~([^~\n]+)~~/g, '<del>$1</del>');
  return t.replace(/\u0000(\d+)\u0000/g, (_, n) => keep[n]);
}

$('thread').addEventListener('click', (e) => {
  const btn = e.target.closest('.code-copy');
  if (!btn) return;
  const code = btn.closest('.code').querySelector('code').textContent;
  navigator.clipboard.writeText(code).then(() => {
    btn.textContent = 'Скопировано';
    setTimeout(() => { btn.textContent = 'Копировать'; }, 1500);
  });
});

boot();
