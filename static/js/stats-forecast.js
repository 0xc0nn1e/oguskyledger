// /stats 嘅預測面板：接收健康度、就嚟飛過預告、每小時流量預測、高空風。資料：/api/forecast（forecast job 每 5 分鐘寫 data/ml/*.json）。
// 同 stats.js 分開：呢邊壞咗或者冇資料，唔會拖冧成頁統計；冇資料嗰個面板保持 hidden。
// base.html 嘅全域 T / esc / pad 係 const，唔會掛落 window：直接裸用。

const REFRESH_MS = 5 * 60 * 1000;
const DAY_MS = 24 * 3600 * 1000;
const SCORE_MAX = 1.2;      // job 將分數封頂喺 120%
const MISSING_OPEN_MAX = 12;    // 未見嘅常客多過咁多就預設摺埋
const GAP_NOTE_MIN = 15;    // 評估窗入面有咁長嘅空白，就喺分數隔籬講明（斷線啱啱完嗰陣分數會偏低）
// 狀態唔可以淨係靠顏色分：每個狀態有自己嘅符號，後面一定跟文字
const STATE_GLYPH = { ok: '●', watch: '▲', degraded: '▼', outage: '■', insufficient: '○', unknown: '○' };

const tr = (key, vars) => Object.entries(vars || {})
  .reduce((text, [name, value]) => text.replaceAll(`{${name}}`, value), T[key] || '');
const pct = v => Math.round(v * 100);
const num = v => v.toLocaleString('en-US');
const f1 = v => v.toFixed(1);
const stateLabel = state => T[`stats_fc_state_${state}`] || state;
// 斷線期間 job 照有分數，但嗰陣嘅「見到幾多」唔可靠（評估已暫停）：畫面當冇分數
const shownScore = p => (p.state === 'outage' ? null : p.score);
// 個圖由 JS 按容器實際闊度畫（viewBox 1 單位＝1px）：手機同桌面啲字一樣大，唔會跟住個圖縮到睇唔到
const boxWidth = box => Math.max(240, Math.floor(box.clientWidth));

function hmJST(ms) {
  const d = new Date(ms + 9 * 3600 * 1000);
  return `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`;
}
function mdhmJST(ms) {
  const d = new Date(ms + 9 * 3600 * 1000);
  return `${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${hmJST(ms)}`;
}
// 'YYYY-MM-DD' → 'MM-DD (星期幾)'
function mdWeekday(date) {
  const weekday = (T.stats_heatmap_wd || [])[(new Date(`${date}T00:00:00Z`).getUTCDay() + 6) % 7] || '';
  return `${date.slice(5)} (${weekday})`;
}

// 圖嘅指向同鍵盤操作：pick(e) 回滑鼠／手指所在嗰項，show(i) 顯示第 i 項，hide() 還原。
// 讀數寫喺圖下面嗰行，唔使對準啲線同柱；鍵盤用左右鍵（直向嘅圖就上下鍵，由 keys 指定）、Home、End。
function bindPointer(svg, count, initial, pick, show, hide, keys = { ArrowLeft: -1, ArrowRight: 1 }) {
  let index = initial;
  const go = i => { index = Math.min(Math.max(i, 0), count - 1); show(index); };
  svg.addEventListener('pointermove', e => go(pick(e)));
  svg.addEventListener('pointerdown', e => go(pick(e)));    // 手機㩒一下都讀到
  svg.addEventListener('pointerleave', hide);
  svg.addEventListener('focus', () => go(index));
  svg.addEventListener('blur', hide);
  svg.addEventListener('keydown', e => {
    const step = keys[e.key];
    if (step) { e.preventDefault(); go(index + step); }
    else if (e.key === 'Home') { e.preventDefault(); go(0); }
    else if (e.key === 'End') { e.preventDefault(); go(count - 1); }
  });
}
// 滑鼠事件喺圖入面嘅 x／y（viewBox 單位）
const pointerX = (svg, e, W) => {
  const box = svg.getBoundingClientRect();
  return (e.clientX - box.left) * W / box.width;
};
const pointerY = (svg, e, H) => {
  const box = svg.getBoundingClientRect();
  return (e.clientY - box.top) * H / box.height;
};
// 十字線移去 x；y 係 null（嗰點冇數）就收埋個圓點
function moveCross(cross, x, y) {
  cross.style.display = '';       // SVG 元素冇 HTML 嗰個 hidden，要用 display
  const line = cross.querySelector('line'), dot = cross.querySelector('circle');
  line.setAttribute('x1', x);
  line.setAttribute('x2', x);
  dot.style.display = y == null ? 'none' : '';
  if (y != null) { dot.setAttribute('cx', x); dot.setAttribute('cy', y); }
}

// ===== 接收健康度 =====

