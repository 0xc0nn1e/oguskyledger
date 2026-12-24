// /aircraft/<icao>/ page JS — 由舊 AIRCRAFT_HTML inline <script> 抽出。
// 修改：ICAO 由 URL pathname parse（新 URL `/aircraft/<icao>/`，唔再 `/aircraft?icao=`）。
// base.html 已 inject window.T 同 window.LANG。

function statCard(lbl, val, sub) {
  return `<div class="stat-big"><div class="lbl">${esc(lbl)}</div><div class="val">${esc(val)}</div><div class="sub">${esc(sub||'')}</div></div>`;
}
function kvRow(k, v) {
  return v ? `<div class="row"><div class="k">${esc(k)}</div><div class="v">${v}</div></div>` : '';
}
function renderHist(daily) {
  if (!daily || !daily.length) return '<div class="loading">— —</div>';
  const max = Math.max(1, ...daily.map(d => d.count));
  return '<div class="hist">' + daily.map(d => {
    const pct = (d.count / max * 100).toFixed(1);
    return `<div class="bar-wrap"><div class="val">${d.count}</div><div class="bar-area"><div class="bar" style="height:${pct}%"></div></div><div class="day">${esc(d.day.slice(5))}</div></div>`;
  }).join('') + '</div>';
}

function categoryIcon(code) {
  if (!code) return '';
  const c = String(code).trim().toUpperCase();
  if (c === 'A7') return '🚁';
  if (c === 'B1') return '🪁';
  if (c === 'B2') return '🎈';
  if (c === 'B6') return '🛸';   // B6 = UAV，唔係氣球
  if (c === 'B7') return '🚀';
  if (c === 'C1' || c === 'C2') return '🚗';
  if (c === 'C3' || c === 'C4' || c === 'C5') return '🗼';  // 障礙物，唔係車
  return '';
}

// ADS-B emitter category code → 友善名（左卡「類別」row 用）
const CAT_LBL = { A1:'Light', A2:'Small', A3:'Large', A4:'B757', A5:'Heavy', A6:'High-perf', A7:'Heli',
  B1:'Glider', B2:'Balloon', B3:'Parachute', B4:'Ultralight', B6:'UAV', B7:'Space',
  C1:'Vehicle', C2:'Vehicle', C3:'Obstacle', C4:'Obstacle', C5:'Obstacle' };
function catLabel(c) {
  if (!c) return '';
  const u = String(c).trim().toUpperCase();
  return CAT_LBL[u] ? `${CAT_LBL[u]} (${u})` : u;
}

// 相對時間（localized）：enrichment 幾耐前更新。用 Intl 免自己維護三語單位字串。
const _RTF_LOCALE = { jp: 'ja', hk: 'zh-HK', en: 'en' };
function relAgo(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (isNaN(d)) return '';
  const sec = (Date.now() - d.getTime()) / 1000;
  const loc = _RTF_LOCALE[typeof LANG !== 'undefined' ? LANG : 'hk'] || 'en';
  let rtf;
  try { rtf = new Intl.RelativeTimeFormat(loc, { numeric: 'auto' }); }
  catch (e) { return ''; }
  if (sec < 3600) return rtf.format(-Math.round(sec / 60), 'minute');
  if (sec < 86400) return rtf.format(-Math.round(sec / 3600), 'hour');
  return rtf.format(-Math.round(sec / 86400), 'day');
}

// 左卡尾「資料新鮮度」badge：enrichment 來源 + 幾耐前更新（兩者缺一就只顯示有嗰個）。
function srcBadge(a) {
  const src = a.lookup_source ? `${esc(T.ac_src)}: ${esc(a.lookup_source)}` : '';
  const rel = relAgo(a.last_lookup_at);
  const upd = rel ? `${esc(T.ac_updated)} ${esc(rel)}` : '';
  const inner = [src, upd].filter(Boolean).join(' · ');
  return inner ? `<div class="ac-src">${inner}</div>` : '';
}

function passLabel(p) {
  return `${p.pass_date} ${hm(p.first_seen)}–${hm(p.last_seen)}` + (p.flight ? ` · ${p.flight}` : '');
}

// 路線歷史：route_snapshots 去重後嘅時序（最近觀測先）
function renderRouteHistory(items) {
  if (!items || !items.length) return `<div class="loading">${esc(T.ac_routes_empty || '// no route history')}</div>`;
  return '<div class="route-hist">' + items.map(r => {
    const route = (r.from || r.to) ? `${esc(r.from || '—')} › ${esc(r.to || '—')}` : '—';
    return `<div class="rh-row">`
      + `<span class="rh-date">${ymd(r.last_seen)}</span>`
      + `<span class="rh-flight">${esc(r.flight || '—')}</span>`
      + `<span class="rh-route">${route}</span>`
      + (r.n > 1 ? `<span class="rh-n">×${r.n}</span>` : '')
      + `</div>`;
  }).join('') + '</div>';
}

