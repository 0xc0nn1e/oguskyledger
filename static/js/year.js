// /year/<年>/ page JS：fetch /api/year/<年>（每日預先計好嘅 JSON）然後畫。
// base.html 已經定咗 T / LANG / esc / pad（裸名）；YEAR / YEARS 由 year.html 嘅 inline script 定。

const $ = (id) => document.getElementById(id);
const fmt = (n) => Number(n || 0).toLocaleString('en-US');
const fmtK = (n) => (n >= 10000 ? Math.round(n / 1000) + 'k' : fmt(n));
const NONE = '<div class="loading">— —</div>';

// T[key] 入面嘅 {名} 換做數值（數值全部係數字、日期或者已經 esc 咗嘅字）
function tpl(key, vars) {
  return Object.entries(vars).reduce((s, [k, v]) => s.replaceAll(`{${k}}`, v), T[key] || '');
}
function acLink(o) {
  const hex = String(o.icao || '').toUpperCase();
  return `<a href="/aircraft/${esc(o.icao)}/" title="${esc(hex)}">${esc(o.registration || hex)}</a>`;
}
function tile(lbl, valHTML, subHTML) {
  return `<div class="stat-big">
    <div class="lbl">${esc(lbl || '')}</div>
    <div class="val">${valHTML}</div>
    <div class="sub">${subHTML || ''}</div>
  </div>`;
}
function duration(secs) {
  secs = Math.max(0, Math.round(secs));
  const h = Math.floor(secs / 3600), m = Math.floor((secs % 3600) / 60);
  return h ? `${h}h ${pad(m)}m` : `${m}m`;
}
function jstStamp(iso) {
  const d = new Date(iso);
  if (!iso || isNaN(d)) return '';
  const j = new Date(d.getTime() + 9 * 3600 * 1000);
  return `${j.getUTCFullYear()}-${pad(j.getUTCMonth() + 1)}-${pad(j.getUTCDate())} ${pad(j.getUTCHours())}:${pad(j.getUTCMinutes())}`;
}
const U = { p: () => T.year_unit_passes || '', a: () => T.year_unit_aircraft || '', d: () => T.year_unit_days || '' };
// 頁面已經講明邊一年，日期淨係寫月日（7月22日 / JUL 22）
function md(day) {
  const m = Number(String(day).slice(5, 7)), dd = Number(String(day).slice(8, 10));
  const name = (T.stats_calendar_months || [])[m - 1];
  if (!name || !dd) return String(day || '');
  return LANG === 'en' ? `${name} ${dd}` : `${name}${dd}日`;
}

function renderHeading(d) {
  $('year-heading').textContent = tpl('year_heading', { y: d.year });
  const p = d.period;
  const parts = [tpl('year_note_period', { from: p.from, to: p.to, days: p.days })];
  if (p.partial) parts.push(tpl('year_note_partial', { since: p.data_since }));
  parts.push(d.final ? T.year_note_final : T.year_note_running);
  $('year-note').textContent = parts.filter(Boolean).join(' ');
  const stamp = jstStamp(d.generated_at);
  if (stamp) {
    $('year-updated').textContent = `${T.year_updated || ''} · ${stamp} JST`;
    $('year-updated').hidden = false;
  }
}

function renderSwitch() {
  const others = (YEARS || []).filter((y) => y !== YEAR).sort((a, b) => b - a);
  if (!others.length) return;
  $('year-switch').innerHTML = `<span>${esc(T.year_other || '')}</span>`
    + others.map((y) => `<a href="/year/${Number(y)}/">${Number(y)}</a>`).join('');
  $('year-switch').hidden = false;
}

function renderTiles(d) {
  const t = d.totals;
  $('year-tiles').innerHTML = [
    [T.year_t_passes, t.passes], [T.year_t_aircraft, t.aircraft], [T.year_t_days, d.period.days],
    [T.year_t_types, t.types], [T.year_t_airlines, t.airlines], [T.year_t_countries, t.countries],
  ].map(([lbl, n]) => tile(lbl, fmt(n), '')).join('');
}