// 24 小時走勢：一條線（分數）加兩條門檻。斷線／樣本不足嗰段冇分數，條線喺嗰度斷開。
function healthChart(points, thresholds, W) {
  const H = 140, L = 36, R = 68, TOP = 10, BOTTOM = 22;
  const end = points[points.length - 1].ms, start = end - DAY_MS;
  const X = ms => L + (W - L - R) * Math.max(0, ms - start) / DAY_MS;
  const Y = v => TOP + (H - TOP - BOTTOM) * (1 - Math.min(Math.max(v, 0), SCORE_MAX) / SCORE_MAX);
  const xy = p => `${f1(X(p.ms))},${f1(Y(p.score))}`;

  const runs = [];
  let run = [];
  for (const p of points) {
    if (p.score == null) { if (run.length) runs.push(run); run = []; } else run.push(p);
  }
  if (run.length) runs.push(run);
  const base = f1(Y(0));
  const marks = runs.map(r => r.length === 1
    ? `<circle class="end" cx="${f1(X(r[0].ms))}" cy="${f1(Y(r[0].score))}" r="3"/>`
    : `<polygon class="area" points="${f1(X(r[0].ms))},${base} ${r.map(xy).join(' ')} ${f1(X(r[r.length - 1].ms))},${base}"/>`
      + `<polyline class="line" points="${r.map(xy).join(' ')}"/>`).join('');

  // 門檻線：虛線、用次要字色（唔係資料色），尾端寫名同數值
  const refs = [['stats_fc_ref_watch', thresholds.watch_below], ['stats_fc_ref_alert', thresholds.enter_below]]
    .filter(([, v]) => v != null)
    .map(([key, v]) => `<line class="ref" x1="${L}" y1="${Y(v)}" x2="${W - R}" y2="${Y(v)}"/>`
      + `<text class="ref-lbl" x="${W - R + 6}" y="${Y(v) + 3.5}">${esc(T[key])} ${pct(v)}%</text>`).join('');
  const yticks = [0, 1].map(v => `<line class="axis" x1="${L}" y1="${Y(v)}" x2="${W - R}" y2="${Y(v)}"/>`
    + `<text class="tick" x="${L - 5}" y="${Y(v) + 3.5}" text-anchor="end">${pct(v)}%</text>`).join('');
  // X 軸：JST 每 6 小時一格
  const SIX = 6 * 3600 * 1000, JST = 9 * 3600 * 1000;
  let xticks = '';
  for (let ms = Math.ceil((start + JST) / SIX) * SIX - JST; ms <= end; ms += SIX) {
    xticks += `<text class="tick" x="${f1(X(ms))}" y="${H - 6}" text-anchor="middle">${hmJST(ms)}</text>`;
  }
  const last = [...points].reverse().find(p => p.score != null);
  const endDot = last ? `<circle class="end" cx="${f1(X(last.ms))}" cy="${f1(Y(last.score))}" r="4"/>` : '';
  const svg = `<svg id="fc-health-svg" class="fc-svg" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" role="img" tabindex="0">
    ${yticks}${refs}${marks}${xticks}${endDot}
    <g id="fc-cross" style="display:none"><line class="cross" y1="${TOP}" y2="${H - BOTTOM}"/><circle class="cross-dot" r="4"/></g>
  </svg>`;
  return { svg, X, Y, W };
}

let current = null;     // 而家畫緊嘅走勢：{ points, thresholds, summary, width }

function renderHealth(h) {
  const panel = document.getElementById('panel-fc-health');
  if (!h) { panel.hidden = true; current = null; return; }
  const wrap = document.getElementById('fc-health');
  const state = h.state;
  const score = shownScore(h);
  const value = score == null ? '—' : pct(score) + '%';
  let line = '';
  if (state === 'outage') {
    line = tr('stats_fc_health_outage', { w: h.window_min, g: h.gap_max_min });
  } else if (state === 'insufficient') {
    line = tr('stats_fc_health_insufficient',
      { w: h.window_min, e: Math.round(h.expected), m: Math.round((h.thresholds || {}).e_min) });
  } else if (h.expected != null) {
    line = tr('stats_fc_health_line', { w: h.window_min, e: Math.round(h.expected), o: h.seen });
    // 斷線啱啱完：窗入面仲有一段空白，分數會偏低，講明原因
    if (h.gap_max_min >= GAP_NOTE_MIN) line += ' · ' + tr('stats_fc_health_gap', { g: h.gap_max_min });
  }
  const sub = [];
  if (h.volume_ratio != null) sub.push(tr('stats_fc_health_volume', { v: pct(h.volume_ratio) }));
  // 幾時開始：收訊差用今次事件嘅開始，留意用轉態嗰刻
  const began = Date.parse(state === 'degraded' ? h.alert && h.alert.started_at : state === 'watch' ? h.since : '');
  if (!Number.isNaN(began)) sub.push(tr('stats_fc_health_since', { t: mdhmJST(began) }));
  sub.push(tr('stats_fc_health_updated', { t: hmJST(Date.parse(h.generated_at)) }));

  const points = (h.history || []).map(p => ({ ...p, score: shownScore(p), ms: Date.parse(p.t) }))
    .filter(p => !Number.isNaN(p.ms));
  const scored = points.filter(p => p.score != null);
  const low = scored.reduce((a, b) => (a == null || b.score < a.score ? b : a), null);
  const summary = low ? tr('stats_fc_health_low24', { p: pct(low.score), t: hmJST(low.ms) }) : '';
  // 未見嘅常客：登入咗 API 先有呢個欄。多嘅時候摺埋，㩒一下先打開
  const missing = (h.missing && h.missing.length)
    ? `<details class="fc-missing"${h.missing.length <= MISSING_OPEN_MAX ? ' open' : ''}>
        <summary>${esc(T.stats_fc_health_missing)}（${h.missing_total}）</summary>
        ${h.missing.map(esc).join('、')}${h.missing_total > h.missing.length ? ' …' : ''}</details>`
    : '';
  const hadFocus = document.activeElement && document.activeElement.id === 'fc-health-svg';
  wrap.innerHTML = `
    <div class="fc-head">
      <div class="fc-score">
        <div class="val">${value}</div>
        <div class="fc-state fc-${esc(state)}"><span class="g" aria-hidden="true">${STATE_GLYPH[state] || '○'}</span>${esc(stateLabel(state))}</div>
      </div>
      <div class="fc-text">
        <div class="fc-line">${esc(line)}</div>
        <div class="fc-sub">${esc(sub.join(' · '))}</div>
      </div>
    </div>
    <div class="fc-chart" id="fc-chart"></div>
    <div class="fc-readout" id="fc-readout" aria-live="polite">${esc(summary)}</div>
    ${missing}
    <div class="fc-note">${esc(T.stats_fc_health_note)}</div>`;
  panel.hidden = false;       // 要出咗先度到闊度
  current = points.length ? { points, thresholds: h.thresholds || {}, summary, width: 0 } : null;
  drawChart();
  if (hadFocus && current) document.getElementById('fc-health-svg').focus();
}