let _passes = [], _icao = '', _loadSeq = 0, _rawSince = null, _curPass = null;
let _trackSince = null, _trackSrc = 'none';

// 揀緊嘅 pass 老過仲留住嘅 raw（_rawSince = retained raw 最舊一筆 seen_at）→ 係 retention
// prune 咗 raw，唔係本身冇位置；俾更準嘅 no-data 訊息（唔好誤導話「冇位置數據」）。
// 接收機歷史鏡像（_trackSince 起，用得先有值）蓋到嘅 pass 就唔同：冇點即係嗰架機本身冇定位。
function noDataMsg(defKey) {
  const mirrored = _curPass && _trackSince && _curPass.first_seen >= _trackSince;
  if (_curPass && _rawSince && _curPass.last_seen < _rawSince && !mirrored) return T.ac_pruned || '// raw pruned (retention)';
  return T[defKey];
}

// 時:分:秒（JST）：15 秒一點嘅紀錄淨係睇到分鐘會成排一樣
function hms(iso) { const j = toJST(iso); return j ? hm(iso) + ':' + pad(j.getUTCSeconds()) : '—'; }

// 航跡來源標籤：每分鐘紀錄（sightings_raw）定接收機 15 秒紀錄（歷史鏡像）；冇點就留空
function showTrackSource(src) {
  _trackSrc = src;
  const el = document.getElementById('track-src');
  if (!el) return;
  el.textContent = src === 'heatmap' ? (T.ac_track_src_heatmap || '') : (src === 'raw' ? (T.ac_track_src_raw || '') : '');
}

// 冇航線嘅班次：forecast job 估嘅目的地區域（`dest_est`，同 to_airport 分開）。「≈」同斜體標明係估計。
function destEst(e) {
  const why = e.source === 'route' ? T.ac_dest_est_route : T.ac_dest_est_track;
  return `<span class="dest-est" title="${esc(why || '')}">≈ ${esc(T[`fc_region_${e.region}`] || e.region)}</span>`;
}

// 渲染當前一頁通過履歷（tbody + dropdown options + wire row click）。
// _passes = 當前頁，data-idx 跟頁；loadProfile / 揀 pass 用呢個 index。
function renderPassRows(rows) {
  _passes = rows || [];
  const tb = document.getElementById('pass-rows');
  if (tb) {
    tb.innerHTML = _passes.map((p, i) => {
      const al = (p.min_alt != null || p.max_alt != null)
        ? `${p.min_alt != null ? Math.round(p.min_alt).toLocaleString() : '—'}–${p.max_alt != null ? Math.round(p.max_alt).toLocaleString() : '—'}`
        : '—';
      const sp = (p.min_gs != null || p.max_gs != null)
        ? `${p.min_gs != null ? Math.round(p.min_gs) : '—'}–${p.max_gs != null ? Math.round(p.max_gs) : '—'}`
        : '—';
      const to = p.to_airport ? esc(p.to_airport) : (p.dest_est ? destEst(p.dest_est) : '—');
      return `<tr class="pickable" data-idx="${i}"><td>${esc(p.pass_date)}</td><td>${hm(p.first_seen)}–${hm(p.last_seen)}</td><td>${esc(p.flight || '—')}</td><td>${esc(p.from_airport || '—')}</td><td>${to}</td><td class="r">${al}</td><td class="r">${sp}</td><td class="r">${p.samples}</td></tr>`;
    }).join('');
    // 呢頁有估計先出註腳：講明「≈」唔係真航線（tooltip 喺觸控裝置睇唔到）
    const note = document.getElementById('pass-est-note');
    if (note) note.hidden = !_passes.some(p => !p.to_airport && p.dest_est);
    tb.querySelectorAll('tr.pickable').forEach(tr =>
      tr.addEventListener('click', () => loadProfile(parseInt(tr.dataset.idx, 10))));
  }
  const sel = document.getElementById('pass-pick');
  if (sel) sel.innerHTML = _passes.map((p, i) => `<option value="${i}">${esc(passLabel(p))}</option>`).join('');
}

