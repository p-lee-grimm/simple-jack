'use strict';
// Страница «Использование» (только владелец): окна лимита, расход по дням × людям, итоги.
// Цвета — категориальная палитра dataviz (проверена валидатором для обеих тем),
// закреплены за человеком по порядку в списке, а не по рангу.

(function () {
  const NS = 'http://www.w3.org/2000/svg';
  const svg = (tag, attrs) => {
    const el = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs || {})) el.setAttribute(k, v);
    return el;
  };
  const el = (tag, cls, text) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  };
  const fmtTokens = (n) => n >= 1e6 ? (n / 1e6).toFixed(n >= 1e7 ? 0 : 1) + ' млн'
    : n >= 1e3 ? Math.round(n / 1e3) + ' тыс' : String(Math.round(n));
  const fmtUsd = (n) => '$' + (n >= 10 ? n.toFixed(0) : n.toFixed(2));
  const WIN = { five_hour: 'Окно 5 часов', seven_day: 'Окно 7 дней', seven_day_opus: '7 дней, Opus', seven_day_sonnet: '7 дней, Sonnet' };
  let metric = 'tokens';
  let data = null;

  function left(ts) {
    const s = Math.max(0, ts - Date.now() / 1000);
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
    if (h >= 48) return `${Math.floor(h / 24)} д ${h % 24} ч`;
    return h ? `${h} ч ${m} мин` : `${m} мин`;
  }

  async function open() {
    document.body.classList.remove('sidebar-open');
    document.getElementById('usage').hidden = false;
    const body = document.getElementById('usage-body');
    body.textContent = 'Загружаю…';
    try {
      const r = await fetch('api/usage?days=30', { credentials: 'same-origin' });
      if (!r.ok) throw new Error('Ошибка ' + r.status);
      data = await r.json();
    } catch (e) { body.textContent = e.message; return; }
    render();
  }

  function render() {
    const body = document.getElementById('usage-body');
    body.textContent = '';
    // окна лимита — плашки с полосой загрузки
    const tiles = el('div', 'u-tiles');
    const wins = Object.entries(data.windows);
    if (!wins.length) tiles.appendChild(el('div', 'muted small', 'Загрузку окон Claude сообщает в начале ответа — появится после первого сообщения.'));
    for (const [name, w] of wins) {
      const t = el('div', 'u-tile');
      t.appendChild(el('div', 'u-tile-label', WIN[name] || name));
      t.appendChild(el('div', 'u-tile-value', Math.round(w.utilization * 100) + '%'));
      const bar = el('div', 'u-meter');
      const fill = el('div', 'u-meter-fill');
      fill.style.width = Math.min(100, w.utilization * 100) + '%';
      bar.appendChild(fill);
      if (name === 'five_hour') {
        const mark = el('div', 'u-meter-mark');
        mark.style.left = data.stop_at * 100 + '%';
        mark.title = 'Здесь гости останавливаются';
        bar.appendChild(mark);
      }
      t.appendChild(bar);
      let note = 'сброс через ' + left(w.resets_at);
      if (name === 'five_hour' && w.utilization >= data.stop_at) note = '⏸ гости на паузе · ' + note;
      t.appendChild(el('div', 'u-tile-note small muted', note));
      tiles.appendChild(t);
    }
    body.appendChild(tiles);

    // переключатель меры
    const head = el('div', 'u-chart-head');
    head.appendChild(el('div', 'u-chart-title', metric === 'tokens' ? 'Токены по дням, 30 дней' : 'Стоимость по ценам API, 30 дней'));
    const sel = document.createElement('select');
    sel.className = 'u-select';
    for (const [v, l] of [['tokens', 'Токены'], ['cost', 'Стоимость ($)']]) {
      const o = el('option', null, l); o.value = v; sel.appendChild(o);
    }
    sel.value = metric;
    sel.addEventListener('change', () => { metric = sel.value; render(); });
    head.appendChild(sel);
    body.appendChild(head);
    if (metric === 'cost') body.appendChild(el('div', 'muted small', 'Подписка денег за это не списывает — это мера «веса» запросов: сколько бы это стоило через API.'));

    const users = data.users;
    // легенда — всегда при ≥2 сериях; цвет следует за человеком
    if (users.length > 1) {
      const lg = el('div', 'u-legend');
      users.forEach((u, i) => {
        const it = el('span', 'u-legend-item');
        const sw = el('span', 'u-swatch'); sw.style.background = `var(--series-${(i % 5) + 1})`;
        it.append(sw, document.createTextNode((data.labels[u] || u)));
        lg.appendChild(it);
      });
      body.appendChild(lg);
    }
    body.appendChild(chart(users));
    body.appendChild(table(users));
  }

  function chart(users) {
    const wrap = el('div', 'u-chart');
    const W = 680, H = 220, L = 52, R = 8, T = 10, B = 26;
    const days = data.days;
    const val = (d, u) => metric === 'tokens' ? data.daily[d][u].tokens : data.daily[d][u].cost;
    const totals = days.map((d) => users.reduce((s, u) => s + val(d, u), 0));
    const max = Math.max(...totals, metric === 'tokens' ? 1000 : 0.01);
    // «красивый» шаг сетки: 4 деления по 1/2/2.5/5·10^k
    const raw = max / 4;
    const pow = Math.pow(10, Math.floor(Math.log10(raw)));
    const top = 4 * [1, 2, 2.5, 5, 10].map((m) => m * pow).find((v) => v >= raw);
    const s = svg('svg', { viewBox: `0 0 ${W} ${H}`, class: 'u-svg', role: 'img',
      'aria-label': 'Расход по дням, столбцы по людям' });
    const y = (v) => T + (H - T - B) * (1 - v / top);
    for (let i = 0; i <= 4; i++) {
      const v = top * i / 4;
      s.appendChild(svg('line', { x1: L, x2: W - R, y1: y(v), y2: y(v), class: i ? 'u-grid' : 'u-axis' }));
      const t = svg('text', { x: L - 6, y: y(v) + 4, 'text-anchor': 'end', class: 'u-tick' });
      t.textContent = metric === 'tokens' ? fmtTokens(v) : fmtUsd(v);
      s.appendChild(t);
    }
    const step = (W - L - R) / days.length;
    const bw = Math.max(4, step - 4);
    const tip = el('div', 'u-tip'); tip.hidden = true;
    days.forEach((d, di) => {
      const x = L + di * step + (step - bw) / 2;
      let acc = 0;
      const segs = users.map((u, ui) => ({ u, ui, v: val(d, u) })).filter((q) => q.v > 0);
      segs.forEach((q, k) => {
        const y0 = y(acc), y1 = y(acc + q.v);
        acc += q.v;
        const h = Math.max(1, y0 - y1 - (k ? 2 : 0)); // 2px зазор цвета фона между сегментами
        const isTop = k === segs.length - 1;
        const r = isTop ? Math.min(4, bw / 2, h) : 0;
        const path = r
          ? `M${x},${y1 + h} V${y1 + r} Q${x},${y1} ${x + r},${y1} H${x + bw - r} Q${x + bw},${y1} ${x + bw},${y1 + r} V${y1 + h} Z`
          : `M${x},${y1 + h} V${y1} H${x + bw} V${y1 + h} Z`;
        s.appendChild(svg('path', { d: path, fill: `var(--series-${(q.ui % 5) + 1})` }));
      });
      if (di % 5 === (days.length - 1) % 5) {
        const t = svg('text', { x: x + bw / 2, y: H - 8, 'text-anchor': 'middle', class: 'u-tick' });
        const dt = new Date(d + 'T12:00:00');
        t.textContent = dt.toLocaleDateString('ru', { day: 'numeric', month: 'short' });
        s.appendChild(t);
      }
      // зона наведения шире столбца — на всю колонку
      const hit = svg('rect', { x: L + di * step, y: T, width: step, height: H - T - B, class: 'u-hit' });
      const show = () => {
        tip.textContent = '';
        const dt = new Date(d + 'T12:00:00');
        tip.appendChild(el('div', 'u-tip-title', dt.toLocaleDateString('ru', { weekday: 'short', day: 'numeric', month: 'long' })));
        users.forEach((u, ui) => {
          const c = data.daily[d][u];
          if (!c.turns) return;
          const row = el('div', 'u-tip-row');
          const sw = el('span', 'u-swatch'); sw.style.background = `var(--series-${(ui % 5) + 1})`;
          row.append(sw, el('span', null, (data.labels[u] || u)), el('b', null,
            metric === 'tokens' ? fmtTokens(c.tokens) : fmtUsd(c.cost)), el('span', 'muted', `${c.turns} отв.`));
          tip.appendChild(row);
        });
        if (!totals[di]) tip.appendChild(el('div', 'muted', 'Ничего'));
        tip.hidden = false;
        const pct = (L + di * step + step / 2) / W;
        tip.style.left = pct * 100 + '%';
        tip.style.transform = pct > 0.6 ? 'translateX(calc(-100% - 12px))' : 'translateX(12px)';
      };
      hit.addEventListener('mouseenter', show);
      hit.addEventListener('click', show);
      hit.addEventListener('mouseleave', () => { tip.hidden = true; });
      s.appendChild(hit);
    });
    wrap.append(s, tip);
    return wrap;
  }

  function table(users) {
    const t = el('table', 'u-table');
    const head = el('tr');
    for (const c of ['Кто', 'Ответов', 'Токены', 'Из кэша', 'Стоимость API']) head.appendChild(el('th', null, c));
    t.appendChild(el('thead')).appendChild(head);
    const tb = el('tbody');
    let all = { turns: 0, tokens: 0, cache_r: 0, cost: 0 };
    users.forEach((u, i) => {
      const x = data.totals[u];
      const tr = el('tr');
      const who = el('td');
      const sw = el('span', 'u-swatch'); sw.style.background = `var(--series-${(i % 5) + 1})`;
      who.append(sw, document.createTextNode(' ' + (data.labels[u] || u)));
      tr.append(who, el('td', null, x.turns), el('td', null, fmtTokens(x.tokens)), el('td', null, fmtTokens(x.cache_r)), el('td', null, fmtUsd(x.cost)));
      tb.appendChild(tr);
      for (const k in all) all[k] += x[k];
    });
    if (users.length > 1) {
      const tr = el('tr', 'u-total');
      tr.append(el('td', null, 'Всего'), el('td', null, all.turns), el('td', null, fmtTokens(all.tokens)), el('td', null, fmtTokens(all.cache_r)), el('td', null, fmtUsd(all.cost)));
      tb.appendChild(tr);
    }
    if (!users.length) {
      const tr = el('tr'); const td = el('td', 'muted', 'Пока пусто — учёт начался с этой версии бота.'); td.colSpan = 5;
      tr.appendChild(td); tb.appendChild(tr);
    }
    t.appendChild(tb);
    const w = el('div', 'table u-table-wrap');
    w.appendChild(t);
    const note = el('div', 'muted small', 'Токены = вход + выход + запись в кэш. «Из кэша» — повторно прочитанный контекст: он дешёвый, но его много.');
    const box = el('div');
    box.append(w, note);
    return box;
  }

  window.openUsage = open;
  document.getElementById('usage-close').addEventListener('click', () => { document.getElementById('usage').hidden = true; });
  document.getElementById('usage').addEventListener('click', (e) => { if (e.target.id === 'usage') e.target.hidden = true; });
  document.getElementById('open-usage').addEventListener('click', open);
})();