function renderRecords(d) {
  const r = d.records || {}, tiles = [];
  const who = (o) => `${acLink(o)}${o.type ? ' · ' + esc(o.type) : ''}`;
  const busiest = (d.busiest_days || [])[0];
  if (busiest) {
    tiles.push(tile(T.stats_rec_busiest_day, esc(md(busiest.date)),
      `${fmt(busiest.passes)} ${esc(U.p())} · ${fmt(busiest.aircraft)} ${esc(U.a())}`));
  }
  const most = (d.most_aircraft_days || [])[0];
  if (most) {
    tiles.push(tile(T.year_rec_most_aircraft, esc(md(most.date)),
      `${fmt(most.aircraft)} ${esc(U.a())} · ${fmt(most.passes)} ${esc(U.p())}`));
  }
  const rg = d.range || {};
  if (rg.available && rg.farthest) {
    tiles.push(tile(T.year_rec_farthest, esc(tpl('year_km', { km: fmt(rg.farthest.km) })),
      `${who(rg.farthest)} · ${esc(md(rg.farthest.date))}`));
  }
  if (r.highest) {
    tiles.push(tile(T.year_rec_highest, `${fmt(r.highest.alt_ft)} ft`,
      `${who(r.highest)} · ${esc(md(r.highest.date))}${r.highest.alt_capped ? ' · ' + esc(T.year_alt_cap || '') : ''}`));
  }
  if (r.fastest) {
    tiles.push(tile(T.stats_rec_fastest, `${fmt(Math.round(r.fastest.gs_kt))} kt`,
      `${who(r.fastest)} · ${esc(md(r.fastest.date))}`));
  }
  if (r.longest) {
    tiles.push(tile(T.stats_rec_longest, duration(r.longest.seconds), `${who(r.longest)} · ${esc(md(r.longest.date))}`));
  }
  const h = d.helicopters || {};
  if (h.best_day) {
    tiles.push(tile(T.year_rec_heli_day, esc(md(h.best_day.date)),
      `${fmt(h.best_day.aircraft)} ${esc(U.a())} · ${esc(tpl('year_heli_sum', { n: fmt(h.aircraft), p: fmt(h.passes) }))}`));
  }
  if (r.first_pass) {
    const at = jstStamp(r.first_pass.at);       // 'YYYY-MM-DD HH:MM'（JST）
    tiles.push(tile(T.year_rec_first, acLink(r.first_pass),
      `${esc(r.first_pass.flight || r.first_pass.type || '')} · ${esc(md(at.slice(0, 10)))} ${esc(at.slice(11))}`));
  }
  $('year-records').innerHTML = tiles.join('') || NONE;
}

function bars(id, items) {
  // items: [{label, value, text, tip}]
  const max = Math.max(1, ...items.map((i) => i.value));
  $(id).innerHTML = items.map((i) => `<div class="bar-wrap" title="${esc(i.tip || '')}">
      <div class="val">${esc(i.text)}</div>
      <div class="bar-area"><div class="bar" style="height:${(i.value / max * 100).toFixed(1)}%"></div></div>
      <div class="day">${esc(i.label)}</div>
    </div>`).join('');
}

function renderMonths(d) {
  const byMonth = Object.fromEntries((d.months || []).map((m) => [m.month, m]));
  const names = T.stats_calendar_months || [];
  const items = [];
  for (let i = 1; i <= 12; i++) {
    const m = byMonth[`${d.year}-${pad(i)}`];
    items.push({
      label: names[i - 1] || String(i),
      value: m ? m.passes : 0,
      text: m ? fmtK(m.passes) : '',
      tip: m ? tpl('year_month_tip', { p: fmt(m.passes), a: fmt(m.aircraft), n: fmt(m.new_aircraft), d: m.days }) : '',
    });
  }
  bars('year-months', items);
}