async function loadProfile(idx) {
  const p = _passes[idx];
  if (!p) return;
  _curPass = p;   // 畀 noDataMsg 判斷係咪 retention prune 咗
  stopReplay();   // 換 pass：播緊嘅停低
  // 快手連揀兩條 pass 時，遲返嚟嘅舊 response 唔可以覆寫新揀嗰條
  const seq = ++_loadSeq;
  const wrap = document.getElementById('profile-wrap');
  wrap.innerHTML = `<div class="loading">${esc(T.loading)}</div>`;
  // 用 data-idx（pass 真 index）highlight，唔可以用 DOM 位置 i —— 排序後位置已變
  document.querySelectorAll('.ptable tr.pickable').forEach((tr) => {
    tr.classList.toggle('on', parseInt(tr.dataset.idx, 10) === idx);
  });
  const sel = document.getElementById('pass-pick');
  if (sel) sel.value = String(idx);
  let pts = [], src = 'none';
  try {
    const r = await fetch(`/api/aircraft/track?icao=${encodeURIComponent(_icao)}&from=${encodeURIComponent(p.first_seen)}&to=${encodeURIComponent(p.last_seen)}`);
    const j = r.ok ? await r.json() : {};
    pts = j.points || [];
    src = pts.length ? (j.source || 'raw') : 'none';
  } catch (e) { pts = []; }
  if (seq !== _loadSeq) return;   // 已經揀咗另一條 pass，呢個 response 過時
  showTrackSource(src);
  drawProfile(pts);
  drawTrackMap(pts);
}

let _profileX = null;   // 最近畫嗰張 profile 嘅「時間 → x」；重播游標靠佢對位

function drawProfile(pts) {
  const wrap = document.getElementById('profile-wrap');
  _profileX = null;
  if (!pts || pts.length < 1) {
    wrap.innerHTML = `<div class="loading">${esc(noDataMsg('ac_profile_no_data'))}</div>`;
    return;
  }
  const W = 800, H = 240, padL = 44, padR = 44, padT = 14, padB = 28;
  const tMin = new Date(pts[0].ts).getTime();
  const tMax = new Date(pts[pts.length-1].ts).getTime();
  const tSpan = Math.max(1, tMax - tMin);
  const alts = pts.map(p => p.alt).filter(v => v != null);
  const gss = pts.map(p => p.gs).filter(v => v != null);
  const altMax = alts.length ? Math.max(...alts) : 1;
  const gsMax = gss.length ? Math.max(...gss) : 1;
  const niceUp = v => {
    const s = Math.pow(10, Math.floor(Math.log10(Math.max(1, v))));
    return Math.ceil(v/s)*s;
  };
  const altTop = niceUp(altMax || 1);
  const gsTop = niceUp(gsMax || 1);
  const toX = t => padL + (new Date(t).getTime() - tMin) * (W - padL - padR) / tSpan;
  const toYAlt = v => padT + (H - padT - padB) * (1 - v/altTop);
  const toYGs = v => padT + (H - padT - padB) * (1 - v/gsTop);
  let yticks = '';
  for (let i = 0; i <= 4; i++) {
    const y = padT + (H - padT - padB) * (1 - i/4);
    yticks += `<line class="axis" x1="${padL}" y1="${y}" x2="${W-padR}" y2="${y}"/>`;
    yticks += `<text class="tick" x="${padL-4}" y="${y+3}" text-anchor="end" style="fill:var(--mint)">${Math.round(altTop*i/4).toLocaleString()}</text>`;
    yticks += `<text class="tick" x="${W-padR+4}" y="${y+3}" text-anchor="start" style="fill:var(--amber)">${Math.round(gsTop*i/4)}</text>`;
  }
  const xidx = [0, Math.floor(pts.length/2), pts.length-1];
  const xlabels = xidx.map(i => `<text class="tick" x="${toX(pts[i].ts)}" y="${H-padB+14}" text-anchor="middle">${hm(pts[i].ts)}</text>`).join('');
  // 用 null 切 segments，連續嗰段先 polyline
  const segs = (yFn, key) => {
    const out = [];
    let cur = [];
    for (const p of pts) {
      if (p[key] == null) { if (cur.length) { out.push(cur); cur = []; } continue; }
      cur.push(`${toX(p.ts).toFixed(1)},${yFn(p[key]).toFixed(1)}`);
    }
    if (cur.length) out.push(cur);
    return out;
  };
  const altSegs = segs(toYAlt, 'alt').map(s => `<polyline class="alt-line" points="${s.join(' ')}"/>`).join('');
  const gsSegs = segs(toYGs, 'gs').map(s => `<polyline class="gs-line" points="${s.join(' ')}"/>`).join('');
  // 每點透明 hover 圈 + <title>：hover 睇該點時間 / 高度 / 速度。
  // 15 秒紀錄嘅長 pass 有過千點：同上一個圈 x 距離唔夠 2 就唔出，唔好疊埋幾千個圈
  const stamp = _trackSrc === 'heatmap' ? hms : hm;
  let lastX = -Infinity;
  const dots = pts.map(p => {
    const x = toX(p.ts);
    if (x - lastX < 2) return '';
    lastX = x;
    const t = stamp(p.ts); let s = '';
    if (p.alt != null) s += `<circle class="pt" cx="${x.toFixed(1)}" cy="${toYAlt(p.alt).toFixed(1)}" r="5" fill="transparent"><title>${esc(t)} · ${Math.round(p.alt).toLocaleString()} ft</title></circle>`;
    if (p.gs != null) s += `<circle class="pt" cx="${x.toFixed(1)}" cy="${toYGs(p.gs).toFixed(1)}" r="5" fill="transparent"><title>${esc(t)} · ${Math.round(p.gs)} kt</title></circle>`;
    return s;
  }).join('');
  // 重播游標：平時擺喺圖外面，setReplay() 先移入嚟
  const cursor = `<line id="profile-cursor" class="cursor" x1="-10" x2="-10" y1="${padT}" y2="${H-padB}"/>`;
  wrap.innerHTML = `<svg id="profile-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">
    ${yticks}${altSegs}${gsSegs}${xlabels}${cursor}${dots}
  </svg>`;
  _profileX = toX;
}

