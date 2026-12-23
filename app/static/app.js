/* FoundFM front-end: hash-routed, no build step, no external requests. */
(() => {
'use strict';

let TZ = 'UTC', TZ_OFF = 0;
const DAY = 86400;
const $ = (s, el = document) => el.querySelector(s);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const fmt = n => Number(n || 0).toLocaleString('en-US');
let dateFmt, dtFmt, isoFmt;
function initTz(name, offset) {
  TZ = name; TZ_OFF = offset;
  dateFmt = new Intl.DateTimeFormat('en-GB', { timeZone: TZ, day: 'numeric', month: 'short', year: 'numeric' });
  isoFmt = new Intl.DateTimeFormat('sv-SE', { timeZone: TZ });   // 2026-01-31
  dtFmt = new Intl.DateTimeFormat('en-GB', { timeZone: TZ, day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false });
}
initTz('UTC', 0);
const fdate = ts => dateFmt.format(ts * 1000);
const fdt = ts => dtFmt.format(ts * 1000).replace(',', '');
const clean = o => Object.fromEntries(Object.entries(o || {}).filter(([, v]) => v !== null && v !== undefined && v !== ''));

// Answers computed from the whole library are kept for a minute: going back to a page, or re-rendering it when edit mode
// changes, asks nothing. Emptied by every edit and by a new scrobble (`forget`). Pages must not change these objects.
const KEEP = /^\/api\/(summary|years|period|top|timeline|scrobbles|genres|heatmap|dist|admin\/(no-album|compilations|singles|duplicates|mb-missing|cleanup-counts|history))$/;
const KEEP_MS = 60000;
let answers = new Map();
const forget = () => { answers = new Map(); };
async function fetchJson(url, path) {
  const r = await fetch(url);
  if (!r.ok) {
    const why = r.status === 400 && (await r.json().catch(() => ({}))).error;   // the server says what is wrong with the request
    throw Object.assign(new Error(why || `${path}: HTTP ${r.status}`), { status: r.status });
  }
  return r.json();
}
function api(path, params, { fresh = false } = {}) {
  const qs = new URLSearchParams(clean(params)).toString(), url = path + (qs ? '?' + qs : '');
  if (!KEEP.test(path)) return fetchJson(url, path);
  const old = answers.get(url), now = Date.now();
  if (!fresh && old && now - old.t < KEEP_MS) return old.p;
  const mine = answers, p = fetchJson(url, path);
  mine.set(url, { p, t: now });
  p.catch(() => mine.delete(url));
  return p;
}

let S = null;          // /api/summary
let YEARS = [];        // /api/years items

// what the user chose on the pages, kept in this browser
const saved = {
  get(k, def) { try { const v = localStorage.getItem('ffm.' + k); return v === null ? def : JSON.parse(v); } catch { return def; } },
  set(k, v) { try { localStorage.setItem('ffm.' + k, JSON.stringify(v)); } catch { /* private mode */ } },
};

/* ---------------------------------------------------------------- period */
const PERIODS = [['7d', '7D', 7], ['1m', '1M', 30], ['3m', '3M', 91], ['6m', '6M', 182], ['12m', '12M', 365], ['all', 'All', 0]];
let period = (() => { try { return localStorage.getItem('ffm.period') || '12m'; } catch { return '12m'; } })();

function yearRange(y) {
  const off = TZ_OFF;
  return { from: Date.UTC(y, 0, 1) / 1000 - off, to: Date.UTC(y + 1, 0, 1) / 1000 - off - 1 };
}
function periodRange() {
  if (period === 'all') return { from: null, to: null, label: `${fdate(S.first_ts)} – ${fdate(S.last_ts)}` };
  if (/^y\d{4}$/.test(period)) {
    const r = yearRange(+period.slice(1));
    return { ...r, label: period.slice(1) };
  }
  const p = PERIODS.find(x => x[0] === period) || PERIODS[4];
  const to = S.last_ts, from = to - p[2] * DAY;
  return { from, to, label: `${fdate(from)} – ${fdate(to)}` };
}
let keepScroll = false;
function setPeriod(p) {
  period = p; keepScroll = true;
  try { localStorage.setItem('ffm.period', p); } catch { /* private mode */ }
  route();
}
const isYear = () => /^y\d{4}$/.test(period);
const countedBack = () => period !== 'all' && !isYear();
function periodSeg() {
  const yr = isYear() ? period.slice(1) : '';
  const opts = YEARS.slice().reverse().map(y => `<option value="${y.year}" ${String(y.year) === yr ? 'selected' : ''}>${y.year}</option>`).join('');
  return `<div class="seg" id="pbar">${PERIODS.map(p => `<button data-p="${p[0]}" class="${period === p[0] ? 'on' : ''}">${p[1]}</button>`).join('')}
    <select id="ysel" class="${yr ? 'on' : ''}" aria-label="Year"><option value="">Year</option>${opts}</select></div>`;
}
// the dates stand beside the buttons, so a longer or shorter text moves nothing
function periodBar(cls = '') {
  return `<div class="per ${cls}">${periodSeg()}<span class="range"${countedBack() ? ' title="Counted back from the last scrobble"' : ''}>${esc(periodRange().label)}</span></div>`;
}

/* ---------------------------------------------------------------- art + image loader */
const hue = id => (id * 47) % 360;
const initials = n => (String(n).match(/[\p{L}\p{N}]+/gu) || ['?']).slice(0, 2).map(w => w[0]).join('').toUpperCase();
function art(kind, id, name, shape = 'sq', size) {
  const cls = kind === 'artist' ? 'round' : shape, key = `${kind}/${id}`, u = knownImg(key);
  return `<div class="art ${cls}" style="--h:${hue(id)}${size ? `;--s:${size}px` : ''}"${u === undefined ? ` data-img="${key}"` : ''}><span class="ini">${esc(initials(name))}</span>${u ? `<img class="in" src="${u}" alt="" decoding="sync">` : ''}</div>`;
}
let imgEpoch = (() => { try { return +localStorage.getItem('ffm.imgv') || 0; } catch { return 0; } })();
const bumpImg = () => { imgEpoch = Date.now(); urlCache.clear(); tmpCache.clear(); try { localStorage.setItem('ffm.imgv', imgEpoch); } catch { /* ignore */ } };
const urlCache = new Map();
const tmpCache = new Map();   // provisional answers (a track's fallback image), good for TMP_MS
const TMP_MS = 20000;
// an image seen before is part of the HTML (no request, no fade-in); undefined = not known yet, null = there is none
function knownImg(key) {
  if (urlCache.has(key)) return urlCache.get(key);
  const t = tmpCache.get(key);
  return t && Date.now() - t.t < TMP_MS ? t.u : undefined;
}
const imgQ = []; let imgActive = 0;
const io = new IntersectionObserver(es => es.forEach(e => {
  if (e.isIntersecting) { io.unobserve(e.target); imgQ.push([e.target, 0]); pump(); }
}), { rootMargin: '300px' });
function hookImages(root = document) {
  root.querySelectorAll('[data-img]:not([data-hooked])').forEach(el => { el.dataset.hooked = '1'; io.observe(el); });
}
function show(el, url) {
  if (!el.isConnected) return;
  const im = new Image(); im.alt = ''; im.src = url;
  im.onload = () => im.classList.add('in');
  el.appendChild(im);
}
function pump() {
  while (imgActive < 4 && imgQ.length) {
    const [el, tries] = imgQ.shift();
    if (!el.isConnected) continue;
    const key = el.dataset.img;
    const known = knownImg(key);
    if (known !== undefined) { if (known) show(el, known); continue; }
    imgActive++;
    fetch('/img/' + key + (imgEpoch ? `?v=${imgEpoch}` : '')).then(async r => {
      // a track borrowing its artist's image (or having none) is provisional: the album's cover may arrive later
      const final = r.headers.get('X-Img-Final') !== '0';
      const keep = (u) => (final ? urlCache.set(key, u) : tmpCache.set(key, { u, t: Date.now() }));
      if (r.status === 200) { const u = URL.createObjectURL(await r.blob()); keep(u); show(el, u); }
      else if (r.status === 202 && tries < 10) setTimeout(() => { imgQ.push([el, tries + 1]); pump(); }, 1200 + tries * 500);
      else if (r.status === 404) keep(null);
    }).catch(() => { }).finally(() => { imgActive--; pump(); });
  }
}

/* ---------------------------------------------------------------- charts */
function niceStep(m, ticks = 4) {
  const raw = Math.max(m, 1) / ticks, p = 10 ** Math.floor(Math.log10(raw));
  return ([1, 2, 2.5, 5, 10].map(x => x * p).find(s => s >= raw)) || p * 10;
}
const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
function keyLabel(k, unit) {
  if (unit === 'year' || unit === 'raw') return k;
  if (unit === 'month') { const [y, m] = k.split('-'); return `${MON[+m - 1]} ${y}`; }
  const [y, m, d] = k.split('-'); return `${+d} ${MON[+m - 1]} ${y}`;
}
function axisLabel(k, unit) {
  if (unit === 'year' || unit === 'raw') return k;
  if (unit === 'month') { const [y, m] = k.split('-'); return `${MON[+m - 1]} '${y.slice(2)}`; }
  const [, m, d] = k.split('-'); return `${+d} ${MON[+m - 1]}`;
}
// fit: W and h are the real pixels of the container, so labels are spaced by width and long month axes carry years only
function barChart(items, { unit = 'month', h = 190, W = 1100, noun = 'scrobbles', link, fit = false, wave = false } = {}) {
  if (!items.length) return '<div class="muted" style="padding:30px 0;text-align:center">No scrobbles in this period</div>';
  const L = fit ? 40 : 44, R = fit ? 0 : 6, B = 22, T = 8, pw = W - L - R, ph = h - B - T;
  const max = Math.max(...items.map(i => i.c), 1), step = Math.max(1, niceStep(max)), top = Math.ceil(max / step) * step;
  const n = items.length, bw = pw / n, gap = fit ? bw * 0.28 : Math.min(bw * 0.2, 3);
  let g = '';
  for (let v = 0; v <= top + 1e-9; v += step) {
    const y = T + ph - (v / top) * ph;
    g += `<line class="gl" x1="${L}" x2="${W - R}" y1="${y}" y2="${y}"/><text class="ax" x="${L - 8}" y="${y + 4}" text-anchor="end">${fmt(v)}</text>`;
  }
  const years = fit && unit === 'month' && n > 30;
  const every = fit ? Math.max(1, Math.ceil((unit === 'raw' ? 26 : unit === 'year' ? 44 : 64) / bw)) : Math.max(1, Math.ceil(n / 9));
  const yearStep = Math.max(1, Math.ceil(44 / (bw * 12)));
  let bars = '', xs = '';
  wave = wave && n > 1;
  const pts = items.map((it, i) => [L + (i + .5) * bw, T + ph - (it.c / top) * ph]);
  items.forEach((it, i) => {
    const x = L + i * bw, bh = (it.c / top) * ph, tip = `<b>${fmt(it.c)}</b> ${noun} · ${keyLabel(it.k, unit)}`;
    // a chart with a handful of slots must not turn into one wall of colour: bars are at most 56 units wide, centred in their slot
    const bwid = Math.max(Math.min(bw - gap, 56), 1);
    if (it.c > 0 && !wave) bars += `<rect class="b ${barShade(it.c, max)}" x="${x + (bw - bwid) / 2}" y="${T + ph - bh}" width="${bwid}" height="${Math.max(bh, 1)}" rx="1.5"/>`;
    bars += `<rect class="hit" ${link ? `data-go="${esc(link(it))}" style="cursor:pointer"` : ''} data-tip="${esc(tip)}" x="${x}" y="${T}" width="${bw}" height="${ph}"/>`;
    if (wave) bars += `<circle class="dot" cx="${pts[i][0]}" cy="${pts[i][1]}" r="4.5"/>`;
    const label = years ? (it.k.endsWith('-01') && +it.k.slice(0, 4) % yearStep === 0 ? it.k.slice(0, 4) : '') : i % every === 0 ? axisLabel(it.k, unit) : '';
    if (label) xs += `<text class="ax" x="${x + bw / 2}" y="${h - 5}" text-anchor="middle">${esc(label)}</text>`;
  });
  return `<svg viewBox="0 0 ${W} ${h}" role="img" aria-label="${wave ? 'Line' : 'Bar'} chart">${g}${wave ? waveShape(pts, T + ph - (max / top) * ph, T + ph) : ''}${bars}${xs}</svg>`;
}
// a smooth line through the points that never swings past them (monotone cubic), so it stays above zero and under the peak;
// its colour goes by height, in the shades of the bars
function waveShape(p, peak, zero) {
  const n = p.length, dx = p[1][0] - p[0][0], d = p.slice(1).map((q, i) => (q[1] - p[i][1]) / dx);
  const m = p.map((_, i) => (i === 0 ? d[0] : i === n - 1 ? d[n - 2] : d[i - 1] * d[i] <= 0 ? 0 : 2 * d[i - 1] * d[i] / (d[i - 1] + d[i])));
  const r = v => Math.round(v * 10) / 10;
  const line = `M${r(p[0][0])} ${r(p[0][1])}` + p.slice(1).map((q, i) => `C${r(p[i][0] + dx / 3)} ${r(p[i][1] + m[i] * dx / 3)} ${r(q[0] - dx / 3)} ${r(q[1] - m[i + 1] * dx / 3)} ${r(q[0])} ${r(q[1])}`).join('');
  const fade = (id, o) => `<linearGradient id="${id}" gradientUnits="userSpaceOnUse" x1="0" x2="0" y1="${peak}" y2="${zero}">${[7, 6, 5, 4, 3].map((s, i) => `<stop offset="${i / 4}" style="stop-color:var(--h${s});stop-opacity:${o(i / 4)}"/>`).join('')}</linearGradient>`;
  return `<defs>${fade('wvl', () => 1)}${fade('wvf', t => r(.5 - t * .4))}</defs><path d="${line}L${r(p[n - 1][0])} ${zero}L${r(p[0][0])} ${zero}z" fill="url(#wvf)"/><path class="wave" d="${line}" stroke="url(#wvl)"/>`;
}

/* tooltip + click-through on charts */
const tip = $('#tip');
document.addEventListener('mouseover', e => {
  const t = e.target.closest('[data-tip]');
  if (!t) return;
  tip.innerHTML = t.getAttribute('data-tip'); tip.hidden = false;
});
document.addEventListener('mousemove', e => {
  if (tip.hidden) return;
  const x = Math.min(e.clientX + 14, innerWidth - tip.offsetWidth - 8);
  tip.style.left = x + 'px'; tip.style.top = (e.clientY - 34) + 'px';
});
document.addEventListener('mouseout', e => { if (e.target.closest('[data-tip]')) tip.hidden = true; });
document.addEventListener('click', e => {
  const go = e.target.closest('[data-go]');
  if (go) { location.hash = go.getAttribute('data-go'); return; }
  const pb = e.target.closest('#pbar button');
  if (pb) setPeriod(pb.dataset.p);
  if (!e.target.closest('.search')) hideResults();
});
document.addEventListener('change', e => {
  if (e.target.id === 'ysel') setPeriod(e.target.value ? 'y' + e.target.value : '12m');
});

/* ---------------------------------------------------------------- components */
const link = (kind, id, text, cls = '') => `<a href="#/${kind}/${id}" class="${cls}">${esc(text)}</a>`;

const plays = n => `${fmt(n)} scrobble${n === 1 ? '' : 's'}`;
const sec = (title, body, more) => `<section class="sec"><div class="sec-h"><h2>${title}</h2>${more ? `<a href="${more[0]}">${more[1]}</a>` : ''}</div>${body}</section>`;
function dur(L) {   // L = {est_seconds, coverage}
  if (!L || !L.est_seconds) return ['—', 'No track length is known yet (MusicBrainz lookups are still running, or it has none for these tracks)'];
  const h = L.est_seconds / 3600;
  const v = h >= 100 ? fmt(Math.round(h)) + ' h' : h >= 1 ? h.toFixed(1) + ' h' : Math.round(L.est_seconds / 60) + ' min';
  const pct = Math.round(L.coverage * 100);
  return [(pct < 100 ? '≈ ' : '') + v, `Based on ${pct}% of scrobbles with a known track length (MusicBrainz, else Discogs, else Deezer)${pct < 100 ? '; the rest is extrapolated' : ''}`];
}

const MBF = (k, v) => v ? `<div class="kv"><span>${k}</span><b>${esc(v)}</b></div>` : '';
const chips = (arr, cls = '') => arr && arr.length ? `<div class="chips ${cls}">${arr.map(x => `<span>${esc(x)}</span>`).join('')}</div>` : '';
function mmss(ms) { if (!ms) return ''; const s = Math.round(ms / 1000); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`; }
// every field comes from MusicBrainz, else Discogs, else Deezer, else iTunes; the note below says what the others added
function mergedAbout(kind, e) {
  const { mb: m, discogs: dg, deezer: dz, itunes: it } = e, KEYS = ['mb', 'dg', 'dz', 'it'], from = { mb: [], dg: [], dz: [], it: [] };
  const credit = (i, label) => { const k = from[KEYS[i]], n = /^[A-Z]+$/.test(label) ? label : label.toLowerCase().replace(' on deezer', ''); if (!k.includes(n)) k.push(n); };
  const take = (label, ...vals) => {   // vals in the order of KEYS
    const i = vals.findIndex(v => v != null && v !== '' && !(Array.isArray(v) && !v.length));
    if (i < 0) return null;
    credit(i, label);
    return vals[i];
  };
  const row = (label, ...vals) => { const v = take(label, ...vals); return MBF(label, Array.isArray(v) ? v.join(', ') : v); };
  const lines = (label, list) => (list?.length ? `<div class="kv"><span>${label}</span><b class="kv-l">${list.map(([t, ...x]) => `<span title="${esc(t)}"><i>${esc(t)}</i>${x.filter(Boolean).map(v => ` · ${esc(v)}`).join('')}</span>`).join('')}</b></div>` : '');
  // lists every source adds to, without repeats
  const union = (label, max, ...lists) => {
    const seen = new Set(), out = [];
    lists.forEach((l, i) => (l || []).forEach(x => { const k = tkey(x); if (x && !seen.has(k) && out.length < max) { seen.add(k); out.push(x); credit(i, label); } }));
    return out;
  };
  const label = l => l.name + (l.catno && l.catno !== 'none' ? ` (${l.catno})` : '');
  const land = c => ({ XE: 'Europe', XW: 'Worldwide' }[c] || (/^[A-Z]{2}$/.test(c || '') ? new Intl.DisplayNames('en', { type: 'region' }).of(c) : c));
  const cap = t => t && (t === 'ep' ? 'EP' : t[0].toUpperCase() + t.slice(1));
  const genres = union('Genres', 8, m?.genres, [...(dg?.styles || []), ...(dg?.genres || [])], dz?.genres, [it?.genre]).map(g => g.toLowerCase());
  const tags = (m?.tags || []).filter(t => !genres.some(g => tkey(g) === tkey(t))).slice(0, 8), near = genres.length || tags.length ? null : e.near;
  const rating = m?.rating ? `${m.rating} / 5` : '';
  let kv, text = '';
  if (kind === 'artist') {
    text = take('Profile', null, dg?.profile);
    kv = row('Type', [m?.type, m?.gender].filter(Boolean).join(' · ')) + row('Country', m?.area || land(m?.country)) + row('Origin', m?.begin_area)
      + row(m?.type === 'Person' ? 'Born' : 'Formed', m?.begin) + (m?.ended ? row('Ended', m.end) : '') + row('Real name', null, dg?.realname)
      + MBF('Also known as', union('Other names', 8, m?.aliases, dg?.aliases).join(', ')) + row('Members', null, dg?.members) + row('Member of', null, dg?.groups)
      + row('Note', m?.disambiguation) + row('Rating', rating)
      + row('Releases on Deezer', null, null, dz?.nb_album || null) + row('Fans on Deezer', null, null, dz?.nb_fan ? fmt(dz.nb_fan) : '')
      + lines('Latest releases', take('Latest releases', null, null, dz?.releases)?.slice(0, 6).map(r => [r.title, cap(r.type), (r.date || '').slice(0, 4)]));
  } else if (kind === 'track') {
    // editions under one title are one line, with the earliest date (the API sends only the first few releases, so no count)
    const eds = new Map();
    (m?.releases || []).forEach(r => { const x = eds.get(r.title) || { date: '' }; if (r.date && (!x.date || r.date < x.date)) x.date = r.date; eds.set(r.title, x); });
    kv = row('Length', mmss(m?.length_ms), null, mmss(dz?.length), mmss(it?.length)) + (m?.first_release ? row('First released', m.first_release) : row('Released', null, null, dz?.released, it?.released))
      + row('Appears on', m?.release_count ? `${m.release_count} release${m.release_count === 1 ? '' : 's'}` : '')
      + row('ISRC', m?.isrcs, null, dz?.isrc) + row('BPM', null, null, dz?.bpm) + row('Work', m?.works) + row('Note', m?.disambiguation) + row('Rating', rating)
      + row('Credits', (m?.credits || []).map(c => `${c.name} (${c.role})`))
      + (eds.size ? lines('Releases', [...eds].map(([t, x]) => [t, x.date])) : row('Album', null, null, dz?.album, it?.album));
  } else {
    kv = row('Release type', [m?.type, ...(m?.secondary || [])].filter(Boolean).join(' · '), null, cap(dz?.type))
      + (m?.first_release && !m.date ? '' : row('Released', m?.date, dg?.released || dg?.year, dz?.released)) + row('First released', m?.first_release)
      + row('Country', land(m?.country), dg?.country) + row('Label', (m?.labels || []).map(label), (dg?.labels || []).map(label), dz?.label)
      + row('Format', m?.formats, dg?.formats?.join('; ')) + row('Tracks', m?.track_count || null, dg?.tracklist?.length || null, dz?.nb_tracks || dz?.tracklist?.length)
      + row('Length', null, null, dz?.duration ? `${Math.round(dz.duration / 60)} min` : '') + row('Barcode', m?.barcode, dg?.barcode, dz?.upc) + row('Status', m?.status)
      + row('Rating', rating);
  }
  const notes = [], names = { dg: 'Discogs', dz: 'Deezer', it: 'iTunes' }, first = { dg, dz, it };
  const main = m ? null : Object.keys(names).find(k => first[k]);
  if (main) notes.push(`From ${names[main]}: MusicBrainz has no match for this ${kind}. ${main === 'dg' && dg.pinned ? 'Linked by you' : 'Matched by name'}.`);
  Object.keys(names).forEach(k => { if (k !== main && from[k].length) notes.push(`Added from ${names[k]}: ${from[k].join(', ')}.`); });
  if (near) notes.push(`Genres of ${near.of}.`);
  if (dg) notes.push(`Data provided by <a href="${esc(dg.url)}" target="_blank" rel="noopener">Discogs</a>.`);   // its API terms ask for this line
  return sec('About', `<div class="about">${chips(near ? near.genres.map(g => g.toLowerCase()) : genres, 'g')}${chips(tags, 't')}${text ? `<p class="dg-prof">${esc(text)}</p>` : ''}
    <div class="kvs">${kv}</div>${siteLinks(e.links)}${notes.length ? `<p class="muted dg-src">${notes.join(' ')}</p>` : ''}</div>`);
}
// one logo per site; sites without a logo open as names behind the last button
function siteLinks(all) {
  const a = (l, cls, body) => `<a ${cls}href="${esc(l.url)}" target="_blank" rel="noopener noreferrer"${l.site ? ` data-tip="${esc(esc(l.name))}" aria-label="${esc(l.name)}"` : ''}>${body}</a>`;
  const logo = l => { const [c, d] = FFM_ICONS[l.site]; return a(l, 'class="site" ', `<svg viewBox="0 0 24 24" fill="${c}" aria-hidden="true"><path d="${d}"/></svg>`); };
  const known = (all || []).filter(l => FFM_ICONS[l.site]), rest = (all || []).filter(l => !FFM_ICONS[l.site]);
  if (!known.length && !rest.length) return '';
  const more = rest.length ? `<details class="site-more"><summary data-tip="More links">+${rest.length}</summary><div>${rest.map(l => a(l, '', esc(l.name))).join('')}</div></details>` : '';
  return `<div class="lns">${known.map(logo).join('')}${more}</div>`;
}
function aboutBlock(kind, e) {
  if (e.mb || e.discogs || e.deezer || e.itunes) return mergedAbout(kind, e);
  if (e.discogs_updating) return sec('About', '<div class="muted">Updating from Discogs… (its data is shown at most six hours old; this page refreshes when the new answer is in)</div>');
  return sec('About', `<div class="muted">No MusicBrainz match yet. The lookup runs in the background, most-played first. FoundFM also asks ${e.discogs_on && kind !== 'track' ? 'Discogs and Deezer' : 'Deezer'}; what they find shows here when the match is clear.</div>${siteLinks(e.links)}`);
}

/* ---------------------------------------------------------------- pages */
const PLAY = '<svg viewBox="0 0 24 24" width="1em" height="1em" aria-hidden="true"><path d="M8 5.5v13l11-6.5z" fill="currentColor"/></svg>';
const playLink = (cls, kind, name, artist) => `<a class="${cls}" href="https://open.spotify.com/search/${encodeURIComponent([artist, name].filter(Boolean).join(' '))}/${kind}s" target="_blank" rel="noopener noreferrer" title="Find in Spotify" aria-label="Find “${esc(name)}” in Spotify">${PLAY}</a>`;

/* the overview's sized parts (chart, calendar, artist / album rails) are drawn after the page is in the DOM and
   again whenever its width changes */
const WEEKS = 52, ROWS = 8;
let OV = null, ovView = saved.get('overview', 'chart');
// a calendar's days as UTC midnights of the local dates; start = the Monday its first column begins with
const mondayOf = t => t - (new Date(t * 1000).getUTCDay() + 6) % 7 * DAY;
const spanOf = (first, last) => { const start = mondayOf(first); return { start, first, last, weeks: Math.floor((last - start) / DAY / 7) + 1 }; };
const yearSpan = y => spanOf(Date.UTC(y, 0, 1) / 1000, Date.UTC(y, 11, 31) / 1000);
// the overview's calendar: the chosen year, else the last 52 weeks
function calSpan() {
  if (isYear()) return yearSpan(+period.slice(1));
  const last = Math.floor((S.last_ts + TZ_OFF) / DAY) * DAY;
  return spanOf(mondayOf(last) - (WEEKS - 1) * 7 * DAY, last);
}
const calFoot = (label, streak, best, when) => `<span>${label}</span><span><b>${fmt(streak)} day${streak === 1 ? '' : 's'}</b> longest streak ${when}</span><span><b>${fmt(best.count)}</b> best day ${when}${best.date ? ` · ${keyLabel(best.date, 'day')}` : ''}</span>`;
// longest run of days with scrobbles and the best day of a calendar's days
function calFacts(days) {
  let streak = 0, run = 0, prev = 0, best = null;
  for (const k of Object.keys(days).sort()) {
    const t = Date.parse(k) / 1000;
    run = t - prev === DAY ? run + 1 : 1; prev = t;
    streak = Math.max(streak, run);
    if (!best || days[k] > best.count) best = { date: k, count: days[k] };
  }
  return { streak, best: best || { date: null, count: 0 } };
}
async function pOverview(token) {
  const r = periodRange(), pr = { from: r.from, to: r.to };
  const days = r.from ? (r.to - r.from) / DAY : (S.last_ts - S.first_ts) / DAY;
  const unit = days <= 100 ? 'day' : 'month';
  const span = calSpan();
  const [st, ta, tal, tt, tl, rec, gen, heat] = await Promise.all([
    api('/api/period', pr), api('/api/top', { type: 'artists', limit: 16, ...pr }), api('/api/top', { type: 'albums', limit: 20, ...pr }),
    api('/api/top', { type: 'tracks', limit: ROWS, ...pr }), api('/api/timeline', { unit, ...pr }), api('/api/scrobbles', { limit: ROWS }),
    api('/api/genres', { limit: ROWS, ...pr }), api('/api/heatmap', isYear() ? { year: period.slice(1) } : { from: span.first - TZ_OFF }),
  ]);
  if (token !== tokenNow) return null;
  OV = { tl: tl.items, unit, heat: heat.days, span };
  const [time, timeTip] = dur(st.listened);
  const kv = (l, v, title) => `<div class="ov-kv"${title ? ` title="${esc(title)}"` : ''}><span>${l}</span><b>${v}</b></div>`;
  const none = `<div class="muted">${st.scrobbles ? 'No albums tagged in this period' : 'No scrobbles in this period'}</div>`;
  const head = (title, more) => `<div class="ov-h"><h2>${title}</h2>${more ? `<a href="${more[0]}">${more[1]}</a>` : ''}</div>`;
  const yr = isYear() ? period.slice(1) : '';
  const cal = yr ? calFacts(heat.days) : { streak: S.longest_streak, best: S.best_day };
  return `
    <section class="ov-stat">
      <div class="ov-sum">
        <div class="ov-lb">Scrobbles</div>
        <div class="ov-big">${fmt(st.scrobbles)}</div>
        <div class="ov-rng"${countedBack() ? ' title="Counted back from the last scrobble"' : ''}>${esc(r.label)}</div>
        <div class="ov-kvs">${kv('Artists', fmt(st.artists))}${kv('Albums', fmt(st.albums))}${kv('Tracks', fmt(st.tracks))}${kv('Active days', fmt(st.active_days))}
          ${kv('Per active day', st.active_days ? (st.scrobbles / st.active_days).toFixed(1) : '0')}${kv('Time listened', time, timeTip)}</div>
      </div>
      <div class="ov-vw">
        <div class="ov-vh">
          <div class="seg" id="ovtabs"><button data-v="chart">Per ${unit}</button><button data-v="cal">Calendar</button></div>
          ${periodSeg()}
        </div>
        <div class="ov-pane" id="ovchart"></div>
        <div class="ov-pane" id="ovcal"><div class="ov-cal"></div>
          <div class="ov-calf">${calFoot(yr || `Last ${WEEKS} weeks`, cal.streak, cal.best, yr ? `in ${yr}` : 'ever')}</div></div>
      </div>
    </section>
    <section class="ov-sec">${head('Top artists', ['#/artists', 'View all'])}
      ${ta.items.length ? `<div class="ov-rail" data-min="250" data-least="2">${ta.items.map(a => artistCard(a, 220)).join('')}</div>` : none}</section>
    <section class="ov-sec">${head('Top albums', ['#/albums', 'View all'])}
      ${tal.items.length ? `<div class="ov-rail" data-min="190" data-least="2">${tal.items.map(a => albumCard(a, 190)).join('')}</div>` : none}</section>
    <section class="ov-sec ov-trip">
      <div>${head('Latest scrobbles', ['#/scrobbles', 'Full history'])}<div class="ov-list">${rec.items.map(it => latestRow(it)).join('') || '<div class="muted">No scrobbles yet</div>'}</div></div>
      <div>${head('Top tracks', ['#/tracks', 'View all'])}<div class="ov-list">${tt.items.map(t => trackRow(t, tt.max)).join('') || none}</div></div>
      <div>${head('Top genres', ['#/stats', 'View all'])}<div class="ov-list">${gen.items.map((g, i) => `<div class="lr gr"><span class="t">${esc(g.name)}</span>${ovBar(g.c, gen.items[0].c)}<span class="cn">${fmt(g.c)}</span></div>`).join('')
        || `<div class="muted">${st.scrobbles ? 'Genres appear as MusicBrainz lookups complete.' : 'No scrobbles in this period'}</div>`}</div></div>
    </section>`;
}
const artistCard = (a, size) => `<div class="ov-at"><div class="cv">${art('artist', a.id, a.name, 'sq', size)}${playLink('pbtn', 'artist', a.name)}</div>
        <b>${link('artist', a.id, a.name)}</b><i>${plays(a.c)}</i></div>`;
const albumCard = (a, size) => `<div class="ov-al"><div class="cv">${art('album', a.id, a.name, 'sq', size)}${playLink('pbtn', 'album', a.name, a.artist || a.by)}</div>
        <b>${link('album', a.id, a.name)}</b>${a.artist ? `<i class="by">${link('artist', a.artist_id, a.artist)}</i>` : ''}<i>${plays(a.c)}</i></div>`;
// seven shades: by rank among the values for a heat map's cells, by share of the maximum for bars (from 2: 1 is too dark there)
function shades(values) {
  const v = values.filter(Boolean).sort((a, b) => a - b), max = v[v.length - 1], lim = [.15, .3, .45, .6, .75, .9].map(p => v[Math.floor(v.length * p)]);
  return n => (!n ? 0 : n === max ? 7 : 1 + lim.filter(l => n > l).length);
}
const barShade = (n, max) => 'l' + Math.max(2, Math.ceil(n / max * 7));
const ovBar = (c, max) => `<span class="bar"><u class="${barShade(c, max || 1)}" style="width:${Math.max(2, c / (max || 1) * 100)}%"></u></span>`;
const ovCover = (id, name, artist) => `<div class="cv">${art('track', id, name, 'sq', 56)}${playLink('pb', 'track', name, artist)}</div>`;
const ovTitle = (id, name, artistId, artist) => `<div class="tx"><b class="t">${link('track', id, name)}</b>${artist ? `<i class="s">${link('artist', artistId, artist)}</i>` : ''}</div>`;
function latestRow(it, date = true) {
  const [d, m, , time] = fdt(it.ts).split(' ');
  const old = date && fdate(it.ts) !== fdate(Date.now() / 1000);
  const from = it.source ? ` · from ${it.source === 'spotify:import' ? 'Spotify history import' : 'Spotify'}` : '';
  const tool = window.FFM_ADMIN ? FFM_ADMIN.rowTool(it) : '';
  return `<div class="lr sc${tool ? ' ed' : ''}">${ovCover(it.track_id, it.track, it.artist)}${ovTitle(it.track_id, it.track, it.artist_id, it.artist)}
    <span class="m">${it.album_id ? link('album', it.album_id, it.album) : ''}</span>
    <time title="${esc(fdt(it.ts) + from)}"><span>${it.source ? '<i class="src" aria-label="from Spotify">●</i> ' : ''}${time}</span>${old ? `<small>${d} ${m}</small>` : ''}</time>${tool}</div>`;
}
// edit mode (pick = FFM_ADMIN's checkbox): a click anywhere marks the track, the cover opens it, the artist stays a link
function trackRow(t, max, pick = '') {
  const cover = pick ? `<a class="cv" href="#/track/${t.id}" title="Open the track">${art('track', t.id, t.name, 'sq', 56)}</a>` : ovCover(t.id, t.name, t.artist || t.by);
  return `<div class="lr tr${pick ? ' pick' : ''}">${pick ? `<label class="mark">${pick}</label>` : ''}${cover}${ovTitle(t.id, t.name, t.artist_id, t.artist)}${ovBar(t.c, max)}<span class="cn">${fmt(t.c)}</span></div>`;
}
// the history, one block per day; totals = scrobbles of the whole day (a page may show only a part of it)
function dayList(items, totals) {
  const days = new Map();
  items.forEach(it => { const k = isoFmt.format(it.ts * 1000); if (!days.has(k)) days.set(k, []); days.get(k).push(it); });
  return `<div class="days">${[...days].map(([k, its]) => {
    const n = totals?.[k], wd = new Date(k).toLocaleDateString('en-GB', { weekday: 'long', timeZone: 'UTC' });
    return `<section class="day"><div class="day-h"><b>${keyLabel(k, 'day')}</b><span>${wd}${n ? ` · ${fmt(n)} scrobble${n === 1 ? '' : 's'}` : ''}</span></div>
      <div>${its.map(it => latestRow(it, false)).join('')}</div></section>`;
  }).join('')}</div>`;
}
function calendar(W, H, { start, first, last, weeks }, days) {
  const GAP = 4, LBL = 38, TOP = 22;
  const shade = shades(Object.values(days));
  // where the height is the limit, days may be up to a quarter wider than tall, so the year still fills the width
  const cw = (W - LBL - weeks * GAP) / weeks, cell = Math.max(9, Math.floor(Math.min(cw, (H - TOP - 7 * GAP) / 7))), wide = Math.max(cell, Math.floor(Math.min(cw, cell * 1.25)));
  let out = ['Mon', '', 'Wed', '', 'Fri'].map((d, i) => (d ? `<span class="wd" style="grid-area:${i + 2}/1">${d}</span>` : '')).join('');
  for (let w = 0; w < weeks; w++) {
    // a month is named above the column with its first day (or above the first column, if the calendar starts early in it)
    const week = [0, 1, 2, 3, 4, 5, 6].map(d => new Date((start + (w * 7 + d) * DAY) * 1000));
    const one = week.find(d => d.getUTCDate() === 1 && d >= first * 1000 && d <= last * 1000) || (w === 0 && week[0].getUTCDate() < 8 ? week[0] : null);
    if (one) out += `<span class="mo" style="grid-area:1/${w + 2}">${MON[one.getUTCMonth()]}</span>`;
    for (let d = 0; d < 7; d++) {
      const t = start + (w * 7 + d) * DAY;
      if (t < first || t > last) continue;
      const k = new Date(t * 1000).toISOString().slice(0, 10), n = days[k] || 0;
      out += `<i class="l${shade(n)}" style="grid-area:${d + 2}/${w + 2}" data-tip="${esc(`<b>${fmt(n)}</b> scrobbles · ${keyLabel(k, 'day')}`)}"></i>`;
    }
  }
  return `<div class="ov-calg" style="grid-template:${TOP}px repeat(7,${cell}px)/${LBL}px repeat(${weeks},${wide}px);gap:${GAP}px">${out}</div>`;
}
// a rail shows as many cards as fit one row
function fitRails() {
  document.querySelectorAll('.ov-rail[data-min]').forEach(el => {
    const gap = parseFloat(getComputedStyle(el).columnGap);
    const n = Math.max(+el.dataset.least, Math.floor((el.clientWidth + gap) / (+el.dataset.min + gap)));
    el.style.setProperty('--n', n);
    [...el.children].forEach((c, i) => { c.hidden = i >= n; });
  });
}
function drawOverview() {
  const chart = $('#ovchart'), cal = $('#ovcal');
  if (!chart || !OV) return;
  document.querySelectorAll('#ovtabs button').forEach(b => b.classList.toggle('on', b.dataset.v === ovView));
  chart.hidden = ovView !== 'chart'; cal.hidden = ovView !== 'cal';
  if (!chart.hidden) chart.innerHTML = barChart(OV.tl, { unit: OV.unit, W: chart.clientWidth, h: chart.clientHeight, fit: true, wave: saved.get('chart', 'bars') === 'wave' });
  else { const box = $('.ov-cal'); box.innerHTML = calendar(box.clientWidth, box.clientHeight, OV.span, OV.heat); }
}
document.addEventListener('click', e => {
  const b = e.target.closest('#ovtabs button'), st = e.target.closest('#sttabs button');
  if (b) { ovView = b.dataset.v; saved.set('overview', ovView); drawOverview(); }
  if (st) { stView = st.dataset.v; saved.set('stats', stView); drawStats(); }
});
const drawPage = () => { fitRails(); drawOverview(); drawHistory(); drawStats(); };
let ovWidth = 0;
new ResizeObserver(([e]) => {
  const w = Math.round(e.contentRect.width);
  if (w !== ovWidth) { ovWidth = w; drawPage(); }
}).observe($('#app'));

const PAGE = 48;   // whole rows of cards at 12, 8, 6, 4 and 3 columns
const listState = { q: '', page: 0, artist: null };
// the first page of a list is part of the page's HTML, so opening or re-rendering a list never shows an empty one
function listBox(view) {
  return `<div id="list">${view.list}</div><div id="pager" class="pager">${view.pager}</div>`;
}
function pagerHtml(total, noun, prev, next) {
  const pages = Math.max(1, Math.ceil(total / PAGE));
  return `<button data-pg="-1" ${listState.page === 0 ? 'disabled' : ''}>${prev}</button><span class="num">${fmt(total)} ${noun} · page ${listState.page + 1} / ${fmt(pages)}</span><button data-pg="1" ${listState.page + 1 >= pages ? 'disabled' : ''}>${next}</button>`;
}
// load: () => {list, pager} for the current listState
function bindList(token, load) {
  let n = 0;
  const refresh = async () => {
    const mine = ++n, view = await load();
    if (token !== tokenNow || mine !== n) return;
    $('#list').innerHTML = view.list; $('#pager').innerHTML = view.pager;
    hookImages($('#list'));
  };
  setTimeout(() => {
    if (token !== tokenNow) return;
    $('#lq')?.addEventListener('input', debounce(() => { listState.q = $('#lq').value.trim(); listState.page = 0; refresh(); }, 250));
    $('#pager').addEventListener('click', async e => {
      const b = e.target.closest('[data-pg]');
      if (!b) return;
      listState.page += +b.dataset.pg;
      await refresh();
      scrollTo({ top: 0 });
    });
  }, 0);
}
async function pList(type, token, query, keep) {
  if (!keep) { listState.q = ''; listState.page = 0; }
  const label = { artists: 'Artists', albums: 'Albums', tracks: 'Tracks' }[type];
  // #/albums?artist_id=N, #/tracks?artist_id=N: everything of one artist, all time, most played first
  const aid = type !== 'artists' && +query?.get('artist_id') || null;
  listState.artist = aid;
  const load = async () => {
    const r = aid ? {} : periodRange();
    const d = await api('/api/top', { type, limit: PAGE, offset: listState.page * PAGE, from: r.from, to: r.to, artist_id: aid });
    // one artist's list does not repeat the name in every row; `by` keeps it for the play button
    const items = aid ? d.items.map(it => ({ ...it, artist: null, by: it.artist })) : d.items;
    const html = type === 'tracks' ? `<div class="tr-list">${items.map(t => trackRow(t, d.max, window.FFM_ADMIN?.pick(t))).join('')}</div>`
      : `<div class="ov-rail at-grid">${items.map(a => (type === 'artists' ? artistCard : albumCard)(a, 160)).join('')}</div>`;
    return { list: items.length ? html : '<div class="muted" style="padding:24px 0">No scrobbles in this period</div>', pager: pagerHtml(d.total, type, '← Prev', 'Next →') };
  };
  const [view, a] = await Promise.all([load(), aid ? api(`/api/artist/${aid}`) : null]);
  if (token !== tokenNow) return null;
  const chip = a ? `<p class="muted">All ${label.toLowerCase()} of <b style="color:var(--text)">${link('artist', aid, a.name)}</b>, all time · <a href="#/${type}">show all artists</a></p>` : '';
  bindList(token, load);
  return `<div class="page-h">${chip}</div>
    ${aid ? '' : `<div class="bar-tools">${periodBar()}</div>`}
    ${listBox(view)}`;
}

async function pScrobbles(token, query, keep) {
  if (!keep) { listState.q = query.get('q') || ''; listState.page = 0; }
  const ent = ['artist_id', 'album_id', 'track_id'].find(k => query.get(k));
  const kind = ent?.replace('_id', '');
  const load = async () => {
    const own = ent && { [ent]: query.get(ent) };
    const d = await api('/api/scrobbles', { limit: PAGE, offset: listState.page * PAGE, q: listState.q, ...own });
    let totals = null;
    if (d.items.length && !listState.q) {   // the day totals know nothing of a text search
      const day = ts => Math.floor((ts + TZ_OFF) / DAY) * DAY - TZ_OFF;
      totals = (await api('/api/heatmap', { from: day(d.items.at(-1).ts), to: day(d.items[0].ts) + DAY - 1, ...own })).days;
    }
    return { list: d.items.length ? dayList(d.items, totals) : '<div class="muted" style="padding:24px 0">Nothing found</div>', pager: pagerHtml(d.total, 'scrobbles', '← Newer', 'Older →') };
  };
  const [view, e] = await Promise.all([load(), ent ? api(`/api/${kind}/${query.get(ent)}`) : null]);
  if (token !== tokenNow) return null;
  const chip = e ? `<p class="muted">Scrobbles of ${kind} <b style="color:var(--text)">${esc(e.name)}</b> · <a href="#/scrobbles">clear filter</a></p>` : '';
  bindList(token, load);
  return `<div class="page-h">${chip}</div>
    <div class="bar-tools"><input type="search" id="lq" placeholder="Search in scrobbles" value="${esc(listState.q)}" aria-label="Search in scrobbles"></div>
    ${listBox(view)}`;
}

let heatYear = saved.get('statsyear', null), stView = saved.get('stats', 'years'), ST = null;
// every year between the first and the last, so a year without scrobbles is an empty slot and not a missing one
function yearAxis(items) {
  const by = new Map(items.map(y => [y.year, y.scrobbles]));
  const out = [];
  for (let y = items[0]?.year; y <= items[items.length - 1]?.year; y++) out.push({ k: String(y), c: by.get(y) || 0 });
  return out;
}
async function pStats(token) {
  const r = periodRange(), pr = { from: r.from, to: r.to };
  if (!YEARS.some(y => y.year === heatYear)) heatYear = YEARS[YEARS.length - 1].year;
  const [yrs, dist, heat, gen] = await Promise.all([api('/api/years'), api('/api/dist', pr), api('/api/heatmap', { year: heatYear }), api('/api/genres', { ...pr, limit: 15 })]);
  if (token !== tokenNow) return null;
  ST = { years: yearAxis(yrs.items), heat: heat.days, span: yearSpan(heatYear) };
  const total = dist.hours.reduce((a, b) => a + b, 0), facts = calFacts(heat.days);
  const [time, timeTip] = dur(S.listened);
  const topOf = (kind, t) => `<span class="ta ${kind.slice(0, 2)}">${t ? `${art(kind, t.id, t.name, 'sq', 40)}<span class="s">${link(kind, t.id, t.name)}</span><i>${fmt(t.count)}</i>` : ''}</span>`;
  const kv = (l, v, title) => `<div class="ov-kv"${title ? ` title="${esc(title)}"` : ''}><span>${l}</span><b>${v}</b></div>`;
  return `
    <section class="ov-stat">
      <div class="ov-sum">
        <div class="ov-lb">Scrobbles, all time</div>
        <div class="ov-big">${fmt(S.total)}</div>
        <div class="ov-rng">${fdate(S.first_ts)} – ${fdate(S.last_ts)}</div>
        <div class="ov-kvs">${kv('Time listened', time, timeTip)}${kv('Active days', fmt(S.active_days))}${kv('Per active day', (S.total / (S.active_days || 1)).toFixed(1))}
          ${kv('Longest streak', `${fmt(S.longest_streak)} day${S.longest_streak === 1 ? '' : 's'}`)}${kv('Best day', fmt(S.best_day.count) + (S.best_day.date ? `<i> · ${keyLabel(S.best_day.date, 'day')}</i>` : ''))}</div>
      </div>
      <div class="ov-vw">
        <div class="ov-vh">
          <div class="seg" id="sttabs"><button data-v="years">Per year</button><button data-v="cal">Calendar</button></div>
          <div class="seg" id="hy">${YEARS.map(y => `<button data-y="${y.year}" class="${y.year === heatYear ? 'on' : ''}">${y.year}</button>`).join('')}</div>
        </div>
        <div class="ov-pane" id="styears"></div>
        <div class="ov-pane" id="stcal"><div class="ov-cal"></div><div class="ov-calf">${calFoot(heatYear, facts.streak, facts.best, `in ${heatYear}`)}</div></div>
      </div>
    </section>
    <section class="ov-sec"><div class="ov-h st-h"><h2>When you listen</h2>${periodBar('rev')}</div>
      ${total ? weekGrid(dist) : '<div class="muted">No scrobbles in this period</div>'}</section>
    <div class="ov-sec st-cols">
      <section><div class="ov-h"><h2>Top genres</h2><span class="range">${esc(r.label)}</span></div>
        ${gen.items.length ? `<div class="ov-list">${gen.items.map(g => `<div class="lr gr"><span class="t">${esc(g.name)}</span>${ovBar(g.c, gen.items[0].c)}<span class="cn">${fmt(g.c)}</span></div>`).join('')}</div>
        <p class="muted st-note">From MusicBrainz tags of ${Math.round(gen.coverage * 100)}% of scrobbles</p>` : `<div class="muted">${total ? 'Genres appear as MusicBrainz lookups complete.' : 'No scrobbles in this period'}</div>`}</section>
      <section><div class="ov-h"><h2>Year by year</h2></div>
        <div class="ov-list"><div class="lr yr yr-h"><span>Year</span><span class="cn">Scrobbles</span><span class="cn">Artists</span><span class="cn">Tracks</span><span class="ta">Top artist</span><span class="ta al">Top album</span></div>
        ${yrs.items.slice().reverse().map(y => `<div class="lr yr"><b class="t"><a href="#/" data-year="${y.year}">${y.year}</a></b><span class="cn">${fmt(y.scrobbles)}</span><span class="cn">${fmt(y.artists)}</span><span class="cn">${fmt(y.tracks)}</span>
          ${topOf('artist', y.top_artist)}${topOf('album', y.top_album)}</div>`).join('')}</div></section>
    </div>`;
}
function drawStats() {
  if (!$('#styears') || !ST) return;
  document.querySelectorAll('#sttabs button').forEach(b => b.classList.toggle('on', b.dataset.v === stView));
  const cal = stView === 'cal', years = $('#styears');
  years.hidden = cal; $('#stcal').hidden = !cal; $('#hy').classList.toggle('off', !cal);
  const chart = (el, items, opt) => { el.innerHTML = barChart(items, { W: el.clientWidth, h: el.clientHeight, fit: true, ...opt }); };
  if (cal) { const box = $('#stcal .ov-cal'); box.innerHTML = calendar(box.clientWidth, box.clientHeight, ST.span, ST.heat); }
  else chart(years, ST.years, { unit: 'year', link: it => '#/stats?year=' + it.k });
}
// weekday by hour, with the sum of every hour above its column and of every weekday beside its row
function weekGrid({ grid, hours, weekdays }) {
  const days = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'], hh = h => String(h % 24).padStart(2, '0');
  const shade = shades(grid.flat());
  const mh = Math.max(...hours), md = Math.max(...weekdays), total = weekdays.reduce((a, b) => a + b, 0);
  const tip = (n, what) => `data-tip="${esc(`<b>${fmt(n)}</b> scrobble${n === 1 ? '' : 's'} · ${what}`)}"`, span = h => `${hh(h)}:00–${hh(h + 1)}:00`;
  const top = hours.map((n, h) => `<span class="wh" style="grid-area:1/${h + 2}" ${tip(n, span(h))}><u class="${barShade(n, mh)}" style="height:${n / mh * 100}%"></u></span>
    <span class="hl${h % 6 ? ' x' : ''}" style="grid-area:9/${h + 2}">${hh(h)}</span>`).join('');
  const rows = grid.map((r, d) => `<span class="wd" style="grid-area:${d + 2}/1">${days[d]}</span>${r.map((n, h) => `<i class="l${shade(n)}" style="grid-area:${d + 2}/${h + 2}" ${tip(n, `${days[d]} ${span(h)}`)}></i>`).join('')}<span class="ws" style="grid-area:${d + 2}/26">${ovBar(weekdays[d], md)}<b>${fmt(weekdays[d])}</b><em>${Math.round(weekdays[d] / total * 100)}%</em></span>`).join('');
  return `<div class="wkg">${top}${rows}</div>`;
}

// opening a page asks Discogs and Deezer when their answer is missing (or, for Discogs, older than its terms allow): what
// comes in is put into the open page, nothing else is drawn again
async function pollSources(kind, id, token, shown) {
  const lists = e => JSON.stringify([e.mb, e.discogs, e.deezer].map(s => s?.tracklist));
  for (let i = 0; i < 30; i++) {
    await sleep(2000);
    if (token !== tokenNow) return;
    const e = await api(`/api/${kind}/${id}`).catch(() => null);
    if (token !== tokenNow) return;
    if (!e) continue;
    const html = aboutBlock(kind, e), el = $('.al-cols')?.lastElementChild;
    if (el && html !== aboutBlock(kind, shown)) {
      const open = $('.site-more', el)?.open;
      el.outerHTML = html;
      if (open) $('.al-cols .site-more')?.setAttribute('open', '');
    }
    const time = $('#listened');
    if (time) time.textContent = dur(e.listened)[0];
    if (kind === 'album' && lists(e) !== lists(shown)) { ALB = e; $('#albtracks').innerHTML = albumTracks(); }
    shown = e;
    if (!e.discogs_updating && !e.deezer_updating) return;
  }
}
async function pEntity(kind, id, token) {
  const e = await api(`/api/${kind}/${id}`);
  const f = { [kind + '_id']: id };
  const [tl, rec] = await Promise.all([api('/api/timeline', { unit: 'month', ...f }), api('/api/scrobbles', { limit: 12, ...f })]);
  if (token !== tokenNow) return null;
  document.title = `${e.name} · FoundFM`;
  const by = kind === 'artist' ? '' : `<div class="by">${link('artist', e.artist_id, e.artist)}</div>`;
  const facts = `<div class="facts"><div><b class="num">${fmt(e.total)}</b><span>Scrobbles</span></div>
    <div><b class="num">#${fmt(e.rank)}</b><span>Rank among ${kind}s</span></div>
    ${kind === 'artist' ? `<div><b class="num">${fmt(e.unique_tracks)}</b><span>Different tracks</span></div>` : ''}
    <div title="${esc(dur(e.listened)[1])}"><b class="num" id="listened">${esc(dur(e.listened)[0])}</b><span>Time listened</span></div>
    <div><b>${fdate(e.first_ts)}</b><span>First scrobble</span></div><div><b>${fdate(e.last_ts)}</b><span>Latest scrobble</span></div></div>`;
  if (e.discogs_updating || e.deezer_updating) pollSources(kind, id, token, e);
  PARENT.set(`/artist/${e.artist_id ?? id}`, '#/');
  if (kind !== 'artist') PARENT.set(`/${kind}/${id}`, `#/artist/${e.artist_id}`);
  const edit = window.FFM_ADMIN ? FFM_ADMIN.entityBar(kind, e) : '';
  HIST = tl.items;
  const top = entityTop(kind, e, by, facts, edit);
  if (kind === 'album') return albumPage(e, rec.items, top);
  if (kind === 'track') return trackPage(e, rec.items, top, token);
  return artistPage(e, rec.items, top);
}

/* album page: the release's tracklist (from the first of MusicBrainz, Discogs, Deezer that has one) merged with the scrobbles; played tracks lit, never played dimmed */
let ALB = null, albSort = saved.get('albumsort', 'album'), HIST = [];
// the block on top of an artist's, album's or track's page: cover, facts, listening history (drawn by drawHistory)
function entityTop(kind, e, by, facts, edit) {
  return `<section class="al-top">
      <div class="al-cover">${art(kind, e.id, e.name, 'sq', 280)}${playLink('pbtn', kind, e.name, e.artist)}</div>
      <div class="al-meta"><div class="kind">${kind}</div><h1>${esc(e.name)}</h1>${by}${facts}${edit}</div>
      <div class="al-hist"><div class="ov-lb">Listening history</div><div class="ov-pane" id="alhist"></div></div>
    </section>`;
}
const recentRow = (it, cls, cells, time) => {
  const tool = window.FFM_ADMIN ? FFM_ADMIN.rowTool(it) : '';
  return `<div class="lr sc ${cls}${tool ? ' ed' : ''}">${cells}<time><span>${it.source ? '<i class="src" title="From Spotify">●</i> ' : ''}${esc(time)}</span></time>${tool}</div>`;
};
/* artist page: one row of albums, then top tracks, scrobbles, About */
function artistPage(e, recent, top) {
  const albums = e.albums.length ? `<div class="al-albums">${sec('Albums', `<div class="ov-rail al-rail" data-min="160" data-least="3">${e.albums.map(a => albumCard({ ...a, by: e.name }, 160)).join('')}</div>`,
    [`#/albums?artist_id=${e.id}`, `All ${fmt(e.unique_albums)}`])}</div>` : '';
  const tracks = e.top_tracks.slice(0, 12).map((t, i) => tlRow({ ...t, n: i + 1 }, e.top_tracks[0].c, { pk: window.FFM_ADMIN?.pick({ id: t.id, name: t.name, artist: e.name }) })).join('');
  const rec = recent.map(it => recentRow(it, 'ra', `<b class="t">${link('track', it.track_id, it.track)}</b><span class="m">${it.album_id ? link('album', it.album_id, it.album) : ''}</span>`, fdt(it.ts))).join('');
  return `${top}${albums}<div class="al-cols">${sec('Top tracks', `<div class="ov-list">${tracks}</div>`, [`#/tracks?artist_id=${e.id}`, `All ${fmt(e.unique_tracks)}`])}
      ${sec('Recent scrobbles', `<div class="ov-list">${rec}</div>`, [`#/scrobbles?artist_id=${e.id}`, `All ${fmt(e.total)}`])}
      ${aboutBlock('artist', e)}</div>`;
}
/* track page: the albums it was scrobbled from (and the scrobbles without one), the artist's top tracks with this one
   marked, its scrobbles, About */
async function trackPage(e, recent, top, token) {
  const all = (await api('/api/top', { type: 'tracks', limit: 200, artist_id: e.artist_id })).items;
  if (token !== tokenNow) return null;
  const bare = e.total - e.albums.reduce((n, a) => n + a.c, 0), split = e.albums.length + (bare > 0) > 1;
  const max = Math.max(bare, ...e.albums.map(a => a.c));
  const albums = e.albums.map(a => `<div class="lr ap"><div class="cv">${art('album', a.id, a.name, 'sq', 48)}${playLink('pb', 'album', a.name, e.artist)}</div>
      <b class="t">${link('album', a.id, a.name)}</b>${ovBar(a.c, max)}<span class="cn">${fmt(a.c)}</span></div>`).join('')
    + (bare > 0 ? `<div class="lr ap"><div class="cv none"></div><span class="muted">No album</span>${ovBar(bare, max)}<span class="cn">${fmt(bare)}</span></div>` : '');
  // the first twelve, and this track when it stands lower
  const more = all.filter((t, i) => i < 12 || t.id === e.id).map(t => tlRow({ ...t, n: t.rank }, all[0].c, { here: t.id === e.id })).join('');
  const day = ts => new Date(isoFmt.format(ts * 1000)).toLocaleDateString('en-GB', { weekday: 'long', timeZone: 'UTC' });
  const rec = recent.map(it => recentRow(it, 'rt', `<b class="t">${fdate(it.ts)}</b><span class="m">${!split ? day(it.ts) : it.album_id ? link('album', it.album_id, it.album) : 'No album'}</span>`, fdt(it.ts).split(' ').at(-1))).join('');
  return `${top}<div class="al-cols"><div class="al-main">${sec('Albums', `<div class="ov-list">${albums}</div>`)}
      ${sec(`More by ${link('artist', e.artist_id, e.artist)}`, `<div class="ov-list">${more}</div>`, [`#/tracks?artist_id=${e.artist_id}`, 'All tracks'])}</div>
      ${sec('Recent scrobbles', `<div class="ov-list">${rec}</div>`, [`#/scrobbles?track_id=${e.id}`, `All ${fmt(e.total)}`])}
      ${aboutBlock('track', e)}</div>`;
}
function albumPage(e, recent, top) {
  ALB = e;
  // everything here has this cover, artist and album, so a scrobble is its track and time
  const rec = recent.map(it => recentRow(it, 'rc', `<b class="t">${link('track', it.track_id, it.track)}</b>`, fdt(it.ts))).join('');
  return `${top}    <div class="al-cols"><div id="albtracks">${albumTracks()}</div>
      ${sec('Recent scrobbles', `<div class="ov-list">${rec}</div>`, [`#/scrobbles?album_id=${e.id}`, `All ${fmt(e.total)}`])}
      ${aboutBlock('album', e)}</div>`;
}
function drawHistory() {
  const el = $('#alhist');
  if (el) el.innerHTML = barChart(HIST, { unit: 'month', W: el.clientWidth, h: el.clientHeight, fit: true });
}
// one track under two spellings: letters and digits only, no "feat. …" / "п.у. …", ё = е
const tkey = s => (s || '').replace(/\s*[\(\[]?\s*(feat\.?|ft\.?|featuring|п\.\s?у\.|при уч\.?|при участии)(?![\p{L}]).*$/iu, '')
  .normalize('NFKC').toLowerCase().replace(/ё/g, 'е').replace(/[^\p{L}\p{N}]+/gu, '');
// list: the release's tracks with their plays (without a tracklist: the scrobbled ones), extra: scrobbled, not on the release
function albumParts(e) {
  const lists = [e.mb, e.discogs, e.deezer].map(s => s?.tracklist || []), src = lists.findIndex(l => l.length), tl = lists[src] || [];
  const lens = lists.map(l => new Map(l.filter(t => t.length).map(t => [tkey(t.title), t.length])));   // a length the list lacks comes from the next source
  let byDg = src === 1;
  const len = t => { if (t.length) return t.length; const k = tkey(t.title), i = lens.findIndex(m => m.has(k)); if (i === 1) byDg = true; return lens[i]?.get(k); };
  const plays = new Map();
  e.tracks.forEach(t => { const k = tkey(t.name), p = plays.get(k); if (p) p.c += t.c; else plays.set(k, { id: t.id, name: t.name, c: t.c }); });
  const used = new Set();
  let list = tl.map(t => { const p = plays.get(tkey(t.title)); if (p) used.add(tkey(t.title)); return { n: t.n, name: t.title, len: len(t), c: p ? p.c : 0, id: p?.id }; });
  let extra = [...plays.entries()].filter(([k]) => !used.has(k)).map(([, p]) => p).sort((a, b) => b.c - a.c);
  if (!tl.length) { list = extra.map((p, i) => ({ ...p, n: i + 1 })); extra = []; }
  const note = byDg ? `<p class="muted dg-src">${src === 1 ? 'Tracklist and lengths' : 'Some lengths'}: data provided by <a href="${esc(e.discogs.url)}" target="_blank" rel="noopener">Discogs</a>.</p>` : '';
  return { tl, list, extra, note };
}
// pk: edit mode, a click on the row marks the track and its name stays a link; here: the track whose page this is; len: the list knows track lengths
const tlRow = (t, max, { pk = '', here = false, len = false } = {}) => `<div class="lr al-tr${len ? ' ln' : ''}${t.c ? '' : ' off'}${pk ? ' pick' : ''}${here ? ' here' : ''}">${pk ? `<label class="mark">${pk}</label>` : ''}<span class="n">${t.n}</span><b class="t">${t.id ? link('track', t.id, t.name) : esc(t.name)}</b>
    ${t.c ? ovBar(t.c, max) : '<span></span>'}${len ? `<span class="len">${mmss(t.len)}</span>` : ''}<span class="cn">${t.c ? fmt(t.c) : ''}</span></div>`;
function albumTracks() {
  const e = ALB, { tl, extra, note, ...parts } = albumParts(e);
  let list = parts.list;
  const played = list.filter(t => t.c).length;
  if (albSort === 'plays') list = [...list.filter(t => t.c).sort((a, b) => b.c - a.c || a.n - b.n), ...list.filter(t => !t.c)];
  const max = Math.max(...list.map(t => t.c), ...extra.map(t => t.c), 1);
  const row = t => tlRow(t, max, { len: true, pk: t.id && window.FFM_ADMIN?.pick({ id: t.id, name: t.name, artist: e.artist }) });
  const head = tl.length ? `<span class="muted atr-sum">${played} of ${tl.length} played</span>` : '';
  const sw = tl.length ? `<div class="seg" id="albsort"><button data-as="album" class="${albSort === 'album' ? 'on' : ''}">Album order</button><button data-as="plays" class="${albSort === 'plays' ? 'on' : ''}">Most played</button></div>` : '';
  const more = extra.length ? `<div class="atr-x">Also scrobbled from this album</div>${extra.map(p => row({ ...p, n: '' })).join('')}` : '';
  return `<section class="sec"><div class="sec-h"><h2>Tracks ${head}</h2>${sw}</div><div class="ov-list">${list.map(row).join('')}${more}</div>${note}</section>`;
}
document.addEventListener('click', e => {
  const b = e.target.closest('#albsort button');
  if (b && ALB) { albSort = b.dataset.as; saved.set('albumsort', albSort); $('#albtracks').innerHTML = albumTracks(); }
});

/* ---------------------------------------------------------------- search */
const debounce = (fn, ms) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };
const gs = $('#gsearch'), gr = $('#gresults');
function hideResults() { gr.hidden = true; }
gs.addEventListener('input', debounce(async () => {
  const q = gs.value.trim();
  if (q.length < 2) return hideResults();
  const d = await api('/api/search', { q });
  const grp = (t, kind, arr) => arr.length ? `<h4>${t}</h4>` + arr.map(x => `<a href="#/${kind}/${x.id}">${art(kind, x.id, x.name, 'sq', 34)}<span class="t"><b>${esc(x.name)}</b>${x.artist ? `<i>${esc(x.artist)}</i>` : ''}</span><span class="c">${fmt(x.c)}</span></a>`).join('') : '';
  const html = grp('Artists', 'artist', d.artists) + grp('Albums', 'album', d.albums) + grp('Tracks', 'track', d.tracks);
  gr.innerHTML = html || '<div class="none">No matches</div>' + '';
  gr.hidden = false; hookImages(gr);
}, 200));
gs.addEventListener('keydown', e => {
  if (e.key === 'Escape') { hideResults(); gs.blur(); }
  if (e.key === 'Enter' && gs.value.trim()) { location.hash = '#/scrobbles?q=' + encodeURIComponent(gs.value.trim()); hideResults(); }
});
gr.addEventListener('click', hideResults);
document.addEventListener('keydown', e => { if (e.key === '/' && document.activeElement.tagName !== 'INPUT') { e.preventDefault(); gs.focus(); } });

/* ---------------------------------------------------------------- settings (kept in this browser) */
const playOn = () => { try { return localStorage.getItem('ffm.play') === '1'; } catch { return false; } };
const applyPlay = () => document.body.classList.toggle('noplay', !playOn());
applyPlay();
const pSettings = async () => `<div class="sett"><section><h2>Overview</h2>
  <div class="sett-r"><span><b>Chart style</b><i>How the scrobbles over time are drawn.</i></span>${FFM_FORM.seg('chart', saved.get('chart', 'bars'), [['bars', 'Bars'], ['wave', 'Wave']], 'Chart style')}</div></section>
  <section><h2>Playback</h2>
  <label class="set sw"><input type="checkbox" class="fc-sw" id="setplay" ${playOn() ? 'checked' : ''}><span><b>Display Play Buttons</b>
  <i>On artists, albums, tracks and the last scrobble. A play button finds the music in Spotify, in a new tab.</i></span></label></section>
  <section id="spotify">${await FFM_ADMIN.spotifyHtml()}</section></div>`;
document.addEventListener('change', e => {
  if (e.target.matches('.sett [data-k="chart"]')) saved.set('chart', e.target.value);
  if (e.target.id !== 'setplay') return;
  try { localStorage.setItem('ffm.play', e.target.checked ? '1' : '0'); } catch { /* private mode */ }
  applyPlay();
});

/* ---------------------------------------------------------------- router */
const app = $('#app');
let tokenNow = 0, keepState = false;
const PARENT = new Map();   // entity pages seen so far -> where to go once an edit has removed the entry: its artist, else the overview
// render the current page again where it is: same scroll position, list page and filter
function rerender() { keepScroll = keepState = true; return route(); }
async function route() {
  const token = ++tokenNow, keep = keepState;
  keepState = false;
  const [path, qs] = (location.hash.slice(1) || '/').split('?');
  const query = new URLSearchParams(qs || '');
  const seg = path.split('/').filter(Boolean);
  const page = seg[0] || 'overview';
  if (page === 'spotify') return location.replace('#/settings');   // its old address
  document.title = 'FoundFM';
  document.querySelectorAll('#nav a').forEach(a => a.classList.toggle('on', a.dataset.nav === (['artist', 'album', 'track'].includes(page) ? SING_INV[page] : page)));
  const navOn = $('#nav a.on'), nav = $('#nav');
  $('#ptitle').textContent = navOn?.dataset.nav === 'history' ? 'Edit history' : navOn?.textContent || 'FoundFM';
  if (navOn && nav.scrollWidth > nav.clientWidth) nav.scrollLeft = navOn.offsetLeft - (nav.clientWidth - navOn.offsetWidth) / 2;
  tip.hidden = true;
  try {
    let html;
    if (page === 'overview') html = await pOverview(token);
    else if (['artists', 'albums', 'tracks'].includes(page)) html = await pList(page, token, query, keep);
    else if (page === 'scrobbles') html = await pScrobbles(token, query, keep);
    else if (page === 'stats') { if (query.get('year')) { heatYear = +query.get('year'); stView = 'cal'; saved.set('statsyear', heatYear); saved.set('stats', stView); keepScroll = true; history.replaceState(null, '', '#/stats'); } html = await pStats(token); }
    else if (['artist', 'album', 'track'].includes(page)) html = await pEntity(page, +seg[1], token);
    else if (page === 'settings') html = await pSettings();
    else if (window.FFM_PAGES && FFM_PAGES[page]) html = await FFM_PAGES[page](token, query);
    else html = '<div class="err">Page not found</div>';
    if (html === null || token !== tokenNow) return;
    app.innerHTML = html;
    app.classList.toggle('wide', ['overview', 'stats', 'scrobbles', 'artists', 'albums', 'tracks', 'artist', 'album', 'track', 'playlists', 'cleanup', 'history'].includes(page));
    drawPage();
    hookImages(app);
    window.FFM_ADMIN?.afterRender?.(page, query);
    if (page === 'stats') bindStats();
    if (!keepScroll) scrollTo({ top: 0 });
    keepScroll = false;
  } catch (err) {
    if (token !== tokenNow) return;
    const up = err.status === 404 && PARENT.get(path);
    keepScroll = false;
    if (up) return location.replace(up);   // replace: Back does not return to the removed page
    app.innerHTML = `<div class="err">Something broke: ${esc(err.message)}</div>`;
  }
}
const SING_INV = { artist: 'artists', album: 'albums', track: 'tracks' };
function bindStats() {
  document.querySelectorAll('#hy button').forEach(b => b.onclick = () => { heatYear = +b.dataset.y; saved.set('statsyear', heatYear); rerender(); });
  document.querySelectorAll('[data-year]').forEach(a => a.onclick = () => { period = 'y' + a.dataset.year; try { localStorage.setItem('ffm.period', period); } catch { /* ignore */ } });
}
async function reload(goto) {
  forget();
  [S, { items: YEARS }] = await Promise.all([api('/api/summary'), api('/api/years')]);
  lastCard();
  if (goto && location.hash !== goto) location.hash = goto; else await rerender();
}
window.FFM = { saved, api, esc, fmt, link, sec, art, hookImages, PLAY, route: () => route(), rerender, forget, reload, bumpImg, tz: () => TZ };
addEventListener('hashchange', route);
addEventListener('pagehide', () => { try { sessionStorage.setItem('ffm.place', JSON.stringify({ hash: location.hash, y: scrollY, q: listState.q, page: listState.page })); } catch { /* ignore */ } });

/* the sidebar's last scrobble; a newer one also moves the periods, which are counted back from it */
async function lastCard() {
  const el = $('#last');
  let it;
  try { it = (await api('/api/scrobbles', { limit: 1 }, { fresh: true })).items[0]; } catch { return; }
  el.hidden = !it;
  if (!it) return;
  if (it.ts > S.last_ts) forget();
  if (it.ts > S.last_ts) try { S = await api('/api/summary'); } catch { /* the next tick asks again */ }
  const key = `${it.track_id}/${it.ts}/${it.track}/${it.artist}/${imgEpoch}`;
  if (el.dataset.key === key) return;
  el.dataset.key = key;
  el.innerHTML = `<a class="cv" href="#/track/${it.track_id}" title="${esc(`${it.track} · ${it.artist}`)}">${art('track', it.track_id, it.track, 'sq', 52)}</a>
    <div class="tx"><small>Last scrobble</small><b>${link('track', it.track_id, it.track)}</b><i>${link('artist', it.artist_id, it.artist)}</i></div>
    ${playLink('go', 'track', it.track, it.artist)}`;
  hookImages(el);
}

(async function boot() {
  try {
    [S, { items: YEARS }] = await Promise.all([api('/api/summary'), api('/api/years')]);
    initTz(S.tz, S.tz_offset);
    if (!/^(7d|1m|3m|6m|12m|all|y\d{4})$/.test(period)) period = '12m';
    lastCard(); setInterval(lastCard, 30000);
    // a reload stays on the same list page and at the same place
    let was = null;
    try { was = JSON.parse(sessionStorage.getItem('ffm.place')); } catch { /* ignore */ }
    history.scrollRestoration = 'manual';
    if (was?.hash !== location.hash) return route();
    Object.assign(listState, { q: was.q, page: was.page });
    await rerender();
    scrollTo({ top: was.y });
  } catch (e) {
    app.innerHTML = `<div class="err">Can't reach the FoundFM API: ${esc(e.message)}</div>`;
  }
})();
})();
