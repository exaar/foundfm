/* FoundFM edit mode: rename / merge / set album / delete scrobble / change image, and the Spotify settings.
   The clean-up queues and the edit history are in cleanup.js. Talks to /api/admin/*. Every change is an undoable entry in the edit log. */
(() => {
'use strict';
const F = window.FFM;
const { esc, fmt, link, sec } = F;
const $ = (s, el = document) => el.querySelector(s);
const debounce = (fn, ms) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };
const LS = 'ffm.admin';
const isOn = () => { try { return localStorage.getItem(LS) === '1'; } catch { return false; } };
const apply = () => { document.body.classList.toggle('admin', isOn()); $('#admintoggle').setAttribute('aria-pressed', isOn()); };
apply();

/* ---------------------------------------------------------------- plumbing */
let tok = null;
async function token() {
  if (!tok) tok = (await F.api('/api/admin/token')).token;
  return tok;
}
async function post(path, body, raw, ctype) {
  const r = await fetch(path, {
    method: 'POST',
    headers: { 'X-Admin-Token': await token(), 'Content-Type': ctype || 'application/json' },
    body: raw ?? JSON.stringify(body),
  });
  const j = await r.json().catch(() => ({}));
  F.forget();
  if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`);
  return j;
}
function toast(html, { undo, ms = 9000, warn = false } = {}) {
  const box = $('#toasts');
  const el = document.createElement('div');
  el.className = 'toast' + (warn ? ' warn' : '');
  el.innerHTML = `<span>${html}</span>${undo ? '<button data-ad="toast-undo">Undo</button>' : ''}<button data-ad="toast-x" aria-label="Close">×</button>`;
  el.addEventListener('click', async e => {
    const b = e.target.closest('button');
    if (!b) return;
    if (b.dataset.ad === 'toast-undo') { el.remove(); await (typeof undo === 'function' ? undo() : undoOps(undo, true)); }
    else el.remove();
  });
  box.appendChild(el);
  setTimeout(() => el.remove(), ms);
}
function busy(text) {
  const el = document.createElement('div');
  el.className = 'busy';
  el.innerHTML = `<div><i></i>${esc(text)}</div>`;
  document.body.appendChild(el);
  return () => el.remove();
}
async function runOps(ops, okText, goto) {
  const done = busy('Saving and rebuilding the library…');
  try {
    const r = await post('/api/admin/ops', { ops });
    const bad = Object.values(r.status).filter(s => s && s.startsWith('skipped'));
    done();
    await F.reload(typeof goto === 'function' ? goto(r) : goto);
    if (bad.length) toast(`Saved, but ${bad.length} step(s) did nothing: ${esc(bad[0])}`, { warn: true, undo: r.ids });
    else toast(`${okText || 'Saved'} · ${r.seconds}s`, { undo: r.ids });
    return r;
  } catch (e) {
    done();
    toast(esc(e.message), { warn: true });
    return null;
  }
}
async function undoOps(ids, undone) {
  const done = busy(undone ? 'Undoing…' : 'Redoing…');
  try {
    await post('/api/admin/undo', { ids, undone });
    done();
    await F.reload();
    toast(undone ? 'Undone' : 'Redone', { ms: 4000 });
  } catch (e) { done(); toast(esc(e.message), { warn: true }); }
}

/* ---------------------------------------------------------------- modal + picker */
function modal(title, body, buttons) {
  const bg = document.createElement('div');
  bg.className = 'modal-bg';
  bg.innerHTML = `<div class="modal" role="dialog" aria-modal="true" aria-label="${esc(title)}"><h3>${esc(title)}</h3><div class="mb">${body}</div>
    <div class="mact">${buttons.map((b, i) => `<button data-i="${i}" class="${b.cls || ''}">${esc(b.label)}</button>`).join('')}</div></div>`;
  document.body.appendChild(bg);
  const close = () => bg.remove();
  bg.addEventListener('mousedown', e => { if (e.target === bg) close(); });
  bg.addEventListener('keydown', e => { if (e.key === 'Escape') close(); });
  bg.addEventListener('click', e => {
    const b = e.target.closest('.mact button');
    if (b) buttons[+b.dataset.i].onClick?.({ close, el: bg });
  });
  setTimeout(() => $('input:not([type=radio]):not([type=file]), select', bg)?.focus(), 30);
  return { close, el: bg };
}
function picker(host, { kind, artistId, placeholder, onPick, exclude = null }) {
  host.innerHTML = `<input type="search" class="pk-in" placeholder="${esc(placeholder)}" autocomplete="off"><div class="pk-list"></div>`;
  const input = $('.pk-in', host), list = $('.pk-list', host);
  const load = async () => {
    const q = input.value.trim();
    if (kind === 'artist' && q.length < 2) { list.innerHTML = ''; return; }
    const d = await F.api('/api/admin/pick', { kind, artist_id: artistId, q });
    d.items = d.items.filter(it => it.id !== exclude);
    list.innerHTML = d.items.length ? d.items.map(it => `<button type="button" data-id="${it.id}" data-name="${esc(it.name)}">${F.art(kind, it.id, it.name, 'sq', 34)}<b>${esc(it.name)}</b><span>${fmt(it.n)}</span></button>`).join('') : '<div class="muted" style="padding:8px">Nothing found</div>';
    F.hookImages(list);
  };
  input.addEventListener('input', debounce(load, 200));
  list.addEventListener('click', e => {
    const b = e.target.closest('button');
    if (!b) return;
    list.querySelectorAll('button').forEach(x => x.classList.toggle('sel', x === b));
    onPick({ id: +b.dataset.id, name: b.dataset.name });
  });
  if (kind !== 'artist') load();
}

/* ---------------------------------------------------------------- dialogs */
// done: collect the change instead of making it at once (the clean-up page)
function renameDialog(kind, id, name, done = null) {
  const m = modal(`Rename ${kind}`, `<input type="text" id="rn" value="${esc(name)}" maxlength="300" style="width:100%">
    <p class="muted" style="font-size:13px;margin:10px 0 0">Changes the displayed name only. To fix a duplicate, use Merge instead.</p>`, [
    { label: 'Cancel', onClick: ({ close }) => close() },
    { label: 'Rename', cls: 'pri', onClick: async ({ close, el }) => {
      const v = $('#rn', el).value.trim();
      if (!v || v === name) return close();
      close();
      if (done) return done(v);
      await runOps([{ type: 'rename', kind, id, name: v }], 'Renamed');
    } },
  ]);
  $('#rn', m.el).select();
}
function mergeDialog(kind, id, name, artistId, done = null) {
  let target = null;
  const hint = { artist: 'Search for the artist to merge into', album: "Pick the album (of the same artist) to merge into", track: 'Pick the track (of the same artist) to merge into' }[kind];
  const m = modal(`Merge ${kind} “${name}”`, `<p style="margin:0 0 10px">All scrobbles of <b>${esc(name)}</b> will move to the one you choose. The name disappears; undo restores it.</p><div id="pk"></div><div id="mtxt" class="muted" style="margin-top:10px;font-size:13px"></div>`, [
    { label: 'Cancel', onClick: ({ close }) => close() },
    { label: 'Merge', cls: 'pri', onClick: async ({ close }) => {
      if (!target) return;
      close();
      if (done) return done(target);
      await runOps([{ type: 'merge', kind, from: id, into: target.id }], 'Merged', `#/${kind}/${target.id}`);
    } },
  ]);
  const go = $('.mact .pri', m.el);
  go.disabled = true;
  picker($('#pk', m.el), { kind, artistId, placeholder: hint, exclude: id, onPick: t => {
    target = t;
    go.disabled = false;
    $('#mtxt', m.el).innerHTML = `“${esc(name)}” → <b>${esc(t.name)}</b>`;
  } });
}
// done(choice): the clean-up page collects the choice; without it the change is made at once.
// others: offer the artist's other tracks without an album, so one choice covers a whole record
function setAlbumDialog({ tracks, artistId, artist, from = null, some = true, others = false, done = null }) {
  let chosen = null;
  const also = new Set(), one = tracks[0].name;
  const m = modal(from ? 'Original album' : 'Set album', `<p style="margin:0 0 12px"><b>${esc(one)}</b> <span class="muted">— ${esc(artist)}</span></p>
    <input type="text" id="alq" placeholder="Find an album of ${esc(artist)}, or type a new name" maxlength="300" autocomplete="off" style="width:100%">
    <div class="al-pick" id="alp"></div><div id="alo"></div>
    ${from || !some ? '' : '<label class="set sw"><input type="checkbox" class="fc-sw" id="alall"><span>Also move scrobbles that already have another album</span></label>'}`, [
    { label: 'Cancel', onClick: ({ close }) => close() },
    { label: 'Set album', cls: 'pri', onClick: async ({ close, el }) => {
      if (!chosen) return;
      const all = [...tracks, ...also], scope = $('#alall', el)?.checked ? 'all' : 'missing';
      close();
      if (done) return done({ album: chosen, tracks: all, scope });
      await runOps([{ type: 'set_album', tracks: all.map(t => t.id), album_id: chosen.id, album_name: chosen.id ? null : chosen.name, scope, from_album_id: from }], 'Album set');
    } },
  ]);
  m.el.firstElementChild.classList.add('wide');
  const q = $('#alq', m.el), list = $('#alp', m.el), go = $('.mact .pri', m.el);
  const sync = () => {
    go.disabled = !chosen;
    go.textContent = also.size ? `Set album for ${also.size + tracks.length} tracks` : 'Set album';
    list.querySelectorAll('button').forEach(b => b.classList.toggle('on', !!chosen && (b.dataset.id ? chosen.id === +b.dataset.id : !chosen.id)));
  };
  const load = async () => {
    const name = q.value.trim().replace(/\s+/g, ' ');
    const items = (await F.api('/api/admin/pick', { kind: 'album', artist_id: artistId, q: name })).items.filter(a => a.id !== from);
    if (!m.el.isConnected || name !== q.value.trim().replace(/\s+/g, ' ')) return;
    const fresh = name && !items.some(a => a.name.toLowerCase() === name.toLowerCase());
    list.innerHTML = (fresh ? `<button type="button" data-name="${esc(name)}"><span class="al-new"><span class="fc-plus"></span></span><b>${esc(name)}</b><i>New album</i></button>` : '')
      + items.map(a => `<button type="button" data-id="${a.id}" data-name="${esc(a.name)}" title="${esc(a.name)}">${F.art('album', a.id, a.name, 'sq', 92)}<b>${esc(a.name)}</b><i>${fmt(a.n)}</i></button>`).join('')
      || `<p class="muted">No albums of ${esc(artist)} in your library yet: type the album's name above.</p>`;
    F.hookImages(list);
    if (chosen && !chosen.id && chosen.name !== name) chosen = null;
    sync();
  };
  q.addEventListener('input', debounce(load, 180));
  q.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); if (chosen) go.click(); else $('button', list)?.click(); } });
  list.addEventListener('click', e => { const b = e.target.closest('button'); if (b) { chosen = { id: b.dataset.id ? +b.dataset.id : null, name: b.dataset.name }; sync(); } });
  load(); sync();
  if (others) F.api('/api/admin/no-album', { artist_id: artistId, limit: 200 }).then(d => {
    const ids = new Set(tracks.map(t => t.id)), rest = d.items.filter(i => !ids.has(i.track_id));
    if (!m.el.isConnected || !rest.length) return;
    const box = $('#alo', m.el);
    box.innerHTML = `<div class="al-oh"><b>Other tracks on the same album?</b><button type="button" class="lnk" id="aloall">Mark all ${rest.length}</button></div>
      <div class="fc-pills">${rest.map(i => `<button type="button" class="fc-pill pickable" data-t="${i.track_id}">${esc(i.track)}<i>${fmt(i.n_without)}</i></button>`).join('')}</div>`;
    const flip = (b, on) => { const i = rest.find(x => x.track_id === +b.dataset.t); b.classList.toggle('on', on); [...also].filter(t => t.id === i.track_id).forEach(t => also.delete(t)); if (on) also.add({ id: i.track_id, name: i.track }); };
    box.addEventListener('click', e => {
      const b = e.target.closest('button'), pills = [...box.querySelectorAll('[data-t]')];
      if (!b) return;
      if (b.dataset.t) flip(b, !b.classList.contains('on')); else { const on = pills.some(p => !p.classList.contains('on')); pills.forEach(p => flip(p, on)); }
      $('#aloall', box).textContent = pills.every(p => p.classList.contains('on')) ? 'Mark none' : `Mark all ${rest.length}`;
      sync();
    });
  }).catch(() => { /* the choice works without them */ });
}
function relinkDialog(kind, id, name, artist) {
  const page = { track: 'recording', album: 'release', artist: 'artist' }[kind];
  const now = artist ? `${esc(name)} <span class="muted">— ${esc(artist)}</span>` : esc(name);
  let key = null, timer = null;
  const m = modal(`Replace ${kind} from MusicBrainz`, `<p style="margin:0 0 10px">Paste the MusicBrainz link of the right ${kind} (${kind === 'artist' ? 'an' : 'a'} <b>${page}</b>${kind === 'album' ? ' or release-group' : ''} page). FoundFM looks it up and replaces <b>${now}</b> with what MusicBrainz says. Your scrobbles stay; undo restores everything.</p>
    <div class="rl-row"><input type="text" id="rlurl" placeholder="https://musicbrainz.org/${page}/…" autocomplete="off"><button type="button" id="rlgo">Look up</button></div>
    <div id="rlres" class="rl-res"></div>`, [
    { label: 'Cancel', onClick: ({ close }) => { clearTimeout(timer); close(); } },
    { label: 'Replace', cls: 'pri', onClick: async ({ close, el }) => {
      if (!key || !$('#rlres [data-ok]', el)) return;
      clearTimeout(timer);
      const album = el.querySelector('input[name=rlal]:checked')?.value || null;
      const move = !!$('#rlmove', el)?.checked;
      close();
      await runOps([{ type: 'relink', kind, id, key, album_mbid: album, move_artist: move }], 'Replaced from MusicBrainz',
        r => (r.go ? `#/${r.go.kind}/${r.go.id}` : undefined));
    } },
  ]);
  const go = $('#rlgo', m.el), res = $('#rlres', m.el), ok = $('.mact .pri', m.el), input = $('#rlurl', m.el);
  ok.disabled = true;
  const say = (html, cls = 'muted') => { res.innerHTML = `<p class="${cls}" style="margin:0">${html}</p>`; ok.disabled = true; };
  const credit = t => (t.credit && t.credit !== (t.artist?.name ?? t.name) ? `<div class="muted" style="font-size:13px">credited as ${esc(t.credit)}</div>` : '');
  const show = d => {
    const t = d.to;
    let extra = '';
    if (kind === 'track') {
      const al = d.albums.map((o, i) => `<label class="chk"><input type="radio" name="rlal" value="${esc(o.mbid)}" ${i === 0 && o.studio ? 'checked' : ''}> <span><b>${esc(o.name)}</b> <span class="muted">${esc([o.date.slice(0, 4), o.type].filter(Boolean).join(' · '))}</span></span></label>`).join('');
      const none = `<label class="chk"><input type="radio" name="rlal" value="" ${d.albums[0]?.studio ? '' : 'checked'}> No album</label>`;
      extra = `<p class="muted" style="margin:12px 0 2px;font-size:13px">Album (every scrobble of this track gets it)</p><div class="rl-albums">${al}${none}</div>
        <p class="muted" style="margin:10px 0 0;font-size:13px">${d.artist_in_library ? `The scrobbles join “${esc(d.artist_in_library)}”, already in your library.` : `“${esc(t.artist.name)}” is new in your library.`}</p>`;
    } else if (kind === 'album' && d.other_artist) {
      extra = `<label class="chk"><input type="checkbox" id="rlmove" checked> Also move it (and the tracks scrobbled on it) to <b>${esc(t.artist.name)}</b></label>`;
    } else if (kind === 'artist' && d.merges_into) {
      extra = `<p class="muted" style="margin:10px 0 0;font-size:13px">“${esc(d.merges_into)}” is already in your library: the scrobbles merge into it.</p>`;
    }
    res.innerHTML = `<div class="rl-box" data-ok="1"><div class="muted" style="font-size:13px">Now</div><div>${esc(d.from.name)}${d.from.artist ? ` <span class="muted">— ${esc(d.from.artist)}</span>` : ''}</div>
      <div class="muted" style="font-size:13px;margin-top:8px">Becomes</div><div><b>${esc(t.name)}</b>${kind === 'track' ? ` <span class="muted">— ${esc(t.artist.name)}</span>` : kind === 'album' && t.artist ? ` <span class="muted">— ${esc(t.artist.name)}</span>` : t.credit ? ` <span class="muted">(${esc(t.credit)})</span>` : ''}</div>${kind === 'artist' ? '' : credit(t)}</div>${extra}`;
    ok.disabled = false;
  };
  const poll = async (t0) => {
    if (!m.el.isConnected) return;
    let d;
    try { d = await F.api('/api/admin/mb-lookup', { kind, id, key }); } catch (e) { return say(esc(e.message), 'rl-err'); }
    if (d.status === 'ok') return show(d);
    if (d.status === 'none') return say('MusicBrainz has no such page.', 'rl-err');
    if (d.status === 'error') return say(`Lookup failed: ${esc(d.error)}`, 'rl-err');
    if (Date.now() - t0 > 120000) return say('MusicBrainz is busy. Try again in a minute.', 'rl-err');
    timer = setTimeout(() => poll(t0), 1200);
  };
  const lookup = async () => {
    const url = input.value.trim();
    if (!url) return input.focus();
    clearTimeout(timer);
    say('Asking MusicBrainz…');
    try { key = (await post('/api/admin/mb-lookup', { kind, url })).key; } catch (e) { return say(esc(e.message), 'rl-err'); }
    poll(Date.now());
  };
  go.addEventListener('click', lookup);
  input.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); lookup(); } });
}
// the pages Discogs or Deezer has under that name, in the list of the merge dialog; what tells namesakes apart comes in row by row
function pageDialog(site, kind, id, name, artist) {
  let chosen = null, pinned = false, mine = 0;
  const now = artist ? `${esc(name)} <span class="muted">— ${esc(artist)}</span>` : esc(name), S = { discogs: 'Discogs', deezer: 'Deezer' }[site];
  const pic = site !== 'deezer' || kind === 'track' ? '' : kind === 'artist' ? ' and takes the picture from there' : ' and takes the cover from there when the Cover Art Archive has none';
  const use = async (el, url) => {
    try { await post(`/api/admin/${site}-link`, { kind, id, url }); }
    catch (e) { $('#dgres', el).innerHTML = `<span class="rl-err">${esc(e.message)}</span>`; return; }
    m.close();
    toast(`Asking ${S}…`, { ms: 3000 });
    const s = document.querySelector('.srcs');
    if (s) loadSources(s, ['refresh']); else F.rerender();
  };
  const m = modal(`Choose the ${S} page`, `<p style="margin:0 0 10px">Which one is <b>${now}</b>? FoundFM shows what ${S} has for it${pic}; nothing in your library is renamed.</p>
    <input type="search" class="pk-in" placeholder="Another spelling, or a ${S} link" autocomplete="off"><div class="pk-list dg"></div><div id="dgres" class="muted" style="margin-top:10px;font-size:13px"></div>`, [
    { label: 'Match automatically', onClick: ({ el }) => use(el, '') },
    { label: 'Cancel', onClick: ({ close }) => close() },
    { label: 'Use this page', cls: 'pri', onClick: ({ el }) => chosen && use(el, chosen) },
  ]);
  const input = $('.pk-in', m.el), list = $('.pk-list', m.el), res = $('#dgres', m.el), ok = $('.mact .pri', m.el), auto = $('.mact button', m.el);
  const sync = () => {
    ok.disabled = !chosen; auto.hidden = !pinned;
    list.querySelectorAll('button').forEach(b => b.classList.toggle('sel', b.dataset.url === chosen));
    res.innerHTML = chosen ? `<a class="lnk" href="${esc(chosen)}" target="_blank" rel="noopener noreferrer">Open this page on ${S}</a>` : '';
  };
  const load = async () => {
    const run = ++mine, gone = () => run !== mine || !m.el.isConnected;
    chosen = null; sync();
    list.innerHTML = `<div class="muted" style="padding:8px 12px">Asking ${S}…</div>`;
    let d;
    try { d = await F.api(`/api/admin/${site}-candidates`, { kind, id, q: input.value.trim() }); }
    catch (e) { if (!gone()) list.innerHTML = `<div class="rl-err" style="padding:8px 12px">${esc(e.message)}</div>`; return; }
    if (gone()) return;
    pinned = d.pinned;
    list.innerHTML = d.items.map(it => `<button type="button" data-url="${esc(it.url)}" data-page="${it.id}"><span class="tx"><b>${esc(it.name)}</b><i>${esc(it.note) || (kind === 'artist' ? '…' : '')}</i></span><span class="own">${it.tip ? 'suggested' : ''}</span></button>`).join('')
      || '<div class="muted" style="padding:8px 12px">Nothing found: try another spelling or paste a link</div>';
    if (d.items.some(it => it.url === d.current)) chosen = d.current;
    sync();
    if (kind !== 'artist') return;
    for (const b of list.querySelectorAll('button')) {
      const x = await F.api(`/api/admin/${site}-candidate`, { id, page: b.dataset.page }).catch(e => ({ note: e.message, mine: [] }));
      if (gone()) return;
      const i = $('i', b), own = $('.own', b);
      i.textContent = x.note; i.title = x.note;
      if (x.mine.length) { own.textContent += `${own.textContent && ' · '}${x.mine.length} in your library`; own.title = x.mine.join(', '); }
    }
  };
  input.addEventListener('input', debounce(load, 600));
  list.addEventListener('click', e => { const b = e.target.closest('button'); if (b) { chosen = b.dataset.url; sync(); } });
  load();
}
function hideDialog(trackId, ts, label) {
  modal('Delete scrobble', `<p style="margin:0">Remove this scrobble from the library?</p><p class="muted" style="margin:8px 0 0">${esc(label)}</p>
    <p class="muted" style="font-size:13px;margin:8px 0 0">Your CSV is not touched; undo brings it back.</p>`, [
    { label: 'Cancel', onClick: ({ close }) => close() },
    { label: 'Delete', cls: 'danger', onClick: async ({ close }) => { close(); await runOps([{ type: 'hide', track_id: trackId, ts }], 'Scrobble deleted'); } },
  ]);
}
function imageDialog(kind, id, name) {
  const m = modal(`Image for ${kind} “${name}”`, `
    <div class="drop" id="drop">Drop an image here, or <label class="lnk">choose a file<input type="file" id="file" accept="image/*" hidden></label></div>
    <p class="muted" style="margin:14px 0 6px;font-size:13px">…or paste an image link</p>
    <input type="text" id="imgurl" placeholder="https://…" style="width:100%">`, [
    { label: 'Back to automatic', onClick: async ({ close }) => { close(); await imgDone(kind, id, () => post('/api/admin/image-reset', { kind, id }), 'Image reset'); } },
    { label: 'Cancel', onClick: ({ close }) => close() },
    { label: 'Use link', cls: 'pri', onClick: async ({ close, el }) => {
      const url = $('#imgurl', el).value.trim();
      if (!url) return;
      close();
      await imgDone(kind, id, () => post(`/api/admin/image?kind=${kind}&id=${id}`, { url }), 'Image saved');
    } },
  ]);
  const send = async file => { if (!file) return; m.close(); await imgDone(kind, id, () => post(`/api/admin/image?kind=${kind}&id=${id}`, null, file, file.type || 'image/jpeg'), 'Image saved'); };
  $('#file', m.el).addEventListener('change', e => send(e.target.files[0]));
  const drop = $('#drop', m.el);
  ['dragover', 'dragenter'].forEach(t => drop.addEventListener(t, e => { e.preventDefault(); drop.classList.add('over'); }));
  ['dragleave', 'drop'].forEach(t => drop.addEventListener(t, () => drop.classList.remove('over')));
  drop.addEventListener('drop', e => { e.preventDefault(); send(e.dataTransfer.files[0]); });
}
async function imgDone(kind, id, fn, text) {
  const done = busy('Saving image…');
  try { await fn(); F.bumpImg(kind, id); done(); toast(text, { ms: 4000 }); F.route(); }
  catch (e) { done(); toast(esc(e.message), { warn: true }); }
}