// ===== 路線地圖（Leaflet，揀 pass 時同 profile 一齊更新）=====
// 高度色階同 map.js 同一條公式：0–40,000ft 橙(35°) → 紫(265°)，無高度灰
function altColor(ft) {
  if (ft == null) return '#9aa6a3';
  const t = Math.max(0, Math.min(1, ft / 40000));
  return `hsl(${(35 + t * 230).toFixed(0)}, 85%, 58%)`;
}

// 飛機 icon 同 map.js 同一個 SVG path
const TRACK_PLANE_SVG = '<svg viewBox="0 0 24 24" width="100%" height="100%"><path fill="currentColor" stroke="#031a14" stroke-width="0.7" d="M12 1.6 C12.6 1.6 13 2.4 13 4 L13 10.4 L21.6 15.4 L21.6 17.2 L13 14.6 L13 19.4 L15.2 21 L15.2 22.4 L12 21.4 L8.8 22.4 L8.8 21 L11 19.4 L11 14.6 L2.4 17.2 L2.4 15.4 L11 10.4 L11 4 C11 2.4 11.4 1.6 12 1.6 Z"/></svg>';

// 兩點之間嘅方位角（度，0 = 正北），俾終點飛機 icon 轉向
function bearingDeg(a, b) {
  const toRad = d => d * Math.PI / 180;
  const dLon = toRad(b.lon - a.lon);
  const y = Math.sin(dLon) * Math.cos(toRad(b.lat));
  const x = Math.cos(toRad(a.lat)) * Math.sin(toRad(b.lat))
          - Math.sin(toRad(a.lat)) * Math.cos(toRad(b.lat)) * Math.cos(dLon);
  return (Math.atan2(y, x) * 180 / Math.PI + 360) % 360;
}

let _map = null, _trackLayer = null;

// ===== 重播：飛機 icon 沿住畫好嗰條航跡逐點行（純前端，用同一批點）=====
let _rp = { geo: [], i: 0, timer: null, marker: null };

function stopReplay() {
  if (_rp.timer) { clearInterval(_rp.timer); _rp.timer = null; }
  const btn = document.getElementById('replay-btn');
  if (btn) btn.textContent = '▶\uFE0E';
}

// 第 i 點嘅航向：向後搵最近一個唔同座標嘅點（連續重複座標會令 bearing 錯誤變 0 指北）；
// 頭一點冇「之前」，就用之後嗰點嘅方向
function headingAt(geo, i) {
  const here = geo[i];
  for (let k = i - 1; k >= 0; k--) {
    if (geo[k].lat !== here.lat || geo[k].lon !== here.lon) return bearingDeg(geo[k], here);
  }
  for (let k = i + 1; k < geo.length; k++) {
    if (geo[k].lat !== here.lat || geo[k].lon !== here.lon) return bearingDeg(here, geo[k]);
  }
  return 0;
}

function planeIconAt(geo, i) {
  return L.divIcon({
    className: 'track-ac-icon',
    iconSize: [26, 26], iconAnchor: [13, 13],
    html: `<div class="track-ac" style="color:${altColor(geo[i].alt)};transform:rotate(${headingAt(geo, i).toFixed(0)}deg)">${TRACK_PLANE_SVG}</div>`,
  });
}

