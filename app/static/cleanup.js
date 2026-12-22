/* FoundFM clean-up queues and edit history. Fixes are collected first (STAGE: marked rows, on any tab and page) and
   applied together: one rebuild, one undo. Needs admin.js (dialogs, runOps, toast). */
(() => {
'use strict';
const F = window.FFM, A = window.FFM_ADMIN;
const { esc, fmt, link, art } = F;
const $ = (s, el = document) => el.querySelector(s);
const PS = 50;
const plural = (n, w) => `${fmt(n)} ${w}${n === 1 ? '' : 's'}`;
const KINDS = [['artist', 'Artists'], ['album', 'Albums'], ['track', 'Tracks']];

/* ---------------------------------------------------------------- collected changes */
// key -> { from, to: texts for the list, sort: order of the operations, ops, ids: names a merge touches, ... }
const STAGE = new Map(F.saved.get('stage', []));
const ORDER = { rename: 0, set_album: 1, track: 2, album: 3, artist: 4 };   // merges last: nothing after them needs a merged-away name
const DRAW = new Map();     // key -> the function that draws its row on the open page
function stage(key, v) {
  if (v?.ids) {   // two merges sharing a name would chain; a name can be in several groups of similar names
    const clash = [...STAGE].find(([k, s]) => k !== key && s.ids?.some(i => v.ids.includes(i)));
    if (clash) { A.toast(`One of these names is already in another marked merge (${esc(clash[1].from)} → ${esc(clash[1].to)}). Apply that one first.`, { warn: true }); return false; }
  }
  if (v) STAGE.set(key, v); else STAGE.delete(key);
  kept(); redraw(key);
  return true;
}
function redraw(key) {
  const el = DRAW.has(key) && document.querySelector(`[data-k="${CSS.escape(key)}"]`);
  if (!el) return;
  const inside = el.contains(document.activeElement);
  el.outerHTML = DRAW.get(key)();
  const now = document.querySelector(`[data-k="${CSS.escape(key)}"]`);
  F.hookImages(now);
  if (inside) $('.mark', now)?.focus({ preventScroll: true });
}
function kept() {
  F.saved.set('stage', [...STAGE]);
  let el = $('#cubar');
  if (!el) { el = document.createElement('div'); el.id = 'cubar'; el.className = 'delbar'; document.body.appendChild(el); }
  el.hidden = !A.on() || !STAGE.size || !location.hash.startsWith('#/cleanup');
  el.innerHTML = `<span>${plural(STAGE.size, 'change')} ready</span><button data-cu="review">Review</button><button data-cu="clear">Clear</button><button class="pri" data-cu="apply">Apply</button>`;
}
// one operation per album instead of one per track, so the history stays readable
function operations() {
  const out = [], sets = new Map();
  [...STAGE.values()].sort((a, b) => a.sort - b.sort).forEach(s => s.ops.forEach(o => {
    if (o.type !== 'set_album') return out.push(o);
    const k = JSON.stringify([s.artistId, o.album_id || o.album_name.toLowerCase(), o.scope, o.from_album_id]), c = sets.get(k);
    if (c) return c.tracks.push(...o.tracks);
    const mine = { ...o, tracks: [...o.tracks] };
    sets.set(k, mine); out.push(mine);
  }));
  return out;
}
async function applyStage() {
  const ops = operations(), back = [...STAGE];
  STAGE.clear(); kept();
  if (await A.runOps(ops, `${plural(back.length, 'change')} applied`)) return;
  back.forEach(([k, v]) => STAGE.set(k, v)); kept();
}
function review() {
  const row = ([k, s]) => `<li data-rk="${esc(k)}"><span><span class="muted">${esc(s.from)}</span> → <b>${esc(s.to)}</b></span><button type="button" class="lnk">Remove</button></li>`;
  const m = A.modal('Changes ready to apply', `<ul class="del-list cu-rev">${[...STAGE].map(row).join('')}</ul><p class="muted" style="font-size:13px;margin:10px 0 0">All of them are applied together. One undo takes them back.</p>`, [
    { label: 'Close', onClick: ({ close }) => close() },
    { label: 'Apply', cls: 'pri', onClick: ({ close }) => { close(); applyStage(); } },
  ]);
  $('.cu-rev', m.el).addEventListener('click', e => {
    const li = e.target.closest('button') && e.target.closest('li');
    if (!li) return;
    stage(li.dataset.rk, null); li.remove();
    if (!STAGE.size) m.close();
  });
}

/* ---------------------------------------------------------------- the page */
let COUNTS = null, Q = {}, NOW = {};   // Q: the open queue's query; NOW: its items by key
const sum = o => Object.values(o).reduce((a, b) => a + b, 0);
const href = o => { const p = new URLSearchParams(); Object.entries({ ...Q, page: '', ...o }).forEach(([k, v]) => v && p.set(k, v)); return `#/cleanup?${p}`; };
const TABS = [['noalbum', 'Without album'], ['comp', 'On compilations'], ['singles', 'Singles'], ['dups', 'Duplicates'], ['mb', 'No MusicBrainz match']];
const HINT = {
  noalbum: 'Click a row to accept the suggested album, or <b>Choose</b> another one.',
  comp: 'These plays are filed under a “Best of” or a sampler. Click a row to move them to the original album.',
  singles: 'These tracks are filed under singles, and later came out on an album. Click a card to move them to it.',
  dups: 'Click the correct name: the others will be merged into it. A name that does not belong stays out with <b>Keep apart</b>.',
  mb: 'MusicBrainz does not know these names. Often it is a typo or a duplicate: rename it, merge it, or link the right page.',
};
const count = n => `<em class="ct">${n == null ? '' : fmt(n)}</em>`;
const tabCount = t => COUNTS && (t === 'dups' || t === 'mb' ? sum(COUNTS[t]) : COUNTS[t]);
function drawCounts() {
  document.querySelectorAll('[data-ct]').forEach(el => {
    const [t, k] = el.dataset.ct.split(':'), n = COUNTS && (k ? COUNTS[t][k] : tabCount(t));
    $('.ct', el).textContent = n == null ? '' : fmt(n);
  });
}
const seg = (key, cur, opts, ct) => `<div class="seg">${opts.map(([v, l]) => `<a class="segb ${v === cur ? 'on' : ''}" href="${href({ [key]: v })}"${ct ? ` data-ct="${ct}:${v}"` : ''}>${l}${ct ? count(COUNTS?.[ct][v]) : ''}</a>`).join('')}</div>`;
const nothing = () => `<div class="pl-empty">${Q.q ? 'Nothing matches this search.' : 'Nothing left here.'}</div>`;
const pager = total => {
  const page = +(Q.page || 0), pages = Math.max(1, Math.ceil(total / PS));
  return pages === 1 ? '' : `<div class="pager"><a class="btn ${page ? '' : 'off'}" href="${href({ page: page - 1 })}">← Prev</a><span class="num">Page ${page + 1} of ${fmt(pages)}</span><a class="btn ${page + 1 >= pages ? 'off' : ''}" href="${href({ page: page + 1 })}">Next →</a></div>`;
};

async function page(token, q) {
  const was = F.saved.get('cleanup', {});
  Q = q.get('tab') ? Object.fromEntries(q) : { tab: was.tab, sug: was.sug };   // from the sidebar: where it was left
  Q.tab = TABS.some(([t]) => t === Q.tab) ? Q.tab : 'noalbum';
  if (Q.tab === 'dups' || Q.tab === 'mb') Q.kind = KINDS.some(([k]) => k === (Q.kind || was.kind)) ? Q.kind || was.kind : 'artist';
  F.saved.set('cleanup', { tab: Q.tab, sug: Q.sug, kind: Q.kind || was.kind });
  const body = await queue();
  const tools = Q.tab === 'noalbum' || Q.tab === 'comp' ? seg('sug', Q.sug || '', [['', 'All'], ['yes', 'With a suggestion'], ['no', 'No suggestion']]) : Q.tab === 'singles' ? '' : seg('kind', Q.kind, KINDS, Q.tab);
  const what = { noalbum: 'track or artist', comp: 'track, artist or album', singles: 'track, artist or album' }[Q.tab] || 'name';
  return `<div class="cu-top"><div class="seg tabs">${TABS.map(([t, l]) => `<a class="segb ${t === Q.tab ? 'on' : ''}" href="#/cleanup?tab=${t}" data-ct="${t}">${l}${count(tabCount(t))}</a>`).join('')}</div>
      <p>${HINT[Q.tab]}</p></div>
    <div class="cu-tools"><input type="text" class="fc-q" id="cuq" value="${esc(Q.q || '')}" placeholder="Search ${what}" autocomplete="off" spellcheck="false" aria-label="Search">${tools}<div id="cu-info">${body.info}</div></div>
    <div id="cu-list">${body.html}</div>`;
}
async function queue() {
  DRAW.clear(); NOW = {};
  return { noalbum: noAlbum, comp: compilations, singles, dups: duplicates, mb: noMatch }[Q.tab]();
}
const show = (key, item, draw) => { NOW[key] = item; DRAW.set(key, () => draw(key, item)); return draw(key, item); };
const ask = extra => ({ limit: PS, offset: +(Q.page || 0) * PS, q: Q.q, ...extra });

/* ---------------------------------------------------------------- albums: missing, or a compilation */
const target = (s, own) => `<span class="cu-al">${s.album_id ? art('album', s.album_id, s.album, 'sq', 44) : '<span class="art sq new"><span class="ini">♪</span></span>'}<span class="tx"><b>${esc(s.album)}</b><i>${esc(own)}</i></span></span>`;
const SOURCE = { 'other scrobbles of this track': 'on its other plays', 'MusicBrainz: original release': 'MusicBrainz, original release' };
function albumRow(key, it) {
  const s = it.suggestion, st = STAGE.get(key), comp = 'album_id' in it;
  const own = st?.own ? 'your choice' : s ? (SOURCE[s.source] || s.source) + (s.n ? ` · ${plural(s.n, 'play')}` : '') + (s.strong === false ? ' only' : '') : '';
  const plays = comp ? plural(it.n, 'play') : it.n_with ? `${fmt(it.n_without)} of ${fmt(it.n_without + it.n_with)} plays` : plural(it.n_without, 'play');
  const more = !comp && it.n_artist > 1 && !Q.artist_id ? ` · <a class="cu-more" href="${href({ artist_id: it.artist_id, q: '', sug: '' })}">${fmt(it.n_artist)} tracks of this artist</a>` : '';
  return `<div class="cu-row${st ? ' on' : ''}" data-k="${esc(key)}"><button type="button" class="mark" data-cu="row" aria-pressed="${!!st}" aria-label="${s || st ? 'Accept the album for' : 'Choose an album for'} ${esc(it.track)}"></button>
    ${art('artist', it.artist_id, it.artist, 'round', 44)}
    <span class="tx"><b>${link('track', it.track_id, it.track)}</b><i>${link('artist', it.artist_id, it.artist)} · ${plays}${more}</i></span>
    <span class="cu-to">${comp ? `<span class="cu-was">${link('album', it.album_id, it.album)}</span>` : ''}${st ? target(st.album, own) : s ? target(s, own) : '<span class="cu-none">No suggestion</span>'}</span>
    <button type="button" class="cu-btn" data-cu="choose">Choose…</button></div>`;
}
const setAlbum = (it, album, scope, own) => ({
  sort: ORDER.set_album, own, album, artistId: it.artist_id, from: `${it.track} — ${it.artist}`, to: album.album,
  ops: [{ type: 'set_album', tracks: [it.track_id], album_id: album.album_id || null, album_name: album.album_id ? null : album.album, scope, from_album_id: it.album_id ?? null }],
});
const accept = key => stage(key, setAlbum(NOW[key], { album_id: NOW[key].suggestion.album_id, album: NOW[key].suggestion.album }, 'missing', false));
function choose(key) {
  const it = NOW[key], comp = 'album_id' in it;
  A.setAlbumDialog({
    tracks: [{ id: it.track_id, name: it.track }], artistId: it.artist_id, artist: it.artist, from: comp ? it.album_id : null, some: !!it.n_with, others: !comp,
    done: ({ album, tracks, scope }) => tracks.forEach(t => stage(comp ? key : `al:${t.id}`,
      setAlbum({ ...it, track_id: t.id, track: t.name }, { album_id: album.id, album: album.name }, scope, true))),
  });
}
const markPage = items => (items.some(i => i.suggestion) ? '<button type="button" class="cu-btn" data-cu="page">Accept all on this page</button>' : '');
async function noAlbum() {
  const d = await F.api('/api/admin/no-album', ask({ artist_id: Q.artist_id, sug: Q.sug }));
  const who = Q.artist_id && `<a class="cu-chip" href="${href({ artist_id: '' })}" title="Show all artists">${d.items[0] ? esc(d.items[0].artist) : 'One artist'}</a>`;
  const every = !Q.artist_id && !Q.q && Q.sug !== 'no' && d.with_suggestion ? `<button type="button" class="cu-btn" data-cu="all" data-n="${d.with_suggestion}">Accept all ${fmt(d.with_suggestion)} sure ones…</button>` : '';
  const e = d.ext, note = e?.enabled && e.total && e.checked < e.total ? ` <span title="Deezer and iTunes are asked about tracks nothing else is known about">Deezer and iTunes: ${fmt(e.checked)} of ${fmt(e.total)} checked${e.running ? ', running' : ''}.</span>` : '';
  return { info: `${who || ''}<span>${plural(d.total, 'track')}, ${plural(d.scrobbles, 'play')}.${note}</span>${markPage(d.items)}${every}`,
    html: d.items.length ? `<div class="cu-grid">${d.items.map(it => show(`al:${it.track_id}`, it, albumRow)).join('')}</div>${pager(d.total)}` : nothing() };
}
async function compilations() {
  const d = await F.api('/api/admin/compilations', ask({ sug: Q.sug }));
  return { info: `<span>${plural(d.total, 'track')} on ${plural(d.albums, 'compilation')}, ${plural(d.scrobbles, 'play')}.</span>${markPage(d.items)}`,
    html: d.items.length ? `<div class="cu-grid">${d.items.map(it => show(`co:${it.track_id}:${it.album_id}`, it, albumRow)).join('')}</div>${pager(d.total)}` : nothing() };
}

/* ---------------------------------------------------------------- singles that came out on an album */
const sid = m => `${m.track_id}:${m.album_id}`;
function toAlbum(key, left) {
  const g = NOW[key], go = g.members.filter(m => !left.includes(sid(m)));
  return stage(key, go.length ? { sort: ORDER.set_album, artistId: g.artist_id, left, from: `${go.map(m => m.track).join(', ')} — ${g.artist}`, to: g.album,
    ops: go.map(m => ({ type: 'set_album', tracks: [m.track_id], album_id: g.album_id, album_name: g.album_id ? null : g.album, scope: 'missing', from_album_id: m.album_id })) } : null);
}
function singleCard(key, g) {
  const st = STAGE.get(key), many = g.members.length > 1;
  return `<div class="cu-dup si${st ? ' on' : ''}" data-k="${esc(key)}"><button type="button" class="mark" data-cu="album" aria-pressed="${!!st}" aria-label="Move ${g.members.length} to ${esc(g.album)}"></button>
    <div class="cu-dh"><span>${link('artist', g.artist_id, g.artist)}</span><button type="button" class="lnk" data-cu="nodup">Not this album</button></div>
    <div class="si-al">${g.album_id ? art('album', g.album_id, g.album, 'sq', 64) : '<span class="art sq new"><span class="ini">♪</span></span>'}
      <span class="tx"><b>${g.album_id ? link('album', g.album_id, g.album) : esc(g.album)}</b><i>${[g.year, g.album_id ? 'in your library' : 'new in your library'].filter(Boolean).join(' · ')}</i></span></div>
    ${g.members.map(m => {
      const out = st?.left.includes(sid(m)), own = m.album.toLowerCase() === m.track.toLowerCase();
      return `<div class="cu-m${out ? ' gone' : ''}">${art('album', m.album_id, m.album, 'sq', 40)}<span class="tx"><b>${link('track', m.track_id, m.track)}</b><i>${own ? 'Single' : `On “${esc(m.album)}”`} · ${plural(m.n, 'play')}</i></span><em>${st ? (out ? 'stays' : 'moves') : ''}</em>
        ${many ? `<button type="button" class="cu-btn" data-cu="leave" data-id="${sid(m)}">${out ? 'Take back' : 'Leave out'}</button>` : ''}</div>`;
    }).join('')}</div>`;
}
async function singles() {
  const d = await F.api('/api/admin/singles', ask());
  return { info: `<span>${plural(d.tracks, 'track')} for ${plural(d.total, 'album')}.</span>${d.items.length ? '<button type="button" class="cu-btn" data-cu="page">Accept all on this page</button>' : ''}`,
    html: d.items.length ? `<div class="cu-cards">${d.items.map(g => show(`si:${g.gkey}`, g, singleCard)).join('')}</div>${pager(d.total)}` : nothing() };
}

/* ---------------------------------------------------------------- duplicates */
const APART = new Set();   // `${group key}:${id}` left out of its merge
const apart = (key, m) => APART.has(`${key}:${m.id}`);
function mergeInto(key, id) {
  const g = NOW[key], keep = g.members.find(m => m.id === id), gone = g.members.filter(m => m.id !== id && !apart(key, m));
  if (!gone.length) return stage(key, null);
  return stage(key, { sort: ORDER[g.kind], keep: id, ids: [keep, ...gone].map(m => `${g.kind}:${m.id}`), from: gone.map(m => m.name).join(', '), to: keep.name,
    ops: gone.map(m => ({ type: 'merge', kind: g.kind, from: m.id, into: id })) });
}
function dupCard(key, g) {
  const st = STAGE.get(key), pick = g.pick ?? g.members[0].id;
  return `<div class="cu-dup${st ? ' on' : ''}" data-k="${esc(key)}"><div class="cu-dh"><span>${g.artist ? `${link('artist', g.artist_id, g.artist)} · ` : ''}${esc(g.why)}</span><button type="button" class="lnk" data-cu="nodup">Not duplicates</button></div>
    ${g.members.map(m => {
      const out = apart(key, m), kept = st?.keep === m.id, state = out ? 'stays as it is' : st ? (kept ? 'keep' : 'merged') : m.id === pick ? 'suggested' : '';
      const spot = m.spotify ? ` <i class="src" title="${m.spotify >= m.scrobbles ? 'Only from Spotify' : `${fmt(m.spotify)} from Spotify`}">●</i>` : '';
      return `<div class="cu-m${kept ? ' keep' : out ? ' out' : st ? ' gone' : ''}"><button type="button" class="mark" data-cu="keep" data-id="${m.id}" aria-pressed="${kept}" aria-label="Keep the name ${esc(m.name)}"></button>
        ${art(g.kind, m.id, m.name, 'sq', 40)}<span class="tx"><b>${link(g.kind, m.id, m.name)}${spot}</b><i>${plural(m.scrobbles, 'play')}</i></span><em>${state}</em>
        ${g.members.length > 2 ? `<button type="button" class="cu-btn" data-cu="apart" data-id="${m.id}">${out ? 'Take back' : 'Keep apart'}</button>` : ''}</div>`;
    }).join('')}</div>`;
}
async function duplicates() {
  const all = (await F.api('/api/admin/duplicates', { kind: Q.kind })).groups, q = (Q.q || '').toLowerCase();
  const gs = q ? all.filter(g => `${g.artist || ''} ${g.members.map(m => m.name).join(' ')}`.toLowerCase().includes(q)) : all, from = +(Q.page || 0) * PS;
  const cards = gs.slice(from, from + PS).map(g => show(`du:${g.kind}:${g.gkey}`, g, dupCard)).join('');
  return { info: `<span>${gs.length}${all.length >= 300 && !q ? '+' : ''} group${gs.length === 1 ? '' : 's'}.</span>${gs.length ? '<button type="button" class="cu-btn" data-cu="page">Accept all on this page</button>' : ''}`,
    html: gs.length ? `<div class="cu-cards">${cards}</div>${pager(gs.length)}` : nothing() };
}

/* ---------------------------------------------------------------- no MusicBrainz match */
const DG = { ok: ['Discogs ✓', 'ok', 'Discogs found it; its data shows in About'], none: ['Discogs ✗', 'no', 'Discogs found nothing either'],
  ambiguous: ['Discogs ?', 'no', 'Discogs has several candidates and none was picked: click to choose'] };
function matchRow(key, it) {
  const st = STAGE.get(key), [l, c, t] = DG[it.discogs] || ['Discogs …', 'q', 'Discogs is not asked yet'];
  const dg = !it.discogs && !it.asks ? '' : it.discogs === 'ambiguous' ? `<button type="button" class="src-p ${c}" data-ad="dglink" data-kind="${it.kind}" data-id="${it.id}" data-name="${esc(it.name)}" data-artist="${esc(it.artist || '')}" title="${esc(t)}">${l}</button>` : it.discogs_url ? `<a class="src-p ${c}" href="${esc(it.discogs_url)}" target="_blank" rel="noopener noreferrer" title="${esc(t)}">${l}</a>` : `<span class="src-p ${c}" title="${esc(t)}">${l}</span>`;
  const b = (act, label, title) => `<button type="button" class="cu-btn" data-cu="${act}" title="${title}">${label}</button>`;
  return `<div class="cu-row mb${st ? ' on' : ''}" data-k="${esc(key)}">${art(it.kind, it.id, it.name, it.kind === 'artist' ? 'round' : 'sq', 44)}
    <span class="tx"><b>${link(it.kind, it.id, it.name)}</b><i>${it.artist ? `${it.artist_id ? link('artist', it.artist_id, it.artist) : esc(it.artist)} · ` : ''}${plural(it.n, 'play')}</i></span>
    ${st ? `<span class="cu-new">${st.merge ? 'merged into' : 'renamed to'} <b>${esc(st.to)}</b></span><span class="cu-acts">${b('unstage', 'Undo', 'Take this change off the list')}</span>`
      : `<span class="cu-dg">${dg}</span><span class="cu-acts">${b('rename', 'Rename', 'Fix a typo')}${b('merge', 'Merge…', 'It is the same as another one in your library')}${b('relink', 'Link…', 'Paste the right MusicBrainz page')}</span>`}</div>`;
}
async function noMatch() {
  const d = await F.api('/api/admin/mb-missing', ask({ kind: Q.kind })), asks = d.discogs?.enabled && Q.kind !== 'track';
  return { info: `<span>${fmt(d.total)} without a match.${Q.kind !== 'track' && !asks ? ' With a Discogs token (see README) FoundFM also asks Discogs about them.' : ''}</span>`,
    html: d.items.length ? `<div class="cu-grid">${d.items.map(it => show(`mb:${Q.kind}:${it.id}`, { ...it, kind: Q.kind, asks }, matchRow)).join('')}</div>${pager(d.total)}` : nothing() };
}

/* ---------------------------------------------------------------- history */
let OPS = [], HQ = { q: '', type: F.saved.get('history', '') };
const GROUP = { merge: 'Merges', album: 'Albums', rename: 'Names', hide: 'Deletes' };
const WORD = { merge: 'merge', album: 'album', rename: 'rename', hide: 'delete' };
const groupOf = t => (t.startsWith('merge') ? 'merge' : t === 'set_album' ? 'album' : t === 'hide' ? 'hide' : 'rename');
const clock = (ts, o) => new Date(ts * 1000).toLocaleString('en-GB', { timeZone: F.tz(), ...o });
function histHtml() {
  const q = HQ.q.toLowerCase();
  const items = OPS.filter(o => (!HQ.type || (HQ.type === 'undone' ? o.undone : groupOf(o.type) === HQ.type)) && (!q || o.label.toLowerCase().includes(q)));
  if (!items.length) return `<div class="pl-empty">${OPS.length ? 'Nothing matches.' : 'No edits yet.'}</div>`;
  // changes applied together, and the same step repeated on several tracks, are one entry
  const days = new Map(), dayOf = ts => clock(ts, { day: 'numeric', month: 'short', year: 'numeric' });
  items.forEach(o => {
    const k = dayOf(o.ts), list = days.get(k) || days.set(k, []).get(k), last = list[list.length - 1];
    if (last && (last[0].ts === o.ts || last[0].label === o.label)) last.push(o); else list.push([o]);
  });
  const time = o => `<time>${clock(o.ts, { hour: '2-digit', minute: '2-digit', hour12: false })}</time>`;
  const label = o => `<span class="lb">${esc(o.label)}${o.status && o.status !== 'applied' ? ` <i class="warnt">${esc(o.status)}</i>` : ''}</span>`;
  const act = os => { const redo = os.every(o => o.undone), ids = os.filter(o => redo || !o.undone).map(o => o.id); return `<button type="button" class="cu-btn" data-cu="${redo ? 'redo' : 'undo'}" data-ids="${ids}">${redo ? 'Redo' : 'Undo'}${os.length > 1 ? ' all' : ''}</button>`; };
  const one = o => `<div class="hs${o.undone ? ' undone' : ''}">${time(o)}${label(o)}${act([o])}</div>`;
  const many = os => {
    const same = os.every(o => o.label === os[0].label), kinds = [...new Set(os.map(o => groupOf(o.type)))].map(g => plural(os.filter(o => groupOf(o.type) === g).length, WORD[g]));
    return `<details class="hs-g${os.every(o => o.undone) ? ' undone' : ''}"><summary class="hs">${time(os[0])}<span class="lb">${same ? `${esc(os[0].label)} <i>× ${os.length}</i>` : `${os.length} changes <i>${kinds.join(', ')}: ${esc(os[0].label)}…</i>`}</span>${act(os)}</summary>${os.map(one).join('')}</details>`;
  };
  return `<div class="days hist">${[...days].map(([d, gs]) => `<section class="day"><div class="day-h"><b>${d}</b><span>${clock(gs[0][0].ts, { weekday: 'long' })} · ${plural(gs.reduce((n, g) => n + g.length, 0), 'edit')}</span></div><div>${gs.map(g => (g.length > 1 ? many(g) : one(g[0]))).join('')}</div></section>`).join('')}</div>`;
}
async function historyPage() {
  OPS = (await F.api('/api/admin/history')).items;
  const types = [['', 'All'], ...Object.entries(GROUP).map(([k, l]) => [k, l]), ['undone', 'Undone']];
  return `<div class="cu-tools"><input type="text" class="fc-q" id="hsq" value="${esc(HQ.q)}" placeholder="Search edits" autocomplete="off" spellcheck="false" aria-label="Search edits"><div class="seg">${types.map(([k, l]) => `<button type="button" data-cu="htype" data-t="${k}" class="${HQ.type === k ? 'on' : ''}">${l}</button>`).join('')}</div>
      <div id="cu-info"><span>Undo takes a change out of the library, Redo puts it back. Your Last.fm export is never touched.</span></div></div>
    <div id="hs-list">${histHtml()}</div>`;
}

/* ---------------------------------------------------------------- events */
const H = {
  review, apply: applyStage,
  clear() { const ks = [...STAGE.keys()]; STAGE.clear(); kept(); ks.forEach(redraw); },
  row(b, key) { if (STAGE.has(key)) stage(key, null); else if (NOW[key].suggestion) accept(key); else choose(key); },
  choose: (b, key) => choose(key),
  page() {
    let skipped = 0;
    for (const [key, it] of Object.entries(NOW)) {
      if (STAGE.has(key)) continue;
      if (Q.tab === 'singles') toAlbum(key, []);
      else if (Q.tab === 'dups') { const ids = it.members.map(m => `${it.kind}:${m.id}`); if ([...STAGE.values()].some(s => s.ids?.some(i => ids.includes(i)))) skipped++; else mergeInto(key, it.pick ?? it.members[0].id); }
      else if (it.suggestion) accept(key);
    }
    if (skipped) A.toast(`${plural(skipped, 'group')} left out: a name in them is already in another marked merge.`, { warn: true, ms: 6000 });
  },
  all: b => A.modal('Accept all sure suggestions', `<p style="margin:0 0 8px">Sets the album for <b>${fmt(b.dataset.n)}</b> tracks: the album the same track already has on its other plays, a MusicBrainz tracklist, or one that Deezer and iTunes agree on.</p><p class="muted" style="margin:0">Suggestions only Deezer or only iTunes made are left for you. One undo takes all of it back.</p>`, [
    { label: 'Cancel', onClick: ({ close }) => close() },
    { label: 'Apply', cls: 'pri', onClick: ({ close }) => { close(); A.runOps([{ type: 'apply_suggestions' }], 'Suggestions applied'); } },
  ]),
  keep(b, key) {
    const id = +b.dataset.id;
    APART.delete(`${key}:${id}`);
    if (STAGE.get(key)?.keep === id) stage(key, null); else { mergeInto(key, id); redraw(key); }
  },
  album(b, key) { if (STAGE.has(key)) stage(key, null); else toAlbum(key, []); },
  leave(b, key) {
    const left = STAGE.get(key)?.left || [], i = b.dataset.id;
    toAlbum(key, left.includes(i) ? left.filter(x => x !== i) : [...left, i]);
  },
  apart(b, key) {
    const k = `${key}:${b.dataset.id}`, st = STAGE.get(key);
    if (!APART.delete(k)) APART.add(k);
    if (st) { if (st.keep === +b.dataset.id) stage(key, null); else mergeInto(key, st.keep); }
    redraw(key);
  },
  async nodup(b, key) {
    const g = NOW[key], say = back => A.post('/api/admin/dismiss', { kind: g.kind, gkey: g.gkey, back });
    try { await say(false); } catch (e) { return A.toast(esc(e.message), { warn: true }); }
    stage(key, null);
    document.querySelector(`[data-k="${CSS.escape(key)}"]`)?.remove(); DRAW.delete(key); delete NOW[key];
    A.toast('Will not be shown again', { ms: 7000, undo: async () => { await say(true); F.rerender(); } });
  },
  unstage: (b, key) => stage(key, null),
  rename: (b, key) => { const it = NOW[key]; A.renameDialog(it.kind, it.id, it.name, v => stage(key, { sort: ORDER.rename, from: it.name, to: v, ops: [{ type: 'rename', kind: it.kind, id: it.id, name: v }] })); },
  merge: (b, key) => { const it = NOW[key]; A.mergeDialog(it.kind, it.id, it.name, it.artist_id, t => stage(key, { sort: ORDER[it.kind], merge: true, ids: [`${it.kind}:${it.id}`, `${it.kind}:${t.id}`], from: it.name, to: t.name, ops: [{ type: 'merge', kind: it.kind, from: it.id, into: t.id }] })); },
  relink: (b, key) => { const it = NOW[key]; A.relinkDialog(it.kind, it.id, it.name, it.artist); },
  undo: b => A.undoOps(b.dataset.ids.split(',').map(Number), true),
  redo: b => A.undoOps(b.dataset.ids.split(',').map(Number), false),
  htype(b) { HQ.type = b.dataset.t; F.saved.set('history', HQ.type); b.parentElement.querySelectorAll('button').forEach(x => x.classList.toggle('on', x === b)); $('#hs-list').innerHTML = histHtml(); },
};
document.addEventListener('click', e => {
  const b = e.target.closest('[data-cu]');
  if (b && H[b.dataset.cu]) { e.preventDefault(); H[b.dataset.cu](b, b.closest('[data-k]')?.dataset.k); }
});
let typing = null, asked = 0;
document.addEventListener('input', e => {
  if (e.target.id === 'hsq') { HQ.q = e.target.value.trim(); $('#hs-list').innerHTML = histHtml(); }
  if (e.target.id !== 'cuq') return;
  clearTimeout(typing);
  typing = setTimeout(async () => {   // only the list is drawn again: the cursor stays in the field
    const el = $('#cuq'), mine = ++asked;
    if (!el) return;
    Q.q = el.value.trim(); delete Q.page;
    window.history.replaceState(null, '', href({}));
    const body = await queue().catch(() => null);
    if (!body || mine !== asked || !el.isConnected) return;
    $('#cu-info').innerHTML = body.info; $('#cu-list').innerHTML = body.html;
    document.querySelectorAll('.cu-tools .segb').forEach(a => { const p = new URLSearchParams(a.getAttribute('href').split('?')[1]); if (Q.q) p.set('q', Q.q); else p.delete('q'); a.setAttribute('href', `#/cleanup?${p}`); });
    F.hookImages($('#cu-list'));
  }, 220);
});

window.FFM_CLEANUP = {
  afterRender(name) {
    kept();
    document.querySelectorAll('.cu-top .seg, .cu-tools .seg').forEach(s => { const on = $('.on', s); if (on) s.scrollLeft = on.offsetLeft - s.offsetLeft - 20; });   // phone
    if (name === 'cleanup') F.api('/api/admin/cleanup-counts').then(d => { COUNTS = d; drawCounts(); }).catch(() => { /* the queues work without them */ });
  },
};
window.FFM_PAGES.cleanup = page;
window.FFM_PAGES.history = historyPage;
})();