/* ---------------------------------------------------------------- delete whole tracks (marked in any track list) */
const DEL = new Map();   // track id -> {name, artist}; survives page changes until deleted, cleared or edit mode ends
const pick = it => (isOn() && it.id ? `<input type="checkbox" class="tpick" data-id="${it.id}" data-name="${esc(it.name)}" data-artist="${esc(it.artist ?? '')}" ${DEL.has(it.id) ? 'checked' : ''} aria-label="Select track “${esc(it.name)}”">` : '');
function delBar() {
  let bar = $('#delbar');
  if (!bar) {
    bar = document.createElement('div');
    bar.id = 'delbar';
    bar.className = 'delbar';
    document.body.appendChild(bar);
  }
  bar.hidden = !isOn() || !DEL.size;
  bar.innerHTML = `<span>${fmt(DEL.size)} track${DEL.size === 1 ? '' : 's'} marked</span><button data-ad="del-clear">Clear</button><button class="danger" data-ad="del-go">Delete…</button>`;
}
function deleteTracksDialog(tracks) {
  const ids = [...tracks.keys()];
  const m = modal(ids.length === 1 ? 'Delete track' : `Delete ${fmt(ids.length)} tracks`, '<p class="muted" style="margin:0">Counting scrobbles…</p>', [
    { label: 'Cancel', onClick: ({ close }) => close() },
    { label: 'Delete', cls: 'danger', onClick: async ({ close }) => {
      close();
      const r = await runOps(ids.map(id => ({ type: 'hide', track_id: id })), ids.length === 1 ? 'Track deleted' : `${fmt(ids.length)} tracks deleted`);
      if (r) { ids.forEach(id => DEL.delete(id)); delBar(); }
    } },
  ]);
  const ok = $('.mact .danger', m.el);
  ok.disabled = true;
  F.api('/api/admin/track-totals', { ids: ids.join(',') }).then(d => {
    if (!m.el.isConnected) return;
    const list = d.items.map(i => `<li><span><b>${esc(i.name)}</b> <span class="muted">— ${esc(i.artist)}</span></span><span>${fmt(i.n)}</span></li>`).join('');
    $('.mb', m.el).innerHTML = `<p style="margin:0">Delete <b>${fmt(d.items.length)}</b> track${d.items.length === 1 ? '' : 's'} with all <b>${fmt(d.scrobbles)}</b> scrobbles (every year, not just the period shown)?</p>
      <ul class="del-list">${list}</ul>
      <p class="muted" style="font-size:13px;margin:10px 0 0">Your CSV is not touched; one undo brings everything back. Plays of the same track from now on are counted again as usual.</p>`;
    ok.disabled = !d.items.length;
  }).catch(e => { $('.mb', m.el).innerHTML = `<p class="rl-err" style="margin:0">${esc(e.message)}</p>`; });
}