function drawChart() {
  const box = document.getElementById('fc-chart');
  if (!box || !current) return;
  current.width = boxWidth(box);
  const { points, summary } = current;
  const chart = healthChart(points, current.thresholds, current.width);
  box.innerHTML = chart.svg;
  const svg = document.getElementById('fc-health-svg');
  const cross = document.getElementById('fc-cross');
  const readout = document.getElementById('fc-readout');
  svg.setAttribute('aria-label', `${T.stats_fc_health_hdr || ''} · ${summary}`);
  const show = i => {
    const p = points[i];
    moveCross(cross, chart.X(p.ms), p.score == null ? null : chart.Y(p.score));
    readout.textContent = `${hmJST(p.ms)} · ${p.score == null ? '—' : pct(p.score) + '%'} · ${stateLabel(p.state)}`;
  };
  const hide = () => { cross.style.display = 'none'; readout.textContent = summary; };
  const pick = e => {
    const x = pointerX(svg, e, chart.W);
    let best = 0;
    points.forEach((p, i) => { if (Math.abs(chart.X(p.ms) - x) < Math.abs(chart.X(points[best].ms) - x)) best = i; });
    return best;
  };
  bindPointer(svg, points.length, points.length - 1, pick, show, hide);
}

// ===== 每小時流量：預測對實際 =====

// 數值軸刻度：最多 most 格（預設四格），數值係整數
function axisTicks(max, most = 4) {
  const step = [5, 10, 20, 50, 100, 200, 500].find(s => max / s <= most) || 1000;
  const top = Math.max(step, Math.ceil(max / step) * step);
  const ticks = [];
  for (let v = 0; v <= top; v += step) ticks.push(v);
  return { top, ticks };
}

// 柱＝實際（今日已過嘅鐘），階梯線＝預測，淺色帶＝預測範圍。一個鐘一格，鐘與鐘之間唔插值。
function trafficChart(hours, nowHour, W) {
  const H = 170, L = 30, R = 6, TOP = 10, BOTTOM = 20;
  const { top, ticks } = axisTicks(Math.max(1, ...hours.map(h => Math.max(h.hi || 0, h.actual || 0))));
  const bw = (W - L - R) / 24;
  const X = h => L + bw * h;
  const Y = v => TOP + (H - TOP - BOTTOM) * (1 - v / top);
  const base = Y(0);

  const runs = [];        // 連續有預測嘅鐘；冇預測嗰個鐘條線同帶都斷開
  let run = [];
  for (const h of hours) {
    if (h.forecast == null) { if (run.length) runs.push(run); run = []; } else run.push(h);
  }
  if (run.length) runs.push(run);
  const steps = (r, key) => r.flatMap(h => [`${f1(X(h.h))},${f1(Y(h[key]))}`, `${f1(X(h.h + 1))},${f1(Y(h[key]))}`]);
  const band = runs.map(r => `<polygon class="band" points="${steps(r, 'hi').concat(steps(r, 'lo').reverse()).join(' ')}"/>`).join('');
  const line = runs.map(r => `<polyline class="fline" points="${steps(r, 'forecast').join(' ')}"/>`).join('');
  // 柱：頂部圓角、底部貼住基線，柱與柱之間留 2px
  const bars = hours.filter(h => h.actual != null && base - Y(h.actual) >= 0.5).map(h => {
    const x = X(h.h) + 1, w = Math.max(1, bw - 2), y = Y(h.actual), r = Math.min(2, w / 2, base - y);
    const cls = `bar${h.h === nowHour ? ' part' : ''}${h.dark ? ' dark' : ''}`;
    return `<path class="${cls}" d="M${f1(x)},${f1(base)}V${f1(y + r)}Q${f1(x)},${f1(y)} ${f1(x + r)},${f1(y)}`
      + `H${f1(x + w - r)}Q${f1(x + w)},${f1(y)} ${f1(x + w)},${f1(y + r)}V${f1(base)}Z"/>`;
  }).join('');
  const yticks = ticks.map(v => `<line class="axis" x1="${L}" y1="${f1(Y(v))}" x2="${W - R}" y2="${f1(Y(v))}"/>`
    + `<text class="tick" x="${L - 5}" y="${f1(Y(v) + 3.5)}" text-anchor="end">${v}</text>`).join('');
  const every = bw >= 22 ? 1 : 3;     // 窄嘅時候每 3 個鐘先寫一個
  const xticks = hours.filter(h => h.h % every === 0)
    .map(h => `<text class="tick" x="${f1(X(h.h) + bw / 2)}" y="${H - 5}" text-anchor="middle">${pad(h.h)}</text>`).join('');
  const svg = `<svg id="fc-traffic-svg" class="fc-svg" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" role="img" tabindex="0">
    ${yticks}<rect id="fc-traffic-hi" class="hi" y="${TOP}" width="${f1(bw)}" height="${H - TOP - BOTTOM}" style="display:none"/>
    ${band}${bars}${line}${xticks}
  </svg>`;
  return { svg, X, W, L, bw };
}

function trafficDayLabel(day) {
  // job 將公眾假期當星期日：類別係 6 但嗰日唔係星期日，即係假期
  const sunday = new Date(`${day.date}T00:00:00Z`).getUTCDay() === 0;
  const holiday = day.day_type === 6 && !sunday ? ` · ${T.stats_fc_traffic_holiday}` : '';
  const refs = (day.refs || []).map(d => d.slice(5)).join(' ');
  return `${mdWeekday(day.date)}${holiday}` + (refs ? ` · ${tr('stats_fc_traffic_refs', { d: refs })}` : '');
}