// 將飛機 icon、slider、讀數同 profile 游標一齊擺去第 i 點。
// withCursor = false：啱啱畫好、未播過，profile 圖唔出游標（同以前一樣咁乾淨）
function setReplay(i, withCursor = true) {
  const geo = _rp.geo;
  if (!geo.length || !_rp.marker) return;
  i = Math.max(0, Math.min(geo.length - 1, i));
  _rp.i = i;
  const p = geo[i];
  const stamp = _trackSrc === 'heatmap' ? hms(p.ts) : hm(p.ts);
  _rp.marker.setLatLng([p.lat, p.lon]).setIcon(planeIconAt(geo, i));
  _rp.marker.setTooltipContent(stamp);
  const slider = document.getElementById('replay-pos');
  if (slider) slider.value = String(i);
  const info = document.getElementById('replay-info');
  if (info) {
    info.textContent = [stamp, p.alt != null ? Math.round(p.alt).toLocaleString() + ' ft' : '',
      p.gs != null ? Math.round(p.gs) + ' kt' : ''].filter(Boolean).join(' · ');
  }
  const cursor = document.getElementById('profile-cursor');
  if (cursor && _profileX && withCursor) {
    const x = _profileX(p.ts).toFixed(1);
    cursor.setAttribute('x1', x); cursor.setAttribute('x2', x);
  }
}

function toggleReplay() {
  if (_rp.timer) { stopReplay(); return; }
  const n = _rp.geo.length;
  if (n < 2) return;
  if (_rp.i >= n - 1) setReplay(0);   // 喺尾撳 ▶ = 由頭播
  const btn = document.getElementById('replay-btn');
  if (btn) btn.textContent = '❚❚';
  // 成條大約 15 秒播完：點少唔好快到睇唔切，點多（15 秒紀錄）唔好慢到要等
  const ms = Math.max(30, Math.min(250, Math.round(15000 / n)));
  _rp.timer = setInterval(() => {
    if (_rp.i >= _rp.geo.length - 1) { stopReplay(); return; }
    setReplay(_rp.i + 1);
  }, ms);
}

function drawTrackMap(pts) {
  const wrap = document.getElementById('track-map-wrap');
  if (!wrap) return;
  stopReplay();
  const bar = document.getElementById('replay-bar');
  const geo = (pts || []).filter(p => p.lat != null && p.lon != null);
  if (!geo.length) {
    // 冇位置點：拆咗個 map（如有），顯示 no-data，唔留舊軌跡
    if (_map) { _map.remove(); _map = null; _trackLayer = null; }
    _rp = { geo: [], i: 0, timer: null, marker: null };
    if (bar) bar.hidden = true;
    wrap.innerHTML = `<div class="loading">${esc(noDataMsg('ac_map_no_data'))}</div>`;
    return;
  }
  if (!_map) {
    wrap.innerHTML = '<div id="track-map"></div>';
    _map = L.map('track-map', { zoomControl: true, attributionControl: true, worldCopyJump: true });
    // CARTO basemap 而家要 API key（冇 key 只回「API KEY REQUIRED」placeholder），
    // 改用免 key 嘅 Esri World Dark Gray：底圖 + 地名 label 兩層。Native 去到 z16，再大就放大顯示。
    L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}', {
      maxZoom: 18, maxNativeZoom: 16,
      attribution: 'Tiles © Esri — Esri, HERE, Garmin, © OpenStreetMap contributors'
    }).addTo(_map);
    L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Reference/MapServer/tile/{z}/{y}/{x}', {
      maxZoom: 18, maxNativeZoom: 16
    }).addTo(_map);
    _trackLayer = L.layerGroup().addTo(_map);
  }
  _trackLayer.clearLayers();
  // 相鄰兩點一段 polyline，色 = 兩點高度平均（pass 通常幾十點，per-segment 冇性能問題）
  for (let i = 1; i < geo.length; i++) {
    const a = geo[i - 1], b = geo[i];
    const alt = (a.alt != null && b.alt != null) ? (a.alt + b.alt) / 2 : (a.alt != null ? a.alt : b.alt);
    L.polyline([[a.lat, a.lon], [b.lat, b.lon]], {
      color: altColor(alt), weight: 2.5, opacity: 0.9,
    }).addTo(_trackLayer);
  }
  const s = geo[0], e = geo[geo.length - 1];
  // 起點 ▲ mint；終點（最後離開覆蓋嗰位）用飛機 icon，指向最後航向
  L.circleMarker([s.lat, s.lon], { radius: 5, color: '#7fffd4', fillColor: '#7fffd4', fillOpacity: 0.9, weight: 1 })
    .bindTooltip(`▲ ${hm(s.ts)}`).addTo(_trackLayer);
  const marker = L.marker([e.lat, e.lon], { icon: planeIconAt(geo, geo.length - 1) })
    .bindTooltip(hm(e.ts)).addTo(_trackLayer);
  // 重播由呢個 icon 接手：slider 預設喺尾（= 以前嘅樣），得一點就冇嘢好播
  _rp = { geo, i: geo.length - 1, timer: null, marker };
  const slider = document.getElementById('replay-pos');
  if (slider) slider.max = String(geo.length - 1);
  if (bar) bar.hidden = geo.length < 2;
  setReplay(geo.length - 1, false);
  _map.invalidateSize();
  // 以接收機做中心、對稱 cover 晒全程軌跡；最少範圍要望到成個東京灣
  let bounds = L.latLngBounds(geo.map(p => [p.lat, p.lon]));
  if (window.RX_CENTER) {
    const rlat = window.RX_CENTER[0], rlon = window.RX_CENTER[1];
    let hLat = 0.45, hLon = 0.50;   // 最少半徑（度）：尾久一帶望落去見到東京灣
    for (const p of geo) {
      hLat = Math.max(hLat, Math.abs(p.lat - rlat));
      hLon = Math.max(hLon, Math.abs(p.lon - rlon));
    }
    bounds = L.latLngBounds([[rlat - hLat, rlon - hLon], [rlat + hLat, rlon + hLon]]);
  }
  _map.fitBounds(bounds, { padding: [20, 20] });
}