/* ---------------------------------------------------------------- pieces used by the normal pages */
function entityBar(kind, e) {
  if (!isOn()) return '';
  const a = (act, label, extra = '') => `<button data-ad="${act}" data-kind="${kind}" data-id="${e.id}" data-name="${esc(e.name)}" data-artist-id="${e.artist_id ?? ''}" data-artist="${esc(e.artist ?? '')}" ${extra}>${label}</button>`;
  return `<div class="adm-bar">${a('rename', 'Rename')}${a('merge', 'Merge into…')}${kind !== 'track' ? a('image', 'Change image') : ''}${kind === 'track' ? a('setalbum', 'Set album…') : ''}${kind !== 'track' && !e.mb && e.discogs_on ? a('dglink', 'Choose Discogs page…') : ''}${kind === 'track' ? a('deltrack', 'Delete track…', 'class="warnb"') : ''}
    ${kind === 'artist' ? `<a class="btn" href="#/cleanup?tab=noalbum&artist_id=${e.id}">Fix missing albums</a>` : ''}
    <span class="srcs" data-kind="${kind}" data-id="${e.id}" data-name="${esc(e.name)}" data-artist="${esc(e.artist ?? '')}"></span></div>`;
}

/* ---------------------------------------------------------------- data sources of one artist / album / track */
const SRC_MARK = { ok: '✓', custom: '✓', none: '✗', ambiguous: '?', missing: '…', off: '–' };
const SRC_WORD = { ok: 'found', custom: 'set by you', none: 'nothing found', ambiguous: 'several candidates', missing: 'not looked up yet', off: 'switched off' };
// a click on these labels sets the right page by hand
const SRC_PICK = { mb: 'click to replace this entry from a MusicBrainz link', discogs: 'click to choose the page', deezer: 'click to choose the page' };
let srcTimer = null;
// one pill per source; the About chain (MusicBrainz › Discogs › Deezer) is joined by arrows, the sources the page
// shows are highlighted, and a line under it says what is going on
function srcPill(s) {
  const run = s.queued === 0, wait = s.queued > 0;
  const q = run ? 'looking up now' : wait ? `waiting in its queue (#${s.queued})` : '';
  const word = SRC_WORD[s.status] || s.status;
  const pick = SRC_PICK[s.key] && s.status !== 'off' && (s.key === 'mb' || (!run && !wait));
  const tip = [s.label + ': ' + word, s.better && `another artist of this name recorded “${s.better}”: click to compare`, s.when && `checked ${s.when}`, s.detail, q, s.shown && 'shown on this page', pick && !s.better && SRC_PICK[s.key]].filter(Boolean).join(' · ');
  const cls = run ? 'run' : wait ? 'q' : s.status === 'ok' || s.status === 'custom' ? 'ok' : 'no';
  // drawn marks (not font glyphs, whose ink sits at a different height in every font)
  const icon = run ? 'spin' : wait ? 'num' : s.better ? 'better' : { ok: 'ok', custom: 'ok', none: 'no', missing: 'dots', off: 'dash' }[s.status] || 'qm';
  const mark = wait ? `#${s.queued}` : icon === 'qm' || icon === 'better' ? '?' : '';
  return `<${pick ? `button type="button" data-pick="${s.key}"` : 'span'} class="src-p ${cls}${s.shown ? ' shown' : ''}" title="${esc(tip)}">${esc(s.label)}<b class="mk ${icon}" aria-label="${esc(s.better ? 'maybe another artist' : word)}">${mark}</b></${pick ? 'button' : 'span'}>`;
}
function srcStatus(d) {
  const ch = d.sources.filter(s => s.chain);
  if (!ch.length) return '';
  const act = ch.filter(s => s.queued != null);
  const names = a => a.map(s => s.label).join(', ').replace(/, ([^,]*)$/, ' and $1');
  let t;
  if (act.length) {
    const now = act.filter(s => s.queued === 0), wait = act.filter(s => s.queued > 0);
    const mbNone = ch[0].status === 'none' && ch[0].queued == null;
    t = (mbNone ? 'MusicBrainz has nothing → ' : '') + [now.length && `asking ${names(now)} now`, wait.length && `${names(wait)} next in line`].filter(Boolean).join(', ') + '…';
  } else {
    const [first, ...more] = ch.filter(s => s.shown);
    t = first ? `About shows ${first.label}${more.length ? `, with gaps filled from ${names(more)}` : ''}${first.key === 'mb' ? '' : ' (MusicBrainz has nothing)'}` : 'No source has this one';
  }
  return `<div class="src-st${act.length ? ' on' : ''}">${esc(t)}</div>`;
}
function srcPills(d, kind, id) {
  const ch = d.sources.filter(s => s.chain), rest = d.sources.filter(s => !s.chain);
  const chain = ch.length ? `<span class="src-ch">${ch.map(srcPill).join('<i class="src-ar" aria-hidden="true"></i>')}</span>` : '';
  return `${chain}${rest.map(srcPill).join('')}<button data-ad="refresh" data-kind="${kind}" data-id="${id}" ${d.busy ? 'disabled' : ''} title="Ask every source about this ${kind} again, MusicBrainz first (rate limits stay)">${d.busy ? 'Refreshing…' : 'Refresh data'}</button>${srcStatus(d)}`;
}
// was: the sources that were busy a moment ago. What Discogs and Deezer send on opening a page is put in by pollSources
async function loadSources(el, was = []) {
  const { kind, id } = el.dataset;
  let d;
  try { d = await F.api('/api/admin/sources', { kind, id }); } catch { return; }
  if (!el.isConnected) return;
  if (!d.busy && was.some(k => k !== 'discogs' && k !== 'deezer')) {  // the refresh is stored: show the new data
    F.bumpImg(kind, +id);
    F.forget();
    toast('Data refreshed', { ms: 3000 });
    return F.route();
  }
  el.innerHTML = srcPills(d, kind, id);
  clearTimeout(srcTimer);
  if (d.busy) srcTimer = setTimeout(() => loadSources(el, [...new Set([...was, ...d.sources.filter(s => s.queued != null).map(s => s.key)])]), 2000);
}
document.addEventListener('click', e => {
  const p = e.target.closest('[data-pick]')?.dataset.pick, d = p && e.target.closest('.srcs')?.dataset;
  if (!d) return;
  const of = [d.kind, +d.id, d.name, d.artist];
  if (p === 'mb') relinkDialog(...of); else pageDialog(p, ...of);
});
const rowTool = it => isOn() ? `<button class="x" data-ad="hide" data-t="${it.track_id}" data-ts="${it.ts}" data-label="${esc(it.track)} — ${esc(it.artist)}" title="Delete this scrobble" aria-label="Delete this scrobble">×</button>` : '';