function trafficSummary(hours, nowHour) {
  if (!hours.some(h => h.forecast != null)) return T.stats_fc_traffic_none;
  const parts = [];
  const done = hours.filter(h => nowHour != null && h.h < nowHour && h.actual != null && h.forecast != null);
  if (done.length) {
    const actual = done.reduce((s, h) => s + h.actual, 0), forecast = done.reduce((s, h) => s + h.forecast, 0);
    const diff = forecast ? Math.round((actual - forecast) / forecast * 100) : 0;
    parts.push(tr('stats_fc_traffic_sofar', { h: pad(nowHour), a: num(actual), f: num(forecast),
      d: `${diff > 0 ? '+' : diff < 0 ? '−' : '±'}${Math.abs(diff)}%` }));
  }
  parts.push(tr('stats_fc_traffic_total', { n: num(hours.reduce((s, h) => s + (h.forecast || 0), 0)) }));
  if (nowHour == null) {
    const peak = hours.reduce((a, b) => ((b.forecast || 0) > (a.forecast || 0) ? b : a));
    parts.push(tr('stats_fc_traffic_peak', { h: pad(peak.h), n: peak.forecast }));
  }
  return parts.join(' · ');
}

function trafficHourText(h, nowHour) {
  const parts = [`${pad(h.h)}:00–${pad(h.h)}:59`];
  if (h.actual != null) {
    const tags = [h.h === nowHour ? T.stats_fc_traffic_partial : '', h.dark ? T.stats_fc_traffic_dark : ''].filter(Boolean);
    parts.push(`${T.stats_fc_traffic_actual} ${h.actual}${tags.length ? ` (${tags.join(' · ')})` : ''}`);
  }
  parts.push(h.forecast == null ? T.stats_fc_traffic_none : `${T.stats_fc_traffic_forecast} ${h.forecast} (${h.lo}–${h.hi})`);
  return parts.join(' · ');
}

let traffic = null;     // { doc, view: 'today' | 'tomorrow', width }

function renderTraffic(doc) {
  const panel = document.getElementById('panel-fc-traffic');
  if (!doc || !doc.today || !doc.tomorrow) { panel.hidden = true; traffic = null; return; }
  traffic = { doc, view: traffic ? traffic.view : 'today', width: 0 };
  panel.hidden = false;       // 要出咗先度到闊度
  drawTraffic();
}

function drawTraffic() {
  if (!traffic) return;
  const { doc, view } = traffic;
  const day = doc[view];
  const nowHour = view === 'today' ? doc.now_hour : null;
  document.querySelectorAll('#fc-traffic-toggle .cov-btn')
    .forEach(b => b.setAttribute('aria-pressed', String(b.dataset.day === view)));
  const summary = trafficSummary(day.hours, nowHour);
  const acc = doc.accuracy;
  const note = T.stats_fc_traffic_note + (acc
    ? ' ' + tr('stats_fc_traffic_acc', { n: acc.n_days, m: acc.mae, w: acc.wape, c: pct(acc.within_band) }) : '');
  const legend = [['bar', 'stats_fc_traffic_actual'], ['fline', 'stats_fc_traffic_forecast'], ['band', 'stats_fc_traffic_band']]
    .filter(([cls]) => cls !== 'bar' || view === 'today')
    .map(([cls, key]) => `<span><i class="sw ${cls}"></i>${esc(T[key])}</span>`).join('');
  const hadFocus = document.activeElement && document.activeElement.id === 'fc-traffic-svg';
  document.getElementById('fc-traffic').innerHTML = `
    <div class="fc-sub">${esc(trafficDayLabel(day))}</div>
    <div class="fc-legend">${legend}</div>
    <div class="fc-chart" id="fc-traffic-chart"></div>
    <div class="fc-readout" id="fc-traffic-readout" aria-live="polite">${esc(summary)}</div>
    <div class="fc-note">${esc(note)}</div>`;
  const box = document.getElementById('fc-traffic-chart');
  traffic.width = boxWidth(box);
  const chart = trafficChart(day.hours, nowHour, traffic.width);
  box.innerHTML = chart.svg;
  const svg = document.getElementById('fc-traffic-svg');
  const hi = document.getElementById('fc-traffic-hi');
  const readout = document.getElementById('fc-traffic-readout');
  svg.setAttribute('aria-label', `${T.stats_fc_traffic_hdr || ''} · ${summary}`);
  const show = i => {
    hi.style.display = '';
    hi.setAttribute('x', f1(chart.X(i)));
    readout.textContent = trafficHourText(day.hours[i], nowHour);
  };
  const hide = () => { hi.style.display = 'none'; readout.textContent = summary; };
  const pick = e => Math.floor((pointerX(svg, e, chart.W) - chart.L) / chart.bw);
  bindPointer(svg, day.hours.length, nowHour == null ? 0 : nowHour, pick, show, hide);
  if (hadFocus) svg.focus();
}

document.querySelectorAll('#fc-traffic-toggle .cov-btn').forEach(b => {
  b.addEventListener('click', () => { if (traffic) { traffic.view = b.dataset.day; drawTraffic(); } });
});

// ===== 高空風 =====

// 高度軸最少包呢個範圍，有更低／更高嘅層先再拉闊：平時個圖唔會跳嚟跳去
const WINDS_AXIS_FT = [10000, 40000];
const windName = deg => (T.stats_compass_dir || [])[Math.round(deg / 45) % 8] || '';
const minus = v => String(v).replace('-', '−');

