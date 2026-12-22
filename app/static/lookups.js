/* The lookup ring beside the logo and its window: how far the MusicBrainz harvest is, who is being looked up right now,
   what came back last. */
(() => {
'use strict';
const F = window.FFM;
const { esc, fmt, link, art } = F;
const box = document.getElementById('lk'), btn = document.getElementById('lkb');
const SOURCE = { musicbrainz: 'MusicBrainz', discogs: 'Discogs', deezer: 'Deezer', itunes: 'iTunes' };
const KIND = { artist: 'Artist', album: 'Album', track: 'Track' };
const ROWS = 4, OPEN_MS = 2000, IDLE_MS = 30000;
let pop = null, timer = null, turn = 0;

const pct = (n, of) => (of ? 100 * n / of : 0);
const whole = p => `${p > 0 && p < 1 ? '<1' : Math.floor(p)}%`;   // 100% only when it is all done
function left(h) {
  if (!h) return '';
  if (h < 1) return 'Less than an hour left';
  const [n, unit] = h < 48 ? [Math.round(h), 'hour'] : [Math.round(h / 24), 'day'];
  return `About ${n} ${unit}${n === 1 ? '' : 's'} left`;
}
const about = it => [KIND[it.kind], it.artist && esc(it.artist)].filter(Boolean).join(' · ');

function nowHtml(d) {
  const it = d.now[0], m = d.mb;
  if (it) {
    const from = SOURCE[it.source] || it.source, wait = it.source === 'musicbrainz' && m.waiting;
    return `${art(it.kind, it.id, it.name, 'sq', 52)}<div class="tx"><small>${wait ? `${from} is busy, trying again` : `Asking ${from}`}</small><b>${link(it.kind, it.id, it.name)}</b><i>${about(it)}</i></div>`;
  }
  const text = !m.enabled ? 'MusicBrainz lookups are off. Set <code>contact</code> in <code>data/config.json</code> to turn them on.'
    : m.running ? 'Choosing what to look up next…' : m.done < m.total ? 'Lookups are not running.' : 'Everything has been looked up.';
  return `<p>${text}</p>`;
}
function kindsHtml(m) {
  return [['artist', 'Artists'], ['album', 'Albums'], ['track', 'Tracks']].map(([k, l]) => {
    const v = m.kinds[k], ok = pct(v.found, v.total), no = pct(v.not_found, v.total);
    return `<div class="lk-k" title="${fmt(v.found)} found, ${fmt(v.not_found)} without a match, ${fmt(Math.max(0, v.total - v.found - v.not_found))} to go"><span>${l}</span><div class="lk-bar"><i style="width:${ok}%"></i><i class="no" style="width:${no}%"></i></div><b>${whole(ok + no)}</b></div>`;
  }).join('') + '<div class="lk-key"><span>Found</span><span class="no">No match</span><span class="todo">To go</span></div>';
}
function recentHtml(list) {
  const rows = list.slice(0, ROWS).map(it => `<div class="lk-r">${art(it.kind, it.id, it.name, 'sq', 32)}<div class="tx"><b>${link(it.kind, it.id, it.name)}</b><i>${about(it)}</i></div><em class="${it.found ? 'ok' : ''}">${it.found ? 'Found' : 'No match'}<small>${SOURCE[it.source] || ''}</small></em></div>`);
  return rows.join('') || '<p>The next answers show up here.</p>';
}
// only a part that changed is written again, so nothing blinks between two polls
function put(name, html) {
  const el = pop.querySelector(`[data-lk="${name}"]`);
  if (el.was === html) return;
  el.was = html; el.innerHTML = html;
  F.hookImages(el);
}
function draw(d) {
  const m = d.mb, p = pct(Math.min(m.done, m.total), m.total);
  box.classList.toggle('run', d.now.length > 0 || m.running);
  btn.querySelector('.part').setAttribute('stroke-dasharray', `${p.toFixed(1)} 100`);
  btn.title = m.enabled ? `Lookups: ${whole(p)} done` : 'Lookups';
  if (!pop) return;
  put('sum', `<b>${whole(p)}</b><span>${fmt(m.done)} of ${fmt(m.total)}</span>`);
  put('eta', (m.running && left(m.eta_hours)) || 'Details for your library');
  put('now', nowHtml(d));
  put('kinds', kindsHtml(m));
  put('recent', recentHtml(d.recent));
}
async function tick() {
  const mine = ++turn;
  clearTimeout(timer);
  try { const d = await F.api('/api/lookups'); if (mine === turn) draw(d); } catch { if (mine === turn) box.classList.remove('run'); }
  if (mine === turn && !document.hidden) timer = setTimeout(tick, pop ? OPEN_MS : IDLE_MS);
}
function close() {
  if (!pop) return;
  pop.remove(); pop = null;
  box.classList.remove('open'); btn.setAttribute('aria-expanded', 'false');
}
function open() {
  pop = document.createElement('div');
  pop.className = 'fc-pop lk-pop';
  pop.setAttribute('role', 'dialog'); pop.setAttribute('aria-label', 'Lookups');
  pop.innerHTML = `<div class="lk-h"><div><h3>Lookups</h3><p data-lk="eta"></p></div><div class="lk-sum" data-lk="sum"></div></div>
    <div class="lk-now" data-lk="now"></div><div class="lk-kinds" data-lk="kinds"></div>
    <h4>Latest answers</h4><div class="lk-rec" data-lk="recent"></div>
    <p class="lk-f">MusicBrainz is asked at most once a second. Artwork comes from the Cover Art Archive and Deezer and is cached on this machine. Times are shown in ${esc(F.tz())}.</p>`;
  box.appendChild(pop);
  box.classList.add('open'); btn.setAttribute('aria-expanded', 'true');
  tick();
}
btn.addEventListener('click', () => (pop ? close() : open()));
document.addEventListener('pointerdown', e => { if (pop && !box.contains(e.target)) close(); });
document.addEventListener('keydown', e => { if (pop && e.key === 'Escape') { close(); btn.focus(); } });
addEventListener('hashchange', close);
document.addEventListener('visibilitychange', () => { if (document.hidden) clearTimeout(timer); else tick(); });
tick();
})();