/* ---------------------------------------------------------------- Spotify (a section of the Settings page) */
async function spotifyHtml() {
  const s = await F.api('/api/admin/spotify');
  const when = ts => ts ? new Date(ts * 1000).toLocaleString('en-GB', { timeZone: F.tz(), day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit', hour12: false }) : 'never';
  const state = (cls, title, text, acts = '') => `<div class="sp-st"><i class="${cls}"></i><div><b>${title}</b><span>${text}</span></div><div class="cu-act">${acts}</div></div>`;
  let conn;
  if (!s.enabled) conn = state('off', 'Switched off', 'This instance runs with <code>FOUNDFM_NO_SPOTIFY</code>.');
  else if (!s.configured) conn = `${state('off', 'Not set up yet', 'Spotify lets an app read your plays only if you register one yourself. It is free and takes two minutes.')}
    <ol class="sp-steps"><li>Open the <a class="lnk" href="https://developer.spotify.com/dashboard" target="_blank" rel="noopener noreferrer">Spotify dashboard</a>, press <b>Create app</b> and tick <b>Web API</b>.</li>
      <li>Redirect URI, exactly: <code>${esc(s.redirect_uri)}</code></li>
      <li>Copy the app's <b>Client ID</b> into <code>data/config.json</code> as <code>"spotify_client_id"</code>.</li>
      <li>Restart FoundFM and press <b>Connect Spotify</b> here.</li></ol>`;
  else if (s.connected) conn = state('on', 'Connected', `Checks for new plays every ${fmt(s.poll_minutes)} min · last check ${esc(when(s.last_poll))}`, '<button data-ad="sp-poll">Check now</button><button data-ad="sp-off">Disconnect</button>');
  else conn = state('off', 'Not connected', 'Plays are not collected until you connect.', '<button class="pri" data-ad="sp-on">Connect Spotify</button>');
  const kv = (l, v) => `<div class="ov-kv"><span>${l}</span><b>${v}</b></div>`;
  return `<h2>Spotify</h2><p class="muted">Adds what you play on Spotify to your library. A play your Last.fm export already has (same artist and track within 3 minutes) is not added twice.</p>
    <div class="sp-box">${conn}${s.last_error ? `<p class="warnt" id="sp-err">Last error: ${esc(s.last_error)}</p>` : ''}
      <div class="sp-kv">${kv('Spotify scrobbles in the library', fmt(s.in_library))}${kv('Collected live', fmt(s.plays.live))}${kv('From history files', fmt(s.plays.import))}</div></div>
    <h3>Import your streaming history</h3>
    <p class="muted">Spotify only remembers the last 50 plays. Older ones come from the files it sends on request: <a class="lnk" href="https://www.spotify.com/account/privacy/" target="_blank" rel="noopener noreferrer">Account → Privacy</a> → <b>Extended streaming history</b>. Importing the same file again adds nothing.</p>
    <div class="drop" id="sp-drop">Drop <code>Streaming_History_Audio_*.json</code> here, or <label class="lnk">choose files<input type="file" id="sp-file" accept=".json,application/json" multiple hidden></label></div>
    ${s.plays.import_not_counted ? `<p class="muted">${fmt(s.plays.import_not_counted)} imported plays did not count (shorter than 4 minutes, not played to the end and track length unknown).</p>` : ''}`;
}
async function spImport(files) {
  const list = [...files].filter(f => /\.json$/i.test(f.name));
  if (!list.length) return toast('Choose the Streaming_History_Audio_*.json files', { warn: true });
  const done = busy(`Importing ${list.length} file(s) and rebuilding the library…`);
  const sum = { added: 0, already: 0, not_counted: 0 };
  try {
    let last;
    for (const f of list) {
      last = await post('/api/admin/spotify/import', null, await f.text());
      for (const k in sum) sum[k] += last[k];
    }
    done();
    await F.reload('#/settings');
    toast(`${fmt(sum.added)} plays added, ${fmt(sum.already)} already there, ${fmt(sum.not_counted)} did not count · ${fmt(last.in_library)} Spotify scrobbles in the library`, { ms: 15000 });
  } catch (e) { done(); toast(esc(e.message), { warn: true }); F.route(); }
}

/* ---------------------------------------------------------------- events */
const H = {
  toggle() { try { localStorage.setItem(LS, isOn() ? '0' : '1'); } catch { /* ignore */ } if (!isOn()) DEL.clear(); apply(); delBar(); F.rerender(); },
  rename: b => renameDialog(b.dataset.kind, +b.dataset.id, b.dataset.name),
  merge: b => mergeDialog(b.dataset.kind, +b.dataset.id, b.dataset.name, b.dataset.artistId ? +b.dataset.artistId : null),
  setalbum: b => setAlbumDialog({ tracks: [{ id: +b.dataset.id, name: b.dataset.name }], artistId: +b.dataset.artistId, artist: b.dataset.artist }),
  deltrack: b => deleteTracksDialog(new Map([[+b.dataset.id, { name: b.dataset.name, artist: b.dataset.artist }]])),
  'del-clear': () => { DEL.clear(); document.querySelectorAll('.tpick').forEach(x => { x.checked = false; }); delBar(); },
  'del-go': () => deleteTracksDialog(DEL),
  dglink: b => pageDialog('discogs', b.dataset.kind, +b.dataset.id, b.dataset.name, b.dataset.artist),
  image: b => imageDialog(b.dataset.kind, +b.dataset.id, b.dataset.name),
  hide: b => hideDialog(+b.dataset.t, +b.dataset.ts, b.dataset.label),
  refresh: async b => {
    b.disabled = true;
    try { await post('/api/admin/refresh', { kind: b.dataset.kind, id: +b.dataset.id }); }
    catch (e) { b.disabled = false; return toast(esc(e.message), { warn: true }); }
    loadSources(b.closest('.srcs'), ['refresh']);
  },
  async 'sp-on'() {
    try { location.href = (await post('/api/admin/spotify/connect', {})).url; } catch (e) { toast(esc(e.message), { warn: true }); }
  },
  'sp-off': () => modal('Disconnect Spotify', '<p style="margin:0">FoundFM forgets its Spotify login and stops checking. Plays already added stay in the library.</p>', [
    { label: 'Cancel', onClick: ({ close }) => close() },
    { label: 'Disconnect', cls: 'danger', onClick: async ({ close }) => { close(); try { await post('/api/admin/spotify/disconnect', {}); F.route(); } catch (e) { toast(esc(e.message), { warn: true }); } } },
  ]),
  async 'sp-poll'() {
    const done = busy('Asking Spotify…');
    try { const r = await post('/api/admin/spotify/poll', {}); done(); await F.reload('#/settings'); toast(r.added ? `${fmt(r.added)} new plays` : 'Nothing new', { ms: 4000 }); }
    catch (e) { done(); toast(esc(e.message), { warn: true }); F.route(); }
  },
};
document.addEventListener('click', e => {
  const b = e.target.closest('[data-ad]');
  if (b && H[b.dataset.ad]) { e.preventDefault(); H[b.dataset.ad](b); }
});
document.addEventListener('dragover', e => { if (e.target.closest?.('#sp-drop')) { e.preventDefault(); e.target.closest('#sp-drop').classList.add('over'); } });
document.addEventListener('dragleave', e => { e.target.closest?.('#sp-drop')?.classList.remove('over'); });
document.addEventListener('drop', e => { if (e.target.closest?.('#sp-drop')) { e.preventDefault(); spImport(e.dataTransfer.files); } });
document.addEventListener('change', e => {
  if (e.target.classList?.contains('tpick')) {
    const d = e.target.dataset;
    if (e.target.checked) DEL.set(+d.id, { name: d.name, artist: d.artist }); else DEL.delete(+d.id);
    document.querySelectorAll(`.tpick[data-id="${d.id}"]`).forEach(x => { x.checked = e.target.checked; });
    delBar();
  }
  if (e.target.id === 'sp-file') spImport(e.target.files);
});
window.FFM_ADMIN = {
  on: isOn, entityBar, rowTool, pick, post, toast, busy, modal, runOps, undoOps, renameDialog, mergeDialog, setAlbumDialog, relinkDialog, spotifyHtml,
  afterRender(page) { apply(); delBar(); window.FFM_CLEANUP?.afterRender(page); const s = $('.srcs'); if (s && isOn()) loadSources(s); },
};
window.FFM_PAGES = {};
})();