// 風速剖面：直軸＝高度（一層一行，上面係高），橫條＝風速，條尾嘅箭嘴指住風吹去嘅方向（上＝北）。
// 未夠觀測嘅層留空，唔插值。
function windsChart(doc, W) {
  const step = doc.band_ft, bands = doc.bands;
  const lo = Math.min(WINDS_AXIS_FT[0], bands[0].alt_ft);
  const hi = Math.max(WINDS_AXIS_FT[1], bands[bands.length - 1].alt_ft);    // 最高嗰層嘅下限
  const rows = (hi - lo) / step + 1;
  const ROW = 14, L = 46, R = 64, TOP = 6, BOTTOM = 20, H = TOP + rows * ROW + BOTTOM;
  const { top, ticks } = axisTicks(Math.max(1, ...bands.map(b => b.speed_kt)));
  const X = v => L + (W - L - R) * v / top;
  const Y = alt => TOP + (hi + step - alt) / step * ROW;
  const jetAlt = doc.jet ? doc.jet.alt_ft : null;
  const xticks = ticks.map(v => `<line class="axis" x1="${f1(X(v))}" y1="${TOP}" x2="${f1(X(v))}" y2="${H - BOTTOM}"/>`
    + `<text class="tick" x="${f1(X(v))}" y="${H - 6}" text-anchor="middle">${v}</text>`).join('');
  let yticks = '';        // 刻度寫喺層與層嘅分界：每兩層寫一個
  for (let alt = lo; alt <= hi + step; alt += step) {
    if (alt % (2 * step) === 0) yticks += `<text class="tick" x="${L - 6}" y="${f1(Y(alt) + 3.5)}" text-anchor="end">${num(alt)}</text>`;
  }
  // 橫條：左邊貼住 0，右邊（數值嗰頭）圓角，層與層之間留 2px
  const marks = bands.map(b => {
    const y = Y(b.alt_ft + step) + 1, h = ROW - 2, x0 = X(0), x1 = Math.max(X(b.speed_kt), x0 + 1);
    const r = Math.min(3, h / 2, x1 - x0), jet = b.alt_ft === jetAlt;
    return `<path class="bar${jet ? ' jet' : ''}" d="M${f1(x0)},${f1(y)}H${f1(x1 - r)}Q${f1(x1)},${f1(y)} ${f1(x1)},${f1(y + r)}`
      + `V${f1(y + h - r)}Q${f1(x1)},${f1(y + h)} ${f1(x1 - r)},${f1(y + h)}H${f1(x0)}Z"/>`
      + `<path class="arrow" transform="translate(${f1(x1 + 10)},${f1(y + h / 2)}) rotate(${(b.dir_deg + 180) % 360})" d="M0,-5.5L4,4.5L0,2L-4,4.5Z"/>`
      + (jet ? `<text class="val" x="${f1(x1 + 20)}" y="${f1(y + h / 2 + 3.5)}">${b.speed_kt} kt</text>` : '');
  }).join('');
  const svg = `<svg id="fc-winds-svg" class="fc-svg" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" role="img" tabindex="0">
    ${xticks}${yticks}<rect id="fc-winds-hi" class="hi" x="${L}" width="${W - L}" height="${ROW}" style="display:none"/>
    ${marks}
  </svg>`;
  return { svg, H, TOP, ROW, Y, lo, step, rows };
}

// 近 N 日每日急流強度：一條線，未夠觀測嗰日斷開；尾嗰點寫埋數值。
function windsDailyChart(daily, W) {
  const H = 150, L = 30, R = 46, TOP = 10, BOTTOM = 20;
  const { top, ticks } = axisTicks(Math.max(1, ...daily.map(d => d.jet_kt || 0)), 3);
  const last = daily.length - 1;
  const X = i => L + (W - L - R) * (last ? i / last : 0.5);
  const Y = v => TOP + (H - TOP - BOTTOM) * (1 - v / top);
  const runs = [];
  let run = [];
  daily.forEach((d, i) => {
    if (d.jet_kt == null) { if (run.length) runs.push(run); run = []; } else run.push(i);
  });
  if (run.length) runs.push(run);
  const xy = i => `${f1(X(i))},${f1(Y(daily[i].jet_kt))}`;
  const marks = runs.map(r => (r.length === 1
    ? `<circle class="end" cx="${f1(X(r[0]))}" cy="${f1(Y(daily[r[0]].jet_kt))}" r="3"/>`
    : `<polyline class="line" points="${r.map(xy).join(' ')}"/>`)).join('');
  const yticks = ticks.map(v => `<line class="axis" x1="${L}" y1="${f1(Y(v))}" x2="${W - R}" y2="${f1(Y(v))}"/>`
    + `<text class="tick" x="${L - 5}" y="${f1(Y(v) + 3.5)}" text-anchor="end">${v}</text>`).join('');
  let xticks = '';        // 由最新嗰日起每 7 日寫一個日期
  for (let i = last; i >= 0; i -= 7) {
    xticks += `<text class="tick" x="${f1(X(i))}" y="${H - 6}" text-anchor="middle">${daily[i].date.slice(5)}</text>`;
  }
  const end = [...daily.keys()].reverse().find(i => daily[i].jet_kt != null);
  const endMark = end == null ? '' : `<circle class="end" cx="${f1(X(end))}" cy="${f1(Y(daily[end].jet_kt))}" r="4"/>`
    + `<text class="val" x="${f1(X(end) + 8)}" y="${f1(Y(daily[end].jet_kt) + 3.5)}">${daily[end].jet_kt}</text>`;
  const svg = `<svg id="fc-winds-daily-svg" class="fc-svg" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" role="img" tabindex="0">
    ${yticks}${marks}${xticks}${endMark}
    <g id="fc-winds-cross" style="display:none"><line class="cross" y1="${TOP}" y2="${H - BOTTOM}"/><circle class="cross-dot" r="4"/></g>
  </svg>`;
  return { svg, X, Y, W, L, pitch: (W - L - R) / Math.max(1, last) };
}