// 全年日曆（GitHub 式，同 /stats 嗰個一樣嘅格），範圍固定係嗰年 1 月 1 日至 12 月 31 日
function renderCalendar(d) {
  const cal = d.calendar || [];
  if (!cal.length) { $('year-calendar').innerHTML = NONE; return; }
  const counts = {}; let max = 1;
  for (const c of cal) { const n = Number(c.count) || 0; counts[c.date] = n; if (n > max) max = n; }
  const start = Date.UTC(d.year, 0, 1), end = Date.UTC(d.year, 11, 31);
  const lead = (new Date(start).getUTCDay() + 6) % 7;          // 星期一起頭，1 月 1 日之前留空
  const wds = T.stats_heatmap_wd || ['MON', 'TUE', 'WED', 'THU', 'FRI', 'SAT', 'SUN'];
  const mons = T.stats_calendar_months || [];
  const cells = [], monLabels = [];
  let lastMon = -1, idx = 0;
  for (let i = 0; i < lead; i++, idx++) {
    cells.push('<div class="cal-cell cal-pad"></div>');
    if (idx % 7 === 0) monLabels.push('<div class="cal-month"></div>');
  }
  for (let cur = start; cur <= end; cur += 86400000, idx++) {
    const day = new Date(cur);
    const key = `${day.getUTCFullYear()}-${pad(day.getUTCMonth() + 1)}-${pad(day.getUTCDate())}`;
    const v = counts[key] || 0;
    const alpha = v ? (0.12 + (v / max) * 0.78).toFixed(3) : 0;
    cells.push(`<div class="cal-cell" style="background:rgba(127,255,212,${alpha})" title="${key} · ${v}"></div>`);
    if (idx % 7 === 0) {
      const mo = day.getUTCMonth();
      monLabels.push(`<div class="cal-month">${mo !== lastMon ? esc(mons[mo] || mo + 1) : ''}</div>`);
      lastMon = mo;
    }
  }
  const wdStrip = wds.map((w, i) => `<span>${i % 2 === 0 ? esc(w) : ''}</span>`).join('');
  const wrap = $('year-calendar');
  wrap.innerHTML =
    `<div class="cal-months">${monLabels.join('')}</div>`
    + `<div class="cal-body"><div class="cal-wd">${wdStrip}</div><div class="cal-grid">${cells.join('')}</div></div>`
    + `<div class="cal-cap">${esc(cal[0].date)} → ${esc(cal[cal.length - 1].date)} · max ${fmt(max)}</div>`;
  // 窄畫面要橫向捲：年頭未有資料嘅月份唔好霸住第一屏，捲到第一日有資料嗰度
  const firstCell = wrap.querySelector(`.cal-cell[title^="${cal[0].date}"]`);
  const scroller = wrap.parentElement;
  if (firstCell && scroller.scrollWidth > scroller.clientWidth) {
    scroller.scrollLeft = Math.max(0, firstCell.offsetLeft - 60);
  }
}

// 機榜：# | 註冊號 | 機型 | 航空公司 | 班次 | 日數
function renderAircraftList(id, items) {
  if (!items || !items.length) { $(id).innerHTML = NONE; return; }
  const cols = `<div class="cols"><div class="r">${esc(T.stats_col_rank)}</div><div>${esc(T.discover_col_reg)}</div>
    <div class="type">${esc(T.discover_col_type)}</div><div class="op">${esc(T.discover_col_op)}</div>
    <div class="c">${esc(T.stats_col_aircraft)}</div><div class="c">${esc(T.year_col_days)}</div></div>`;
  $(id).innerHTML = cols + items.map((it, i) => `<div class="row">
      <div class="rank">${i + 1}</div>
      <div class="name">${acLink(it)}</div>
      <div class="type">${esc(it.type || '—')}</div>
      <div class="op" title="${esc(it.airline)}">${esc(it.airline || '—')}</div>
      <div class="cnt">${fmt(it.passes)}</div>
      <div class="cnt days">${fmt(it.days)}</div>
    </div>`).join('');
}

// 一般 TOP 10：# | 名（細字附註）| 數
function renderTop(id, items, nameCol, countCol) {
  if (!items || !items.length) { $(id).innerHTML = NONE; return; }
  const cols = `<div class="cols"><div class="r">${esc(T.stats_col_rank)}</div><div>${esc(nameCol)}</div>
    <div class="c">${esc(countCol)}</div></div>`;
  $(id).innerHTML = cols + items.map((it, i) => `<div class="row">
      <div class="rank">${i + 1}</div>
      <div class="name" title="${esc(it.name)}">${esc(it.name)}${it.note ? ` <span class="note">${esc(it.note)}</span>` : ''}</div>
      <div class="cnt">${fmt(it.count)}</div>
    </div>`).join('');
}

function table(id, heads, rows) {
  if (!rows.length) { $(id).innerHTML = NONE; return; }
  $(id).innerHTML = `<table class="rtable"><thead><tr>${heads.map((h) => `<th>${esc(h)}</th>`).join('')}</tr></thead>`
    + `<tbody>${rows.map((cells) => `<tr>${cells.map((c) => `<td>${c}</td>`).join('')}</tr>`).join('')}</tbody></table>`;
}