async function toggleWatch(a) {
  // 撳 ⭐ watch → POST /api/watch（login-gated；DRF SessionAuth 要 X-CSRFToken，
  // token 由 base.html 嘅 const CSRF 提供）。加 / 刪一條 match_type=icao 嘅 push rule。
  const wb = document.getElementById('watch-btn');
  if (!wb) return;
  const want = !wb.classList.contains('on');
  wb.disabled = true;
  try {
    const r = await fetch('/api/watch', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-CSRFToken': (typeof CSRF !== 'undefined' ? CSRF : '') },
      body: JSON.stringify({ icao: a.icao, on: want, label: a.registration || a.icao }),
    });
    if (r.ok) {
      const on = !!(await r.json()).watched;
      wb.classList.toggle('on', on);
      wb.textContent = on ? '★ ' + (T.ac_watching || 'WATCHING') : '☆ ' + (T.ac_watch || 'WATCH');
    }
  } catch (e) { /* ignore，掣態唔變 */ }
  wb.disabled = false;
}

// 飛機相：經 /api/photo（server 帶正確 UA 攞 planespotters metadata —— planespotters
// 擋瀏覽器 UA，fetch() 又改唔到 UA，所以唔可以純 client 直 fetch）。但張相本身仍然
// 由 browser 直接 load planespotters CDN（唔經、唔存喺我 server）。
// 冇相 / 圖載唔到 → 內置 placeholder，唔留死 link。
function noPhotoSVG() {
  return '<div class="ac-photo-ph">'
    + '<svg viewBox="0 0 24 24"><path fill="currentColor" d="M12 1.6c.6 0 1 .8 1 2.4v6.4l8.6 5v1.8L13 14.6v4.8l2.2 1.6v1.4L12 21.4l-3.2 1L8.8 21 11 19.4v-4.8L2.4 17.2v-1.8l8.6-5V4c0-1.6.4-2.4 1-2.4Z"/></svg>'
    + `<span>${esc(T.ac_no_photo || 'NO PHOTO')}</span></div>`;
}
async function loadPhoto(icao) {
  const box = document.getElementById('ac-photo');
  if (!box) return;
  box.innerHTML = noPhotoSVG();   // 先放 placeholder（fetch 緊 / 冇相都唔會空）
  let ph;
  try {
    const r = await fetch('/api/photo?icao=' + encodeURIComponent(icao));
    if (!r.ok) return;
    ph = (await r.json()).photo;
  } catch (e) { return; }            // fetch fail → 留 placeholder
  if (!ph || !ph.src) return;        // 冇相 → 留 placeholder
  const credit = ph.photographer ? '© ' + ph.photographer + ' · ' : '';
  box.innerHTML = `<a href="${esc(ph.link || '#')}" target="_blank" rel="noopener">`
    + `<img id="ac-photo-img" src="${esc(ph.src)}" alt="${esc(icao)}" loading="lazy">`
    + `<span class="cred">${esc(credit)}planespotters.net</span></a>`;
  const img = document.getElementById('ac-photo-img');
  if (img) img.addEventListener('error', () => { box.innerHTML = noPhotoSVG(); });  // 圖死 link → placeholder
}