function windsBandText(doc, alt) {
  const range = tr('stats_fc_winds_band', { lo: num(alt), hi: num(alt + doc.band_ft) });
  const b = doc.bands.find(band => band.alt_ft === alt);
  if (!b) return `${range} · ${T.stats_fc_winds_nodata}`;
  const parts = [range, tr('stats_fc_winds_wind', { s: b.speed_kt, d: windName(b.dir_deg), deg: b.dir_deg }),
    tr('stats_fc_winds_iqr', { a: b.speed_p25, b: b.speed_p75 })];
  if (b.temp_c != null) parts.push(tr('stats_fc_winds_temp', { t: minus(b.temp_c) }));
  parts.push(tr('stats_fc_winds_n', { n: num(b.n), a: num(b.n_aircraft) }));
  return parts.join(' · ');
}

let winds = null;       // { doc, daily, summary, dailySummary, widths: [剖面, 每日] }

function renderWinds(doc) {
  const panel = document.getElementById('panel-fc-winds');
  if (!doc || !(doc.bands || []).length) { panel.hidden = true; winds = null; return; }
  const jet = doc.jet;
  const line = jet
    ? tr('stats_fc_winds_jet_line', { lo: num(jet.alt_ft), hi: num(jet.alt_ft + doc.band_ft), d: windName(jet.dir_deg), deg: jet.dir_deg })
    : tr('stats_fc_winds_jet_none', { f: num(doc.jet_floor_ft) });
  const sub = [tr('stats_fc_winds_window', { h: doc.window.hours, n: num(doc.n_obs), a: num(doc.n_aircraft) })];
  // 最新觀測太舊（ingest 斷咗、或者夜晚冇機）：講明係幾時嘅
  if (doc.stale && doc.latest) sub.push(tr('stats_fc_winds_stale', { t: mdhmJST(Date.parse(doc.latest)) }));
  sub.push(tr('stats_fc_health_updated', { t: hmJST(Date.parse(doc.generated_at)) }));
  const speeds = doc.bands.map(b => b.speed_kt);
  // 每日紀錄一日都冇數（啱啱裝好）就唔出嗰個圖
  const daily = (doc.daily || []).some(d => d.jet_kt != null) ? doc.daily : [];
  const peak = daily.reduce((a, b) => (b.jet_kt != null && (a == null || b.jet_kt > a.jet_kt) ? b : a), null);
  const focused = document.activeElement && document.activeElement.id;
  document.getElementById('fc-winds').innerHTML = `
    <div class="fc-head">
      <div class="fc-score">
        <div class="val">${jet ? `${jet.speed_kt}<span class="unit">kt</span>` : '—'}</div>
        <div class="fc-state">${esc(T.stats_fc_winds_jet)}</div>
      </div>
      <div class="fc-text">
        <div class="fc-line">${esc(line)}</div>
        <div class="fc-sub">${esc(sub.join(' · '))}</div>
      </div>
    </div>
    <div class="fc-winds-cols">
      <div class="fc-winds-col">
        <div class="fc-sub">${esc(T.stats_fc_winds_key)}</div>
        <div class="fc-chart" id="fc-winds-chart"></div>
        <div class="fc-readout" id="fc-winds-readout" aria-live="polite"></div>
      </div>
      <div class="fc-winds-col"${daily.length ? '' : ' hidden'}>
        <div class="fc-sub">${esc(tr('stats_fc_winds_daily_hdr', { n: daily.length }))}</div>
        <div class="fc-chart" id="fc-winds-daily"></div>
        <div class="fc-readout" id="fc-winds-daily-readout" aria-live="polite"></div>
      </div>
    </div>
    <div class="fc-note">${esc(T.stats_fc_winds_note)}</div>`;
  panel.hidden = false;       // 要出咗先度到闊度
  winds = { doc, daily, widths: [0, 0],
    summary: tr('stats_fc_winds_summary', { n: doc.bands.length, a: Math.min(...speeds), b: Math.max(...speeds) }),
    dailySummary: peak ? tr('stats_fc_winds_daily_summary', { n: daily.length, s: peak.jet_kt, d: peak.date.slice(5) })
      : T.stats_fc_winds_nodata };
  drawWinds();
  const again = ['fc-winds-svg', 'fc-winds-daily-svg'].includes(focused) && document.getElementById(focused);
  if (again) again.focus();
}

function drawWinds() {
  if (!winds) return;
  const { doc, daily } = winds;
  const box = document.getElementById('fc-winds-chart');
  winds.widths[0] = boxWidth(box);
  const chart = windsChart(doc, winds.widths[0]);
  box.innerHTML = chart.svg;
  const svg = document.getElementById('fc-winds-svg');
  const hi = document.getElementById('fc-winds-hi');
  const readout = document.getElementById('fc-winds-readout');
  readout.textContent = winds.summary;
  svg.setAttribute('aria-label', `${T.stats_fc_winds_hdr || ''} · ${winds.summary}`);
  const altAt = i => chart.lo + i * chart.step;       // 第 i 行（由低數起）嘅高度下限
  const start = doc.jet ? doc.jet.alt_ft : doc.bands[doc.bands.length - 1].alt_ft;
  bindPointer(svg, chart.rows, (start - chart.lo) / chart.step,
    e => chart.rows - 1 - Math.floor((pointerY(svg, e, chart.H) - chart.TOP) / chart.ROW),
    i => {
      hi.style.display = '';
      hi.setAttribute('y', f1(chart.Y(altAt(i) + chart.step)));
      readout.textContent = windsBandText(doc, altAt(i));
    },
    () => { hi.style.display = 'none'; readout.textContent = winds.summary; },
    { ArrowDown: -1, ArrowUp: 1 });

  if (!daily.length) return;
  const dailyBox = document.getElementById('fc-winds-daily');
  winds.widths[1] = boxWidth(dailyBox);
  const trend = windsDailyChart(daily, winds.widths[1]);
  dailyBox.innerHTML = trend.svg;
  const dailySvg = document.getElementById('fc-winds-daily-svg');
  const cross = document.getElementById('fc-winds-cross');
  const dailyReadout = document.getElementById('fc-winds-daily-readout');
  dailyReadout.textContent = winds.dailySummary;
  dailySvg.setAttribute('aria-label', `${tr('stats_fc_winds_daily_hdr', { n: daily.length })} · ${winds.dailySummary}`);
  bindPointer(dailySvg, daily.length, daily.length - 1,
    e => Math.round((pointerX(dailySvg, e, trend.W) - trend.L) / trend.pitch),
    i => {
      const d = daily[i];
      moveCross(cross, trend.X(i), d.jet_kt == null ? null : trend.Y(d.jet_kt));
      dailyReadout.textContent = d.jet_kt == null ? tr('stats_fc_winds_daily_none', { d: mdWeekday(d.date) })
        : tr('stats_fc_winds_daily_pt', { d: mdWeekday(d.date), s: d.jet_kt, a: num(d.jet_alt_ft) });
    },
    () => { cross.style.display = 'none'; dailyReadout.textContent = winds.dailySummary; });
}