function renderRare(d) {
  const a = d.aircraft || {};
  $('year-once-sum').textContent = tpl('year_once_sum', { a: fmt((a.once || {}).one_pass), b: fmt((a.once || {}).one_day) });
  table('year-rare-aircraft',
    [T.discover_col_reg, T.discover_col_type, T.discover_col_op, T.year_col_country, T.year_col_date],
    (a.rare || []).map((it) => [acLink(it), esc(it.type || '—'), esc(it.airline || '—'), esc(it.country || '—'), esc(md(it.date))]));
  $('year-once-types').textContent = tpl('year_once_types', { n: fmt((d.types || {}).once) });
  table('year-rare-types',
    [T.discover_col_type, T.stats_col_aircraft, T.year_col_airframes, T.year_col_example, T.year_col_date],
    ((d.types || {}).rare || []).map((it) => [esc(it.name), fmt(it.passes), fmt(it.aircraft), acLink(it.example), esc(md(it.example.date))]));
  $('year-once-airlines').textContent = tpl('year_once_airlines', { n: fmt((d.airlines || {}).once) });
  table('year-rare-airlines',
    [T.discover_col_op, T.year_col_example, T.discover_col_type, T.year_col_date],
    ((d.airlines || {}).rare || []).map((it) => [esc(it.name), acLink(it.example), esc(it.example.type || '—'), esc(md(it.example.date))]));
}

function renderHours(d) {
  bars('year-hours', (d.hours || []).map((n, h) => ({ label: pad(h), value: n, text: fmtK(n), tip: `${pad(h)}:00 · ${fmt(n)}` })));
}

function renderMil(d) {
  const m = d.military || {};
  $('year-mil-sum').textContent = (T.stats_mil_sum || '').replace('{n}', fmt(m.aircraft)).replace('{p}', fmt(m.passes));
  renderAircraftList('year-mil', m.top);
}

function renderRange(d) {
  const rg = d.range || {};
  if (!rg.available) return;
  const names = T.stats_calendar_months || [];
  const byMonth = Object.fromEntries((rg.monthly || []).map((m) => [m.month, m.km]));
  const items = [];
  for (let i = 1; i <= 12; i++) {       // 同「每月班次」一樣 12 格，冇位置資料嘅月份留空
    const km = byMonth[`${d.year}-${pad(i)}`];
    items.push({ label: names[i - 1] || String(i), value: km || 0, text: km ? fmt(km) : '', tip: km ? `${fmt(km)} km` : '' });
  }
  $('year-range-sum').textContent = T.year_range_monthly || '';
  bars('year-range', items);
  $('year-range-cov').textContent = tpl('year_range_cov', rg.coverage || {});
  $('year-range-panel').hidden = false;
}

function renderNotes(d) {
  const q = d.quality || {};
  $('year-notes').innerHTML = [
    tpl('year_note_airline', { pct: q.airline_known_pct }), tpl('year_note_route', { pct: q.route_known_pct }),
    T.year_note_mil, T.year_note_time,
  ].filter(Boolean).map((line) => `<li>${esc(line)}</li>`).join('');
}

async function load() {
  renderSwitch();
  const status = $('year-status');
  if (YEAR == null) { status.textContent = T.year_unavailable || ''; return; }
  let d;
  try {
    const res = await fetch(`/api/year/${YEAR}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    d = await res.json();
  } catch {
    status.textContent = T.year_unavailable || '';
    return;
  }
  renderHeading(d);
  renderTiles(d);
  renderRecords(d);
  renderMonths(d);
  renderCalendar(d);
  renderAircraftList('year-top-aircraft', (d.aircraft || {}).top);
  renderRare(d);
  const unitA = U.a();
  renderTop('year-top-types', ((d.types || {}).top || []).map((t) => ({ name: t.name, note: `${fmt(t.aircraft)} ${unitA}`, count: t.passes })),
    T.discover_col_type, T.stats_col_aircraft);
  renderTop('year-top-airlines', ((d.airlines || {}).top || []).map((t) => ({ name: t.name, note: `${fmt(t.aircraft)} ${unitA}`, count: t.passes })),
    T.discover_col_op, T.stats_col_aircraft);
  renderTop('year-top-routes', ((d.routes || {}).top || []).map((t) => ({ name: `${t.from} › ${t.to}`, count: t.passes })),
    T.stats_col_route, T.stats_col_aircraft);
  renderTop('year-top-countries', ((d.countries || {}).top || []).map((t) => ({ name: t.name, note: `${fmt(t.passes)} ${U.p()}`, count: t.aircraft })),
    T.year_col_country, T.year_col_airframes);
  renderHours(d);
  renderMil(d);
  renderRange(d);
  renderNotes(d);
  status.hidden = true;
  $('year-body').hidden = false;
}
load();