async function load() {
  // 新 URL 由 pathname parse ICAO：/aircraft/<icao>/
  const m = location.pathname.match(/^\/aircraft\/([^\/]+)\/?$/);
  const icao = m ? m[1] : '';
  const body = document.getElementById('body');
  if (!icao) { body.innerHTML = `<div class="loading">${esc(T.ac_notfound)}</div>`; return; }
  let a;
  try {
    const r = await fetch('/api/aircraft?icao=' + encodeURIComponent(icao));
    a = r.ok ? await r.json() : null;
  } catch (e) { a = null; }
  if (!a) { body.innerHTML = `<div class="loading">${esc(T.ac_notfound)}</div>`; return; }
  const catIcon = categoryIcon(a.category);
  const name = (catIcon ? catIcon + ' ' : '') + a.icao;
  const route = (a.from || a.to) ? `${esc(a.from || '—')} › ${esc(a.to || '—')}` : null;
  // 登記號碼係外面抄返嚟嘅資料：入 URL 前 encode，入 attribute 前 esc
  const fr24 = 'https://www.flightradar24.com/data/aircraft/'
    + encodeURIComponent((a.registration || icao).toLowerCase());
  const peak = (a.peak_alt != null) ? Math.round(a.peak_alt).toLocaleString() + ' ft' : '—';
  const spd = (a.max_gs != null) ? Math.round(a.max_gs) + ' kt' : '—';
  body.innerHTML = `
    <div class="ac-head">
      <section class="panel"><div class="panel-hdr"><span class="diamond">◆</span>${esc(name)}${a.watched !== undefined ? `<button id="watch-btn" type="button" class="watch-btn${a.watched ? ' on' : ''}">${a.watched ? '★ ' + esc(T.ac_watching || 'WATCHING') : '☆ ' + esc(T.ac_watch || 'WATCH')}</button>` : ''}</div>
        <div class="panel-body"><div class="kv">
          ${kvRow(T.map_reg, esc(a.registration))}
          ${kvRow(T.map_type, esc(a.aircraft_type))}
          ${kvRow(T.ac_category, esc(catLabel(a.category)))}
          ${kvRow(T.map_op, esc(a.operator))}
          ${kvRow(T.ac_op_country, esc(a.operator_country))}
          ${kvRow(T.map_country, esc(a.country))}
          ${kvRow(T.ac_col_from, esc(a.from))}
          ${kvRow(T.ac_col_to, esc(a.to))}
          ${kvRow(T.ac_samples, a.samples ? esc(a.samples.toLocaleString()) : '')}
          ${kvRow('ICAO', esc(a.icao))}
          <div class="row"><div class="k">FR24</div><div class="v"><a href="${esc(fr24)}" target="_blank" rel="noopener">${esc(T.map_fr24)} ↗</a></div></div>
        </div>${srcBadge(a)}</div>
      </section>
      <div><div class="stats-grid">
        ${statCard(T.ac_total_passes, (a.total_passes||0).toLocaleString(), '')}
        ${statCard(T.ac_days, a.days||0, '')}
        ${statCard(T.ac_peak_alt, peak, '')}
        ${statCard(T.ac_max_spd, spd, '')}
        ${statCard(T.ac_first_seen, ymd(a.first_seen), hm(a.first_seen))}
        ${statCard(T.ac_last_seen, ymd(a.last_seen), hm(a.last_seen))}
      </div><div class="ac-photo" id="ac-photo"></div></div>
    </div>
    <section class="panel"><div class="panel-hdr"><span class="diamond">◆</span>${esc(T.ac_routes_hdr || 'ROUTE HISTORY')}</div>
      <div class="panel-body">${renderRouteHistory(a.route_history)}</div></section>
    <section class="panel"><div class="panel-hdr"><span class="diamond">◆</span>${esc(T.ac_daily_hdr)}</div>
      <div class="panel-body">${renderHist(a.daily)}</div></section>
    <section class="panel"><div class="panel-hdr"><span class="diamond">◆</span>${esc(T.ac_profile_hdr)}</div>
      <div class="panel-body">
        <div class="profile-bar">
          <label for="pass-pick">${esc(T.ac_profile_pick)}</label>
          <select id="pass-pick"></select>
          <span class="track-src" id="track-src"></span>
          <span class="legend">
            <span><i style="background:var(--mint)"></i>${esc(T.ac_profile_alt_lbl)}</span>
            <span><i style="background:var(--amber)"></i>${esc(T.ac_profile_gs_lbl)}</span>
          </span>
        </div>
        <div id="profile-wrap"><div class="loading">${esc(T.loading)}</div></div>
      </div></section>
    <section class="panel"><div class="panel-hdr"><span class="diamond">◆</span>${esc(T.ac_map_hdr)}</div>
      <div class="panel-body">
        <div id="track-map-wrap"><div class="loading">${esc(T.loading)}</div></div>
        <div class="replay-bar" id="replay-bar" hidden>
          <button type="button" class="replay-btn" id="replay-btn" title="${esc(T.ac_replay || 'REPLAY')}" aria-label="${esc(T.ac_replay || 'REPLAY')}">▶\uFE0E</button>
          <input type="range" id="replay-pos" min="0" max="0" step="1" value="0" aria-label="${esc(T.ac_replay || 'REPLAY')}">
          <span class="replay-info" id="replay-info"></span>
        </div>
      </div></section>
    <section class="panel"><div class="panel-hdr"><span class="diamond">◆</span>${esc(T.ac_passes_hdr)}</div>
      <div class="panel-body" style="overflow-x:auto">
        <table class="ptable" id="pass-table"><thead><tr>
          <th data-sort="date">${esc(T.ac_col_date)}</th><th>${esc(T.ac_col_time)}</th><th data-sort="flight">${esc(T.ac_col_flight)}</th>
          <th data-sort="from">${esc(T.ac_col_from)}</th><th data-sort="to">${esc(T.ac_col_to)}</th>
          <th class="r" data-sort="alt">${esc(T.ac_col_alt)}</th><th class="r" data-sort="spd">${esc(T.ac_col_spd)}</th><th class="r" data-sort="samples">${esc(T.ac_col_samples)}</th>
        </tr></thead><tbody id="pass-rows"></tbody></table>
        <div class="est-note" id="pass-est-note" hidden>${esc(T.ac_dest_est_note || '')}</div>
        <div class="pager" id="pass-pager"></div>
      </div></section>`;
  _icao = a.icao;
  _rawSince = a.raw_since || null;   // retained raw 最舊一筆；老過呢個嘅 pass = raw 已 prune
  _trackSince = a.track_since || null;   // 接收機歷史鏡像由幾時起有（用唔到鏡像就係 null）
  const rb = document.getElementById('replay-btn');
  if (rb) rb.addEventListener('click', toggleReplay);
  const rs = document.getElementById('replay-pos');
  if (rs) rs.addEventListener('input', () => { stopReplay(); setReplay(parseInt(rs.value, 10)); });
  loadPhoto(a.icao);                 // planespotters 相（client-side，冇相有 placeholder）
  const wb = document.getElementById('watch-btn');
  if (wb) wb.addEventListener('click', () => toggleWatch(a));
  const sel = document.getElementById('pass-pick');
  if (sel) sel.addEventListener('change', () => loadProfile(parseInt(sel.value, 10)));
  // 通過履歴 server 分頁（揭全部歷史）+ 表頭 server 排序。第一頁由 /api/aircraft 直接帶返。
  const psize = a.page_size || (typeof PAGE_SIZE !== 'undefined' ? PAGE_SIZE : 50);
  pagedTable({
    fetchPage: (page, sort) => fetch(`/api/aircraft/passes?icao=${encodeURIComponent(_icao)}&page=${page}&sort=${encodeURIComponent(sort)}`).then(r => r.ok ? r.json() : null),
    renderRows: renderPassRows,
    controls: document.getElementById('pass-pager'),
    table: document.getElementById('pass-table'),
    initial: {
      rows: a.passes || [], total: a.passes_total || 0, page: 1, page_size: psize,
      total_pages: Math.max(1, Math.ceil((a.passes_total || 0) / psize)), sort: '',
    },
    onRendered: () => {
      // 每次（初載 / 揭頁 / 排序）都 load 當前頁第一條 pass，令 profile / map /
      // highlight / dropdown 同當前頁一致，唔好留低舊頁嗰條 stale 圖。
      if (_passes.length) loadProfile(0);
      else {
        document.getElementById('profile-wrap').innerHTML = `<div class="loading">${esc(T.ac_profile_no_data)}</div>`;
        document.getElementById('track-map-wrap').innerHTML = `<div class="loading">${esc(T.ac_map_no_data)}</div>`;
      }
    },
  });
}
load();