// ===== 就嚟飛過預告 =====

const P_NOTE_BELOW = 0.9;   // 出現率低過呢個數先寫出嚟（低過七成 job 根本唔出預告）
const airportCode = s => ((s || '').match(/\(([A-Z0-9]{3,4})\)/) || [])[1] || s || '';
const jstDate = ms => new Date(ms + 9 * 3600 * 1000).toISOString().slice(0, 10);
// 分鐘差 → 「遲 4 分」／「早 3 分」／「準時」
const offText = n => (n === 0 ? T.stats_fc_up_ontime : tr(n > 0 ? 'stats_fc_up_late' : 'stats_fc_up_early', { n: Math.abs(n) }));

// 回 [狀態 class, 符號, 文字]：狀態唔可以淨係靠顏色分
function upState(item) {
  if (item.status === 'seen') {
    const seen = Date.parse(item.seen_at);
    const off = offText(Math.round((seen - Date.parse(item.eta)) / 60000));
    return ['ok', '●', tr('stats_fc_up_seen', { t: hmJST(seen), d: off })];
  }
  if (item.dark) return ['outage', '■', T.stats_fc_up_dark];
  if (item.status === 'overdue') return ['watch', '▲', T.stats_fc_up_overdue];
  return ['unknown', '○', T.stats_fc_up_upcoming];
}

function upRow(item) {
  const [cls, glyph, text] = upState(item);
  const route = item.from && item.to
    ? `<span class="rt" title="${esc(`${item.from} → ${item.to}`)}">${esc(airportCode(item.from))} → ${esc(airportCode(item.to))}</span>`
    : '';
  const extra = [];
  if (item.p < P_NOTE_BELOW) extra.push(tr('stats_fc_up_p', { p: pct(item.p) }));
  if (item.feeder) extra.push(tr('stats_fc_up_adjusted', { x: item.feeder.callsign, d: offText(item.feeder.dev_min) }));
  if (item.cross_season) extra.push(T.stats_fc_up_cross);
  return `<tr>
    <td class="t">${hmJST(Date.parse(item.eta))} <span class="pm">±${item.half_width_min}</span></td>
    <td class="f"><span class="cs">${esc(item.callsign)}</span> ${route}</td>
    <td class="s"><span class="fc-${cls}"><span class="g" aria-hidden="true">${glyph}</span>${esc(text)}</span>${
  extra.length ? ` <span class="x">${esc(extra.join(' · '))}</span>` : ''}</td></tr>`;
}

function upAccuracy(acc) {
  const share = v => (v == null ? '—' : pct(v) + '%');
  const mins = v => (v == null ? '—' : tr('stats_fc_up_min', { n: v }));
  const rows = Object.entries(acc.by_callsign || {}).map(([name, a]) => `<tr><td>${esc(name)}</td>
    <td class="r">${a.n}</td><td class="r">${esc(mins(a.mae_min))}</td><td class="r">${share(a.within_band)}</td>
    <td class="r">${share(a.no_show)}</td></tr>`).join('');
  return `<table class="rtable"><thead><tr><th scope="col">${esc(T.stats_fc_up_col_flight)}</th>
    <th scope="col" class="r">${esc(T.stats_fc_up_by_n)}</th><th scope="col" class="r">${esc(T.stats_fc_up_by_mae)}</th>
    <th scope="col" class="r">${esc(T.stats_fc_up_by_in)}</th><th scope="col" class="r">${esc(T.stats_fc_up_by_noshow)}</th>
    </tr></thead><tbody>${rows}</tbody></table>`;
}

function renderUpcoming(doc) {
  const panel = document.getElementById('panel-fc-upcoming');
  if (!doc || !Array.isArray(doc.items)) { panel.hidden = true; return; }
  const wrap = document.getElementById('fc-up');
  const span = { a: doc.recent_h, b: doc.horizon_h };
  const sub = [tr('stats_fc_up_next', { h: doc.next_hours, n: num(doc.regulars_next) }),
    tr('stats_fc_health_updated', { t: hmJST(Date.parse(doc.generated_at)) })];
  let body;
  if (doc.items.length) {
    let day = '';
    const rows = doc.items.map(item => {
      const date = jstDate(Date.parse(item.eta));
      const head = date === day ? '' : `<tr class="day"><th colspan="3" scope="colgroup">${esc(mdWeekday(date))}</th></tr>`;
      day = date;
      return head + upRow(item);
    }).join('');
    body = `<table class="rtable"><thead><tr><th scope="col" class="t">${esc(T.stats_fc_up_col_time)}</th>
      <th scope="col" class="f">${esc(T.stats_fc_up_col_flight)}</th><th scope="col">${esc(T.stats_fc_up_col_status)}</th>
      </tr></thead><tbody>${rows}</tbody></table>`;
  } else {
    body = `<div class="fc-note">${esc((doc.rules || []).length ? tr('stats_fc_up_none', span) : T.stats_fc_up_norules)}</div>`;
  }
  const acc = doc.accuracy_28d;
  const note = (doc.rules || []).length
    ? tr('stats_fc_up_note', { ...span, r: doc.rules.join('、') }) + (acc && acc.within_band != null && acc.mae_min != null
      ? ' ' + tr('stats_fc_up_acc', { n: acc.n, s: pct(acc.no_show), c: pct(acc.within_band), m: acc.mae_min }) : '')
    : '';
  const old = wrap.querySelector('details');
  const detail = acc && Object.keys(acc.by_callsign || {}).length
    ? `<details class="fc-missing"${old && old.open ? ' open' : ''}><summary>${esc(T.stats_fc_up_by)}</summary>${upAccuracy(acc)}</details>`
    : '';
  wrap.innerHTML = `<div class="fc-sub">${esc(sub.join(' · '))}</div>${body}
    ${note ? `<div class="fc-note">${esc(note)}</div>` : ''}${detail}`;
  panel.hidden = false;
}

// ===== 冇航線班次估目的地區域 =====
// 得幾行數，用表：區域 × 兩個來源。全部係估計，下面逐個來源講明點估同自我檢查嘅結果。

const share = (hits, n) => (n ? pct(hits / n) : 0);

function renderDest(doc) {
  const panel = document.getElementById('panel-fc-dest');
  if (!doc || !doc.by_region || !doc.route_check || !doc.track_check) { panel.hidden = true; return; }
  const days = doc.window_days;
  const regions = Object.entries(doc.by_region)
    .map(([key, n]) => ({ key, route: n.route || 0, track: n.track || 0 }))
    .sort((a, b) => (b.route + b.track) - (a.route + a.track));
  const body = regions.length
    ? `<table class="rtable"><thead><tr><th scope="col">${esc(T.stats_fc_dest_col_region)}</th>
      <th scope="col" class="r">${esc(T.stats_fc_dest_col_total)}</th><th scope="col" class="r">${esc(T.stats_fc_dest_col_route)}</th>
      <th scope="col" class="r">${esc(T.stats_fc_dest_col_track)}</th></tr></thead><tbody>${regions.map(r => `<tr>
      <th scope="row">${esc(T[`fc_region_${r.key}`] || r.key)}</th><td class="r n">${num(r.route + r.track)}</td>
      <td class="r">${r.route ? num(r.route) : '—'}</td><td class="r">${r.track ? num(r.track) : '—'}</td></tr>`).join('')}</tbody></table>`
    : `<div class="fc-note">${esc(tr('stats_fc_dest_none', { d: days }))}</div>`;
  const route = doc.route_check;
  const checked = Object.values(doc.track_check.regions || {}).filter(r => r.ok);
  const tn = checked.reduce((a, r) => a + r.n, 0), th = checked.reduce((a, r) => a + r.hits, 0);
  const late = doc.late;
  const notes = [T.stats_fc_dest_note_est,
    tr(route.ok ? 'stats_fc_dest_note_route' : 'stats_fc_dest_note_route_off', { n: num(route.n), a: num(route.agreed), p: share(route.agreed, route.n) }),
    tn ? tr('stats_fc_dest_note_track', { n: num(tn), h: num(th), p: share(th, tn) }) : T.stats_fc_dest_note_track_off,
    late && late.n ? tr('stats_fc_dest_note_late', { n: num(late.n), h: num(late.hits) }) : T.stats_fc_dest_note_late_none];
  if (!doc.published) notes.push(T.stats_fc_dest_note_shadow);
  const sub = [tr('stats_fc_dest_perday', { n: f1(doc.estimated / days) }),
    tr('stats_fc_health_updated', { t: hmJST(Date.parse(doc.generated_at)) })];
  document.getElementById('fc-dest').innerHTML = `
    <div class="fc-head">
      <div class="fc-score">
        <div class="val">${share(doc.estimated, doc.targets)}<span class="unit">%</span></div>
        <div class="fc-state">${esc(T.stats_fc_dest_share)}</div>
      </div>
      <div class="fc-text">
        <div class="fc-line">${esc(tr('stats_fc_dest_line', { d: days, n: num(doc.targets), m: num(doc.estimated) }))}</div>
        <div class="fc-sub">${esc(sub.join(' · '))}</div>
      </div>
    </div>
    ${body}
    ${notes.map(note => `<div class="fc-note">${esc(note)}</div>`).join('')}`;
  panel.hidden = false;
}

// ===== 載入 =====

let resizeTimer = null;
window.addEventListener('resize', () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => {
    const health = document.getElementById('fc-chart');
    if (health && current && boxWidth(health) !== current.width) drawChart();
    const hourly = document.getElementById('fc-traffic-chart');
    if (hourly && traffic && boxWidth(hourly) !== traffic.width) drawTraffic();
    const profile = document.getElementById('fc-winds-chart'), trend = document.getElementById('fc-winds-daily');
    if (profile && winds && (boxWidth(profile) !== winds.widths[0]
      || (winds.daily.length && boxWidth(trend) !== winds.widths[1]))) drawWinds();
  }, 150);
});

async function load() {
  let data = {};
  try {
    const response = await fetch('/api/forecast');
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    data = await response.json();
  } catch (e) {
    data = {};      // 攞唔到就全部收埋，唔好留住舊數扮新
  }
  // 逐個面板畫：一個出錯唔好連累另一個
  for (const [render, part] of [[renderHealth, data.health], [renderUpcoming, data.passes],
    [renderTraffic, data.traffic], [renderWinds, data.winds], [renderDest, data.dest]]) {
    try { render(part || null); } catch (e) { console.error(e); }
  }
}
load();
setInterval(load, REFRESH_MS);
